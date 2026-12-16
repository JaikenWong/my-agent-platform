"""Budget reservation and settlement (ADR-0009).

The tenant quota used to be a verdict taken *before* a run and a usage
snapshot written *after* it. Nothing held the budget in between, so a long
task could run through it, and two runs admitted together could both spend
what only one of them had.

This module is the missing middle. A run **reserves** a cap before it is
queued, and its terminal state **settles** the reservation:

==========================  ==========  =====================================
what happened               state       what is charged
==========================  ==========  =====================================
never dispatched            released    nothing; the reservation is returned
finished, usage readable    settled     the run's actual tokens; the rest of
                                        the cap is returned
dispatched, outcome unknown forfeited   the whole cap, not reusable (worker
or usage not readable                   died, usage incomplete, ...)
paused (waiting for a       reserved    nothing yet; the reservation is held
human, path B of R-8.12)                and no usage is recorded
==========================  ==========  =====================================

Everything is derived from rows, never from process memory, so every replica
sees the same ``charged`` and ``reserved``:

* ``charged``  = usage snapshots in the window + forfeited caps in the window
* ``reserved`` = caps of reservations still in state ``reserved``
* ``available``= limit - charged - reserved

Concurrency: a reserve takes a per-tenant advisory lock for the length of its
transaction, so two replicas cannot both read "100 left" and both take it.
Reserve and settle are idempotent on ``idempotency_key``: repeating either
changes nothing.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.logs import event
from app.models import BudgetReservation, PlatformRun, UsageRecord
from app.services.usage import record_run_usage, thread_total

logger = logging.getLogger(__name__)

RESERVED = "reserved"
SETTLED = "settled"
RELEASED = "released"
FORFEITED = "forfeited"

WINDOW_HOURS = 24

OUTCOME_COMPLETED = "completed"
OUTCOME_NOT_DISPATCHED = "not_dispatched"
OUTCOME_FAILED = "failed"
OUTCOME_USAGE_INCOMPLETE = "usage_incomplete"
OUTCOME_INTERRUPTED = "interrupted"
OUTCOME_EXPIRED = "expired"
OUTCOME_PAUSED = "paused"


class BudgetError(RuntimeError):
    """The budget ledger refused or could not take a reservation.

    ``status_code`` is the HTTP status the API answers with, so the message
    reaches the caller as a readable 4xx/5xx and not as a bare 500.
    """

    status_code = 500


class BudgetExceeded(BudgetError):
    """The tenant has no unreserved budget left in the window."""

    status_code = 429

    def __init__(self, snapshot: BudgetSnapshot) -> None:
        self.snapshot = snapshot
        super().__init__(
            "the tenant's token budget is exhausted: "
            f"limit {snapshot.limit}, charged {snapshot.charged}, "
            f"reserved by runs in flight {snapshot.reserved} (last {snapshot.window_hours}h); "
            "the run was refused by the platform quota before it was queued"
        )


class BudgetUnavailable(BudgetError):
    """The ledger could not be read or written. The run is refused, not let through."""

    status_code = 503

    def __init__(self, cause: BaseException) -> None:
        self.cause = cause
        super().__init__(
            "the platform budget ledger is unavailable "
            f"({type(cause).__name__}); the run was refused because a run is never "
            "admitted without a reservation. Retry once the control plane database recovers"
        )


@dataclass(frozen=True, slots=True)
class BudgetSnapshot:
    """The three numbers of a tenant, from one consistent read."""

    limit: int
    charged: int
    reserved: int
    window_hours: int = WINDOW_HOURS

    @property
    def available(self) -> int:
        if self.limit <= 0:
            return 0
        return max(self.limit - self.charged - self.reserved, 0)

    @property
    def exhausted(self) -> bool:
        """Confirmed consumption alone has used the limit up."""
        return self.limit > 0 and self.charged >= self.limit

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["available"] = self.available
        return data


def enabled() -> bool:
    """A limit of zero switches the budget off, as it always did."""
    return settings.daily_token_quota > 0


def run_key(run_id: uuid.UUID | str) -> str:
    return f"run:{run_id}"


def _window_start() -> datetime:
    return datetime.now(UTC) - timedelta(hours=WINDOW_HOURS)


async def snapshot(session: AsyncSession, tenant_id: uuid.UUID) -> BudgetSnapshot:
    """``charged`` and ``reserved`` of a tenant, read in one statement.

    One statement means one snapshot of the database: a settlement that
    commits meanwhile cannot be seen half way (usage visible while its
    reservation is still counted is safe; the reverse would under-count).
    """
    since = _window_start()
    usage = (
        select(func.coalesce(func.sum(UsageRecord.input_tokens + UsageRecord.output_tokens), 0))
        .where(UsageRecord.tenant_id == tenant_id, UsageRecord.occurred_at >= since)
        .scalar_subquery()
    )
    forfeited = (
        select(func.coalesce(func.sum(BudgetReservation.charged_tokens), 0))
        .where(
            BudgetReservation.tenant_id == tenant_id,
            BudgetReservation.state == FORFEITED,
            BudgetReservation.settled_at >= since,
        )
        .scalar_subquery()
    )
    reserved = (
        select(func.coalesce(func.sum(BudgetReservation.reserved_tokens), 0))
        .where(BudgetReservation.tenant_id == tenant_id, BudgetReservation.state == RESERVED)
        .scalar_subquery()
    )
    row = (await session.execute(select(usage, forfeited, reserved))).one()
    return BudgetSnapshot(
        limit=settings.daily_token_quota,
        charged=int(row[0] or 0) + int(row[1] or 0),
        reserved=int(row[2] or 0),
    )


async def _lock_tenant(session: AsyncSession, tenant_id: uuid.UUID) -> None:
    """Serialise the reserves of one tenant across replicas.

    An advisory lock rather than ``SELECT ... FOR UPDATE`` on the tenant row:
    inserting a run takes a ``FOR KEY SHARE`` lock on that row, and mixing
    the two orders between concurrent submits can deadlock. The lock is
    released with the transaction.
    """
    if session.get_bind().dialect.name != "postgresql":
        return
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(str(tenant_id), 0))))


async def _by_key(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    key: str,
    *,
    for_update: bool = False,
) -> BudgetReservation | None:
    query = select(BudgetReservation).where(
        BudgetReservation.tenant_id == tenant_id,
        BudgetReservation.idempotency_key == key,
    )
    if for_update:
        query = query.with_for_update()
    return await session.scalar(query)


async def reserve(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    key: str,
    run_id: uuid.UUID | None = None,
    thread_id: str | None = None,
) -> BudgetReservation | None:
    """Reserve a cap for one run, or raise why it cannot.

    Returns ``None`` when the budget is switched off. The row is flushed, not
    committed: the caller commits it **together with the run it is for**, so
    a cap exists exactly when the run does, and nothing is handed to the
    runtime before the database has it.

    A refusal ends the transaction, which also releases the tenant lock.
    Repeating a reserve with the same key returns the row that is already
    there instead of taking a second cap.
    """
    if not enabled():
        return None
    try:
        await _lock_tenant(session, tenant_id)
        existing = await _by_key(session, tenant_id, key)
        if existing is not None:
            return existing

        current = await snapshot(session, tenant_id)
        if current.available <= 0:
            # Ends the transaction (and with it the tenant lock) without
            # rolling back: a rollback would expire every object the caller
            # still holds, and nothing was written here.
            await session.commit()
            event(
                logger,
                "budget.refused",
                level=logging.WARNING,
                tenant_id=str(tenant_id),
                limit=current.limit,
                charged=current.charged,
                reserved=current.reserved,
            )
            raise BudgetExceeded(current)

        cap = min(settings.run_token_reserve, current.available)
        row = BudgetReservation(
            tenant_id=tenant_id,
            idempotency_key=key,
            run_id=run_id,
            thread_id=thread_id,
            state=RESERVED,
            reserved_tokens=cap,
            expires_at=datetime.now(UTC) + timedelta(seconds=settings.budget_reservation_ttl_seconds),
        )
        session.add(row)
        await session.flush()
    except BudgetError:
        raise
    except (SQLAlchemyError, OSError) as exc:
        logger.warning("the budget ledger failed while reserving %s", key, exc_info=True)
        try:
            await session.rollback()
        except Exception:  # noqa: BLE001 - the original failure is the one to report
            pass
        raise BudgetUnavailable(exc) from exc

    event(
        logger,
        "budget.reserved",
        tenant_id=str(tenant_id),
        key=key,
        cap=cap,
        available_before=current.available,
    )
    return row


async def begin_dispatch(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    key: str,
    thread_id: str | None,
) -> BudgetReservation | None:
    """Mark the moment the run goes to the runtime.

    From here on the outcome is not "nothing happened" any more: a failure
    that cannot prove the runtime did not work keeps the cap. The thread's
    current total is kept so the run's own share can be told apart later.
    """
    if not enabled():
        return None
    row = await _by_key(session, tenant_id, key, for_update=True)
    if row is None or row.state != RESERVED:
        return row
    row.dispatched_at = datetime.now(UTC)
    row.thread_id = thread_id or row.thread_id
    row.baseline_tokens = await thread_total(session, tenant_id=tenant_id, thread_id=row.thread_id)
    row.outcome = None
    row.expires_at = datetime.now(UTC) + timedelta(seconds=settings.budget_reservation_ttl_seconds)
    await session.flush()
    return row


async def _close(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    key: str,
    state: str,
    charged: int | None,
    outcome: str,
    reason: str | None,
) -> BudgetReservation | None:
    """Move a reservation out of ``reserved`` exactly once.

    A row that is already closed is returned untouched: a worker that retries
    a settlement, or the reaper racing the worker, cannot charge twice.
    """
    row = await _by_key(session, tenant_id, key, for_update=True)
    if row is None or row.state != RESERVED:
        return row
    row.state = state
    row.charged_tokens = row.reserved_tokens if charged is None else max(charged, 0)
    row.outcome = outcome
    row.reason = reason
    row.settled_at = datetime.now(UTC)
    await session.flush()
    event(
        logger,
        f"budget.{state}",
        level=logging.WARNING if state == FORFEITED else logging.INFO,
        tenant_id=str(tenant_id),
        key=key,
        outcome=outcome,
        reserved=row.reserved_tokens,
        charged=row.charged_tokens,
        reason=reason,
    )
    return row


async def release(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    key: str,
    outcome: str = OUTCOME_NOT_DISPATCHED,
    reason: str | None = None,
) -> BudgetReservation | None:
    """Give the whole reservation back: the runtime never worked for it."""
    return await _close(
        session, tenant_id=tenant_id, key=key, state=RELEASED, charged=0, outcome=outcome, reason=reason
    )


async def settle_actual(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    key: str,
    actual_tokens: int,
    outcome: str = OUTCOME_COMPLETED,
    reason: str | None = None,
) -> BudgetReservation | None:
    """Replace the cap by what the run really used; the difference is returned.

    The usage snapshot of the thread (written in the same transaction) is what
    ``charged`` counts, so ``charged_tokens`` here is the record of the run's
    share and is left out of the sums. A run that used more than its cap is
    charged what it used: the overrun is real consumption.
    """
    return await _close(
        session,
        tenant_id=tenant_id,
        key=key,
        state=SETTLED,
        charged=actual_tokens,
        outcome=outcome,
        reason=reason,
    )


async def forfeit(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    key: str,
    outcome: str,
    reason: str | None = None,
) -> BudgetReservation | None:
    """Charge the whole cap: the run's real use is unknown, so assume the worst."""
    return await _close(
        session, tenant_id=tenant_id, key=key, state=FORFEITED, charged=None, outcome=outcome, reason=reason
    )


async def hold(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    key: str,
    reason: str | None = "waiting for a human decision",
) -> BudgetReservation | None:
    """Keep the reservation of a paused run and record nothing.

    A run that waits for a person (path B of the Feishu confirmation) has not
    finished: there is no usage to settle and no failure to charge. The cap
    stays reserved, the baseline stays, and the clock of the reservation is
    pushed out. Settlement happens once, when the run reaches a terminal state.
    """
    if not enabled():
        return None
    row = await _by_key(session, tenant_id, key, for_update=True)
    if row is None or row.state != RESERVED:
        return row
    row.outcome = OUTCOME_PAUSED
    row.reason = reason
    row.expires_at = datetime.now(UTC) + timedelta(seconds=settings.budget_reservation_ttl_seconds)
    await session.flush()
    return row


async def unhold(session: AsyncSession, *, tenant_id: uuid.UUID, key: str) -> BudgetReservation | None:
    """A paused run is going again: it is no longer ``paused`` in the ledger.

    The baseline stays (the thread total at the first dispatch), so the final
    settlement counts everything the run used across the pause, once.
    """
    if not enabled():
        return None
    row = await _by_key(session, tenant_id, key, for_update=True)
    if row is None or row.state != RESERVED:
        return row
    if row.outcome == OUTCOME_PAUSED:
        row.outcome = None
        row.reason = None
        row.expires_at = datetime.now(UTC) + timedelta(seconds=settings.budget_reservation_ttl_seconds)
        await session.flush()
    return row


async def settle_unknown(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    key: str,
    outcome: str,
    reason: str,
) -> BudgetReservation | None:
    """Settle a run nobody observed finish (dead worker, lost process).

    Before the dispatch the runtime did nothing, so the cap is returned;
    after it the result is unknown and the cap is charged in full.
    """
    if not enabled():
        return None
    row = await _by_key(session, tenant_id, key)
    if row is None or row.state != RESERVED:
        return row
    if row.dispatched_at is None:
        return await release(session, tenant_id=tenant_id, key=key, outcome=OUTCOME_NOT_DISPATCHED, reason=reason)
    return await forfeit(session, tenant_id=tenant_id, key=key, outcome=outcome, reason=reason)


async def settle_conversation(
    session: AsyncSession,
    *,
    client: Any,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID | None,
    key: str,
    thread_id: str | None,
    dispatched: bool = True,
    failed: bool = False,
    reason: str | None = None,
) -> BudgetReservation | None:
    """Settle the reservation of a conversation that ran (or failed to).

    Writes the usage snapshot and the settlement in **one transaction** (the
    caller commits), so ``charged`` never lacks the run's tokens while its
    cap is already returned.

    * not dispatched -> release
    * usage readable -> settle at the actual tokens (after a failure too: the
      tokens a failed run burned are real, and the unused cap comes back)
    * usage not readable -> forfeit the cap (``usage_incomplete`` /
      ``failed``)
    """
    row = await _by_key(session, tenant_id, key, for_update=True) if enabled() else None
    if row is None or row.state != RESERVED:
        # No reservation (budget off, or a run queued before it existed), or
        # one the reaper already closed: the snapshot is still real usage.
        usage = None
        if thread_id and dispatched:
            usage = await record_run_usage(
                session,
                client=client,
                tenant_id=tenant_id,
                agent_id=agent_id,
                thread_id=thread_id,
                commit=False,
            )
        if (
            row is not None
            and usage is not None
            and row.state == FORFEITED
            and row.outcome in (OUTCOME_INTERRUPTED, OUTCOME_EXPIRED)
        ):
            # The run was written off as lost, then finished after all (a
            # lease shorter than the run). Its real tokens replace the
            # forfeited cap, otherwise they would be charged twice.
            row.state = SETTLED
            row.charged_tokens = max(usage.total - row.baseline_tokens, 0)
            row.outcome = OUTCOME_COMPLETED
            row.reason = "finished after it had been written off; the cap was replaced by the actual usage"
            await session.flush()
        return row

    if not dispatched:
        return await release(session, tenant_id=tenant_id, key=key, outcome=OUTCOME_NOT_DISPATCHED, reason=reason)

    usage = await record_run_usage(
        session,
        client=client,
        tenant_id=tenant_id,
        agent_id=agent_id,
        thread_id=thread_id,
        commit=False,
    )
    if usage is None:
        return await forfeit(
            session,
            tenant_id=tenant_id,
            key=key,
            outcome=OUTCOME_FAILED if failed else OUTCOME_USAGE_INCOMPLETE,
            reason=reason or "the thread's token usage could not be read, so the whole cap is charged",
        )
    return await settle_actual(
        session,
        tenant_id=tenant_id,
        key=key,
        actual_tokens=max(usage.total - row.baseline_tokens, 0),
        outcome=OUTCOME_FAILED if failed else OUTCOME_COMPLETED,
        reason=reason,
    )


async def reap(session: AsyncSession) -> int:
    """Settle the reservations that outlived their run.

    Heals what a crash between two commits leaves behind:

    * the run is already terminal but its reservation is still open;
    * a reservation without a run (a synchronous chat) passed its expiry.

    ``SKIP LOCKED`` lets several replicas reap at once without waiting on
    each other; ``settle_unknown`` is idempotent, so a row both see is
    still closed once.
    """
    if not enabled():
        return 0
    now = datetime.now(UTC)
    terminal = ("succeeded", "failed", "interrupted")

    orphaned = list(
        await session.execute(
            select(BudgetReservation.tenant_id, BudgetReservation.idempotency_key, PlatformRun.status)
            .join(PlatformRun, PlatformRun.id == BudgetReservation.run_id)
            .where(BudgetReservation.state == RESERVED, PlatformRun.status.in_(terminal))
            .with_for_update(of=BudgetReservation, skip_locked=True)
        )
    )
    expired = list(
        await session.execute(
            select(BudgetReservation.tenant_id, BudgetReservation.idempotency_key)
            .where(
                BudgetReservation.state == RESERVED,
                BudgetReservation.run_id.is_(None),
                BudgetReservation.expires_at < now,
            )
            .with_for_update(skip_locked=True)
        )
    )

    for tenant_id, key, run_status in orphaned:
        await settle_unknown(
            session,
            tenant_id=tenant_id,
            key=key,
            outcome=OUTCOME_INTERRUPTED,
            reason=f"the run ended as {run_status} without settling its reservation",
        )
    for tenant_id, key in expired:
        await settle_unknown(
            session,
            tenant_id=tenant_id,
            key=key,
            outcome=OUTCOME_EXPIRED,
            reason="the reservation expired without a settlement (the process that held it is gone)",
        )
    if orphaned or expired:
        await session.commit()
    else:
        await session.rollback()
    return len(orphaned) + len(expired)


async def list_reservations(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    state: str | None = None,
    limit: int = 50,
) -> list[BudgetReservation]:
    query = select(BudgetReservation).where(BudgetReservation.tenant_id == tenant_id)
    if state:
        query = query.where(BudgetReservation.state == state)
    query = query.order_by(BudgetReservation.created_at.desc()).limit(max(1, min(limit, 200)))
    return list(await session.scalars(query))
