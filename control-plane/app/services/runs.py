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
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.logs import event
from app.models import Agent, PlatformRun

logger = logging.getLogger(__name__)

QUEUED = "queued"
RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
INTERRUPTED = "interrupted"

TERMINAL = frozenset({SUCCEEDED, FAILED, INTERRUPTED})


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
    created_at: str = ""
    updated_at: str = ""


def to_record(run: PlatformRun) -> RunState:
    return RunState(
        id=str(run.id),
        status=run.status,
        agent=run.agent_name,
        thread_id=run.thread_id,
        reply=run.reply,
        error=run.error,
        trace_id=run.trace_id,
        created_at=run.created_at.isoformat() if run.created_at else "",
        updated_at=run.updated_at.isoformat() if run.updated_at else "",
    )


async def submit(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent: Agent,
    deerflow_user_id: str,
    message: str,
    thread_id: str | None = None,
    trace_id: str | None = None,
    channel_context: dict[str, Any] | None = None,
) -> PlatformRun:
    """Write a queued run. The caller returns to its client right after."""
    run = PlatformRun(
        tenant_id=tenant_id,
        agent_id=agent.id,
        agent_name=agent.deerflow_agent_name or agent.name,
        deerflow_user_id=deerflow_user_id,
        thread_id=thread_id,
        status=QUEUED,
        message=message,
        trace_id=trace_id,
        channel_context=channel_context or None,
    )
    session.add(run)
    await session.commit()
    await session.refresh(run)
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
        .where(PlatformRun.status == QUEUED)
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
    await session.commit()


async def mark_failed(session: AsyncSession, run: PlatformRun, *, error: str) -> None:
    run.status = FAILED
    run.error = error
    run.lease_owner = None
    run.lease_expires_at = None
    run.updated_at = datetime.now(UTC)
    await session.commit()


async def mark_interrupted(session: AsyncSession, run: PlatformRun, *, reason: str) -> None:
    """A run whose worker died. It is not replayed: the side effects may
    already have happened, so the state stays visible and a human decides."""
    run.status = INTERRUPTED
    run.error = reason
    run.lease_owner = None
    run.lease_expires_at = None
    run.updated_at = datetime.now(UTC)
    await session.commit()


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
        await mark_interrupted(
            session,
            run,
            reason=(
                "the worker lease expired; the run is not replayed automatically "
                "because its side effects may already have happened"
            ),
        )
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
