"""The run queue: a request that outlives its HTTP connection.

The control plane used to run an agent inside the request that asked for
it. That couples three things that should not be coupled: the life of the
browser tab, the life of the control plane process, and the life of the
agent run. A real task runs for minutes; the connection does not.

This module is the hand-off. The request writes a row and returns; a
worker claims it, runs it, and writes the outcome back. The row also
carries the lease, so a worker that dies mid-run leaves a state that can
be looked at instead of a task that vanished.

Two rules come from ADR-0008:

* a run that was never started is harmless -- a restarted worker picks it up;
* a run that was in flight is **not** replayed automatically when its lease
  expires: the side effects may already have happened, so it becomes
  ``interrupted`` and a human (or the client) decides.

A third state, ``paused``, is not an outcome: the agent stopped on purpose to
ask a person (the Feishu tool confirmation, path B) and no worker holds the
run. It moves back with ``paused -> queued`` once the decision is written as
the run's ``resume_command``; the next worker continues the **same** DeerFlow
thread instead of starting a new conversation.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import exists, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.logs import event
from app.models import Agent, AuditLog, PlatformRun, PlatformRunEvent
from app.services import budget

logger = logging.getLogger(__name__)

QUEUED = "queued"
NATIVE_QUEUED = "native_queued"
NATIVE_RUNNING = "native_running"
RUNNING = "running"
NATIVE_STATES = {NATIVE_QUEUED: QUEUED, NATIVE_RUNNING: RUNNING}
SUCCEEDED = "succeeded"
FAILED = "failed"
INTERRUPTED = "interrupted"
# Waiting for a person; holds no lease. Not terminal and not claimable.
PAUSED = "paused"

CANCELED = "canceled"
EXECUTED = frozenset({SUCCEEDED, FAILED, INTERRUPTED})
TERMINAL = EXECUTED | {CANCELED}

# The step names are the ones the log lane writes too, so a single query
# shape finds a step in either lane.
EVENT_QUEUED = "run.queued"
EVENT_STARTED = "run.started"
EVENT_SUCCEEDED = "run.succeeded"
EVENT_FAILED = "run.failed"
EVENT_INTERRUPTED = "run.interrupted"
EVENT_PAUSED = "run.paused"
EVENT_RESUMED = "run.resumed"


@dataclass(frozen=True, slots=True)
class RunState:
    """What the API returns about one run."""

    id: str
    status: str
    agent: str
    thread_id: str | None = None
    reply: str | None = None
    error: str | None = None
    trace_id: str | None = None
    paused_at: str | None = None
    execution: dict[str, Any] | None = None
    created_at: str = ""
    updated_at: str = ""


def to_record(run: PlatformRun) -> RunState:
    return RunState(
        id=str(run.id),
        status=NATIVE_STATES.get(run.status, run.status),
        execution=getattr(run, "native_target", None),
        agent=run.agent_name,
        thread_id=run.thread_id,
        reply=run.reply,
        error=run.error,
        trace_id=run.trace_id,
        paused_at=run.paused_at.isoformat() if run.paused_at else None,
        created_at=run.created_at.isoformat() if run.created_at else "",
        updated_at=run.updated_at.isoformat() if run.updated_at else "",
    )


async def append_event(
    session: AsyncSession,
    run: PlatformRun,
    kind: str,
    **payload: Any,
) -> PlatformRunEvent:
    """Append one step to the run's own stream.

    Commits the session, so a state change made just before the call lands
    in the same transaction as its event: the stream can never describe a
    state the row does not have.

    The number is per run and dense from 1. The worker that holds the lease
    is the only writer of a running run, so reading the last number and
    writing the next one has no competitor.
    """
    latest = await session.scalar(
        select(func.max(PlatformRunEvent.seq)).where(PlatformRunEvent.run_id == run.id)
    )
    row = PlatformRunEvent(
        run_id=run.id,
        seq=int(latest or 0) + 1,
        kind=kind,
        payload=payload,
    )
    session.add(row)
    await session.commit()
    return row


async def list_events(
    session: AsyncSession,
    run_id: uuid.UUID,
    *,
    after: int = 0,
    limit: int = 200,
) -> list[PlatformRunEvent]:
    """The steps after a watermark, oldest first."""
    rows = await session.scalars(
        select(PlatformRunEvent)
        .where(PlatformRunEvent.run_id == run_id, PlatformRunEvent.seq > after)
        .order_by(PlatformRunEvent.seq)
        .limit(max(1, min(limit, 2000)))
    )
    return list(rows)


async def event_window(
    session: AsyncSession,
    run_id: uuid.UUID,
    *,
    after: int = 0,
    limit: int = 200,
) -> tuple[list[PlatformRunEvent], int, bool]:
    """One page of the stream: the rows, the watermark and ``more``.

    One extra row is read to answer "is there another page" without a
    second count query, and the watermark is the last sequence actually
    returned: a client that keeps it never skips a step, even when the page
    was cut in the middle of a run.
    """
    # The page size is bounded here, before the extra row is added: asking for
    # limit + 1 past the ceiling would make the clamp eat the probe row and
    # report "no more" on a page that was simply cut.
    limit = max(1, min(limit, 1000))
    rows = await list_events(session, run_id, after=after, limit=limit + 1)
    more = len(rows) > limit
    window = rows[:limit]
    watermark = window[-1].seq if window else max(after, 0)
    return window, watermark, more


async def submit(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent: Agent,
    deerflow_user_id: str,
    message: str,
    thread_id: str | None = None,
    trace_id: str | None = None,
    native_target: dict[str, Any] | None = None,
    a2a_message_id: str | None = None,
    channel_context: dict[str, Any] | None = None,
    after_run_id: uuid.UUID | None = None,
) -> PlatformRun:
    """Write a queued run. The caller returns to its client right after.

    The run reserves its budget first, in the same transaction that writes
    it (ADR-0009): a run exists only with a cap behind it. A tenant without
    budget left raises ``BudgetExceeded`` and nothing is written; a ledger
    that cannot be reached raises ``BudgetUnavailable`` -- the run is refused,
    not let through.
    """
    run_id = uuid.uuid4()
    await budget.reserve(
        session,
        tenant_id=tenant_id,
        key=budget.run_key(run_id),
        run_id=run_id,
        thread_id=thread_id,
    )
    run = PlatformRun(
        id=run_id,
        tenant_id=tenant_id,
        agent_id=agent.id,
        agent_name=agent.deerflow_agent_name or agent.name,
        deerflow_user_id=deerflow_user_id,
        thread_id=thread_id,
        native_target=native_target,
        a2a_message_id=a2a_message_id,
        status=NATIVE_QUEUED if native_target else QUEUED,
        message=message,
        trace_id=trace_id,
        channel_context=channel_context or None,
        after_run_id=after_run_id,
    )
    session.add(run)
    if a2a_message_id:
        session.add(AuditLog(
            tenant_id=tenant_id, resource_type="a2a_task", resource_id=str(run_id), action="a2a.submit",
            detail={"actor": deerflow_user_id, "version": agent.version},
        ))
    if native_target or a2a_message_id:
        # Commit the first event and its claimable run together.
        await session.flush()
    else:
        await session.commit()
        await session.refresh(run)
    await append_event(
        session,
        run,
        EVENT_QUEUED,
        agent=agent.name,
        thread_id=thread_id,
        chars=len(message),
        **({"execution": native_target} if native_target else {}),
        **({"after_run": str(after_run_id)} if after_run_id else {}),
    )
    event(
        logger,
        "run.queued",
        run=str(run.id),
        agent=agent.name,
        tenant_id=str(tenant_id),
        thread_id=thread_id,
        chars=len(message),
    )
    return run


def claimable():
    """The runs a worker may take: queued, and not waiting for another run.

    A run queued behind a paused conversation (``after_run_id``) stays put
    until that run is terminal -- otherwise it would start a second gateway
    run on a thread whose first run is waiting for a click, and the gateway
    would silently drop the pause.
    """
    blocker = aliased(PlatformRun)
    blocked = exists().where(blocker.id == PlatformRun.after_run_id, blocker.status.not_in(TERMINAL))
    return (PlatformRun.status == QUEUED) & or_(PlatformRun.after_run_id.is_(None), ~blocked)


async def claim_next(
    session: AsyncSession,
    *,
    owner: str,
    lease_seconds: int = 300,
) -> PlatformRun | None:
    """Claim the oldest queued run, or return None.

    The claim is one statement: Postgres takes the row lock with
    ``FOR UPDATE SKIP LOCKED`` inside the update, so two workers never
    claim the same run and a busy run never blocks the queue.
    """
    candidate = (
        select(PlatformRun.id)
        .where(claimable())
        .order_by(PlatformRun.created_at)
        .with_for_update(skip_locked=True)
        .limit(1)
        .scalar_subquery()
    )
    statement = (
        update(PlatformRun)
        .where(PlatformRun.id == candidate)
        .values(
            status=RUNNING,
            lease_owner=owner,
            lease_expires_at=func.now() + text("make_interval(secs => :lease)"),
            updated_at=func.now(),
        )
        .returning(PlatformRun)
    )
    result = await session.execute(statement, {"lease": lease_seconds})
    run = result.scalar_one_or_none()
    if run is None:
        await session.rollback()
        return None
    await session.commit()
    return run


async def mark_succeeded(
    session: AsyncSession,
    run: PlatformRun,
    *,
    reply: str | None,
    thread_id: str | None,
) -> None:
    run.status = SUCCEEDED
    run.reply = reply
    run.thread_id = thread_id or run.thread_id
    run.error = None
    run.lease_owner = None
    run.lease_expires_at = None
    run.updated_at = datetime.now(UTC)
    # The event carries the answer: a client that only follows the stream
    # does not need a second fetch to read it.
    await append_event(
        session,
        run,
        EVENT_SUCCEEDED,
        thread_id=run.thread_id,
        reply=reply,
    )


async def mark_failed(session: AsyncSession, run: PlatformRun, *, error: str) -> None:
    run.status = FAILED
    run.error = error
    run.lease_owner = None
    run.lease_expires_at = None
    run.updated_at = datetime.now(UTC)
    await append_event(session, run, EVENT_FAILED, error=error)


async def mark_interrupted(session: AsyncSession, run: PlatformRun, *, reason: str) -> None:
    """A run whose worker died. It is not replayed: the side effects may
    already have happened, so the state stays visible and a human decides."""
    run.status = INTERRUPTED
    run.error = reason
    run.lease_owner = None
    run.lease_expires_at = None
    run.updated_at = datetime.now(UTC)
    await append_event(session, run, EVENT_INTERRUPTED, reason=reason)


async def set_thread(session: AsyncSession, run: PlatformRun, *, thread_id: str) -> None:
    """Remember the DeerFlow thread as soon as it exists.

    A conversation that pauses must be findable by its thread (the next
    message of the chat is serialized behind it, the confirmation check
    resolves the run by it), so the thread is not kept for the end of the run.
    """
    if run.thread_id == thread_id:
        return
    run.thread_id = thread_id
    run.updated_at = datetime.now(UTC)
    await session.commit()


async def set_gateway_run(session: AsyncSession, run: PlatformRun, *, deerflow_run_id: str) -> None:
    run.deerflow_run_id = deerflow_run_id
    run.updated_at = datetime.now(UTC)
    await session.commit()


async def mark_paused(
    session: AsyncSession,
    run: PlatformRun,
    *,
    deerflow_run_id: str | None,
    confirmations: list[str],
    reason: str,
) -> None:
    """``running -> paused``: the agent stopped to ask a person.

    The lease goes with it (no worker holds the run) and the budget
    reservation is *held*, not settled: nothing has finished, so there is no
    usage to record and no failure to charge. The same commit writes the
    event, so the stream never describes a state the row does not have.
    """
    await budget.hold(session, tenant_id=run.tenant_id, key=budget.run_key(run.id), reason=reason)
    run.status = PAUSED
    run.paused_at = datetime.now(UTC)
    run.deerflow_run_id = deerflow_run_id or run.deerflow_run_id
    run.lease_owner = None
    run.lease_expires_at = None
    run.updated_at = datetime.now(UTC)
    await append_event(
        session,
        run,
        EVENT_PAUSED,
        thread_id=run.thread_id,
        deerflow_run_id=run.deerflow_run_id,
        confirmations=confirmations,
        reason=reason,
    )


async def queue_resume(
    session: AsyncSession,
    run_id: uuid.UUID,
    *,
    command: dict[str, Any],
    reason: str,
) -> bool:
    """``paused -> queued`` with the command that continues the run.

    One conditional statement, so a click on one replica and the timeout
    sweep on another cannot both resume the same pause: the loser changes
    nothing and gets ``False``. The event is written in the same commit as
    the state, before any worker can claim the row.
    """
    result = await session.execute(
        update(PlatformRun)
        .where(PlatformRun.id == run_id, PlatformRun.status == PAUSED)
        .values(
            status=QUEUED,
            resume_command=command,
            paused_at=None,
            updated_at=func.now(),
        )
        .returning(PlatformRun)
    )
    run = result.scalar_one_or_none()
    if run is None:
        await session.rollback()
        return False
    await append_event(session, run, EVENT_RESUMED, reason=reason, interrupts=sorted(command.get("resume", {})))
    event(logger, "run.resumed", run=str(run.id), agent=run.agent_name, reason=reason)
    return True


async def fail_paused(session: AsyncSession, run_id: uuid.UUID, *, error: str) -> bool:
    """Stop a paused run that can never be resumed (nothing is left to answer).

    The run is dispatched and its outcome is unknown, so the reservation is
    charged in full, the same rule as for a worker that died.
    """
    run = await session.scalar(
        select(PlatformRun).where(PlatformRun.id == run_id).execution_options(populate_existing=True)
    )
    if run is None or run.status != PAUSED:
        return False
    await budget.settle_unknown(
        session,
        tenant_id=run.tenant_id,
        key=budget.run_key(run.id),
        outcome=budget.OUTCOME_INTERRUPTED,
        reason=error,
    )
    run.paused_at = None
    await mark_failed(session, run, error=error)
    event(logger, "run.failed", level=logging.WARNING, run=str(run.id), agent=run.agent_name, error=error)
    return True


async def blocking_run(session: AsyncSession, *, tenant_id: uuid.UUID, thread_id: str | None) -> PlatformRun | None:
    """The run a new message of the same conversation has to wait for.

    A gateway thread with an open interrupt must not get a second run: the
    gateway starts it without complaint and the interrupt is gone. So while
    a run of the thread is paused (or on its way back from a pause), or another
    message already waits behind one, the new message goes behind the
    newest of them. ``None`` when the conversation is free.
    """
    if not thread_id:
        return None
    return await session.scalar(
        select(PlatformRun)
        .where(
            PlatformRun.tenant_id == tenant_id,
            PlatformRun.thread_id == thread_id,
            or_(
                PlatformRun.status == PAUSED,
                PlatformRun.status.in_([QUEUED, RUNNING]) & PlatformRun.resume_command.is_not(None),
                (PlatformRun.status == QUEUED) & (PlatformRun.after_run_id.is_not(None)),
            ),
        )
        .order_by(PlatformRun.created_at.desc())
        .limit(1)
    )


async def reap_expired(session: AsyncSession) -> int:
    """Mark the runs whose lease expired as interrupted.

    The rule that matters: an expired lease is **not** a reason to run the
    task again. A tool call may already have happened.
    """
    now = datetime.now(UTC)
    rows = list(
        await session.scalars(
            select(PlatformRun).where(
                PlatformRun.status == RUNNING,
                PlatformRun.lease_expires_at.is_not(None),
                PlatformRun.lease_expires_at < now,
            )
        )
    )
    for run in rows:
        reason = (
            "the worker lease expired; the run is not replayed automatically "
            "because its side effects may already have happened"
        )
        # Settled in the transaction that marks the run, so a run is never
        # interrupted with its reservation still open (or the other way round).
        await budget.settle_unknown(
            session,
            tenant_id=run.tenant_id,
            key=budget.run_key(run.id),
            outcome=budget.OUTCOME_INTERRUPTED,
            reason=reason,
        )
        await mark_interrupted(session, run, reason=reason)
        event(
            logger,
            "run.interrupted",
            level=logging.WARNING,
            run=str(run.id),
            agent=run.agent_name,
            lease_owner=run.lease_owner,
        )
    return len(rows)


async def get_run(session: AsyncSession, run_id: uuid.UUID, *, tenant_id: uuid.UUID) -> PlatformRun | None:
    """Fetch one run of a tenant."""
    return await session.scalar(
        select(PlatformRun).where(PlatformRun.id == run_id, PlatformRun.tenant_id == tenant_id)
    )


async def list_runs(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent_name: str | None = None,
    limit: int = 50,
) -> list[PlatformRun]:
    query = select(PlatformRun).where(PlatformRun.tenant_id == tenant_id)
    if agent_name:
        query = query.where(PlatformRun.agent_name == agent_name)
    query = query.order_by(PlatformRun.created_at.desc()).limit(limit)
    return list(await session.scalars(query))


def lease_deadline(seconds: int) -> datetime:
    """The moment a lease without a renewal stops being valid."""
    return datetime.now(UTC) + timedelta(seconds=seconds)
