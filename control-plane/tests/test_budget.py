"""Budget reservation and settlement (ADR-0009, R-9.4 / R-9.5).

The rules under test:

* a run reserves a cap before it exists, and a tenant without budget left is
  refused with a readable reason, not queued;
* ``charged`` and ``reserved`` are separate numbers, derived from rows;
* the terminal state settles the reservation: actual usage replaces the cap,
  an undispatched run is released, an unknown outcome forfeits the cap;
* reserve and settle are idempotent;
* a paused run (Feishu confirmation, path B) keeps its reservation and
  records no usage.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.config import settings
from app.deerflow.client import DeerFlowError
from app.models import Agent, BudgetReservation, PlatformRun, Tenant, UsageRecord, User
from app.routers import quota as quota_router
from app.routers import usage as usage_router
from app.security import PlatformPrincipal
from app.services import budget
from app.services import runs as run_service
from app.services.conversation import ConversationError, run_conversation
from app.workers import runner

LIMIT = 1_000
RESERVE = 300


@pytest.fixture(autouse=True)
def _budget_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "daily_token_quota", LIMIT)
    monkeypatch.setattr(settings, "run_token_reserve", RESERVE)


async def _tenant(factory, slug: str = "acme") -> uuid.UUID:
    async with factory() as session:
        tenant = Tenant(slug=slug, name=slug)
        session.add(tenant)
        await session.commit()
        return tenant.id


async def _reserve(factory, tenant_id, key: str, **kwargs):
    async with factory() as session:
        row = await budget.reserve(session, tenant_id=tenant_id, key=key, **kwargs)
        await session.commit()
        return row


async def _snap(factory, tenant_id) -> budget.BudgetSnapshot:
    async with factory() as session:
        return await budget.snapshot(session, tenant_id)


async def _row(factory, tenant_id, key: str) -> BudgetReservation:
    async with factory() as session:
        return await budget._by_key(session, tenant_id, key)


class _Client:
    """A DeerFlow client that reports a fixed thread usage (or fails to)."""

    def __init__(self, usage=(10, 5), fail=False):
        self.usage = usage
        self.fail = fail
        self.trace_id = None
        self.usage_reads = 0

    async def get_thread_token_usage(self, thread_id):  # noqa: ARG002
        self.usage_reads += 1
        if self.fail:
            raise DeerFlowError("usage endpoint down", status_code=502)
        return {"total_input_tokens": self.usage[0], "total_output_tokens": self.usage[1], "by_model": {"m": {}}}

    async def aclose(self) -> None:
        return None


# --- reserve ---------------------------------------------------------------


async def test_a_reserve_sets_a_cap_aside_and_reports_it_apart_from_charged(ledger_db) -> None:
    tenant = await _tenant(ledger_db)

    row = await _reserve(ledger_db, tenant, "run:1")

    assert row.reserved_tokens == RESERVE
    snap = await _snap(ledger_db, tenant)
    assert (snap.charged, snap.reserved, snap.available) == (0, RESERVE, LIMIT - RESERVE)


async def test_the_cap_is_clipped_to_what_is_still_available(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    for index in range(3):
        await _reserve(ledger_db, tenant, f"run:{index}")

    last = await _reserve(ledger_db, tenant, "run:last")

    assert last.reserved_tokens == LIMIT - 3 * RESERVE
    assert (await _snap(ledger_db, tenant)).available == 0


async def test_a_tenant_without_budget_is_refused_with_who_and_why(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    for index in range(4):
        await _reserve(ledger_db, tenant, f"run:{index}")

    with pytest.raises(budget.BudgetExceeded) as refused:
        await _reserve(ledger_db, tenant, "run:5")

    message = str(refused.value)
    assert refused.value.status_code == 429
    assert "platform quota" in message  # who refused
    assert f"limit {LIMIT}" in message and "reserved by runs in flight" in message  # why
    assert refused.value.snapshot.reserved == LIMIT
    assert await _row(ledger_db, tenant, "run:5") is None


async def test_reserved_runs_count_against_new_ones_not_only_confirmed_usage(ledger_db) -> None:
    """The soft-limit hole: admission used to look at confirmed usage only."""
    tenant = await _tenant(ledger_db)
    async with ledger_db() as session:
        session.add(UsageRecord(tenant_id=tenant, run_id="t-old", input_tokens=400, output_tokens=0))
        await session.commit()
    await _reserve(ledger_db, tenant, "run:a")  # 300
    await _reserve(ledger_db, tenant, "run:b")  # 300 -> 1000 used up

    with pytest.raises(budget.BudgetExceeded):
        await _reserve(ledger_db, tenant, "run:c")


async def test_a_repeated_reserve_takes_no_second_cap(ledger_db) -> None:
    tenant = await _tenant(ledger_db)

    first = await _reserve(ledger_db, tenant, "run:dup")
    again = await _reserve(ledger_db, tenant, "run:dup")

    assert again.id == first.id
    assert (await _snap(ledger_db, tenant)).reserved == RESERVE


async def test_reserve_is_off_when_the_limit_is_zero(ledger_db, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "daily_token_quota", 0)
    tenant = await _tenant(ledger_db)

    assert await _reserve(ledger_db, tenant, "run:x") is None
    assert await _row(ledger_db, tenant, "run:x") is None


async def test_an_unreachable_ledger_refuses_the_run_instead_of_letting_it_through(
    ledger_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import OperationalError

    tenant = await _tenant(ledger_db)

    async def _down(*args, **kwargs):  # noqa: ARG001
        raise OperationalError("select", {}, OSError("connection refused"))

    monkeypatch.setattr(budget, "snapshot", _down)

    with pytest.raises(budget.BudgetUnavailable) as refused:
        await _reserve(ledger_db, tenant, "run:y")

    assert refused.value.status_code == 503
    assert "never admitted without a reservation" in str(refused.value)


# --- settle ----------------------------------------------------------------


async def test_settling_at_actual_returns_the_difference(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    await _reserve(ledger_db, tenant, "run:1")

    async with ledger_db() as session:
        # The usage snapshot and the settlement land in one transaction.
        session.add(UsageRecord(tenant_id=tenant, run_id="t-1", input_tokens=60, output_tokens=40))
        await budget.settle_actual(session, tenant_id=tenant, key="run:1", actual_tokens=100)
        await session.commit()

    snap = await _snap(ledger_db, tenant)
    assert (snap.charged, snap.reserved, snap.available) == (100, 0, LIMIT - 100)
    row = await _row(ledger_db, tenant, "run:1")
    assert (row.state, row.charged_tokens) == (budget.SETTLED, 100)


async def test_a_run_that_overruns_its_cap_is_charged_what_it_used(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    await _reserve(ledger_db, tenant, "run:1")
    async with ledger_db() as session:
        session.add(UsageRecord(tenant_id=tenant, run_id="t-1", input_tokens=RESERVE + 50, output_tokens=0))
        await budget.settle_actual(session, tenant_id=tenant, key="run:1", actual_tokens=RESERVE + 50)
        await session.commit()

    assert (await _snap(ledger_db, tenant)).charged == RESERVE + 50


async def test_release_returns_the_whole_cap(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    await _reserve(ledger_db, tenant, "run:1")

    async with ledger_db() as session:
        await budget.release(session, tenant_id=tenant, key="run:1", reason="the gateway refused with 422")
        await session.commit()

    snap = await _snap(ledger_db, tenant)
    assert (snap.charged, snap.reserved, snap.available) == (0, 0, LIMIT)


async def test_forfeit_charges_the_whole_cap_and_it_is_not_reusable(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    await _reserve(ledger_db, tenant, "run:1")

    async with ledger_db() as session:
        await budget.forfeit(session, tenant_id=tenant, key="run:1", outcome="failed", reason="timeout")
        await session.commit()

    snap = await _snap(ledger_db, tenant)
    assert (snap.charged, snap.reserved, snap.available) == (RESERVE, 0, LIMIT - RESERVE)


async def test_a_settlement_is_idempotent_and_the_first_one_wins(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    await _reserve(ledger_db, tenant, "run:1")

    async with ledger_db() as session:
        await budget.release(session, tenant_id=tenant, key="run:1")
        await session.commit()
    async with ledger_db() as session:
        # A retry, and a late reaper, after the run was already released.
        await budget.release(session, tenant_id=tenant, key="run:1")
        await budget.forfeit(session, tenant_id=tenant, key="run:1", outcome="expired")
        await budget.settle_actual(session, tenant_id=tenant, key="run:1", actual_tokens=999)
        await session.commit()

    row = await _row(ledger_db, tenant, "run:1")
    assert (row.state, row.charged_tokens) == (budget.RELEASED, 0)
    assert (await _snap(ledger_db, tenant)).charged == 0


async def test_settling_an_unknown_key_is_a_no_op(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    async with ledger_db() as session:
        assert await budget.release(session, tenant_id=tenant, key="run:never") is None


# --- settlement of a conversation -------------------------------------------


async def test_a_conversation_settles_at_its_share_of_the_thread(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    async with ledger_db() as session:
        # The thread already carried 40 tokens before this run.
        session.add(UsageRecord(tenant_id=tenant, run_id="th-1", input_tokens=30, output_tokens=10))
        await session.commit()
    await _reserve(ledger_db, tenant, "run:1", thread_id="th-1")

    async with ledger_db() as session:
        await budget.begin_dispatch(session, tenant_id=tenant, key="run:1", thread_id="th-1")
        await session.commit()
    async with ledger_db() as session:
        await budget.settle_conversation(
            session,
            client=_Client(usage=(90, 30)),  # the thread now totals 120
            tenant_id=tenant,
            agent_id=None,
            key="run:1",
            thread_id="th-1",
        )
        await session.commit()

    row = await _row(ledger_db, tenant, "run:1")
    assert (row.state, row.charged_tokens, row.baseline_tokens) == (budget.SETTLED, 80, 40)
    snap = await _snap(ledger_db, tenant)
    # The snapshot of the thread is what charged counts: 120, not 40 + 80 + cap.
    assert (snap.charged, snap.reserved) == (120, 0)


async def test_unreadable_usage_keeps_the_whole_cap(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    await _reserve(ledger_db, tenant, "run:1")

    async with ledger_db() as session:
        await budget.settle_conversation(
            session, client=_Client(fail=True), tenant_id=tenant, agent_id=None, key="run:1", thread_id="th-1"
        )
        await session.commit()

    row = await _row(ledger_db, tenant, "run:1")
    assert (row.state, row.outcome, row.charged_tokens) == (budget.FORFEITED, "usage_incomplete", RESERVE)
    assert "could not be read" in row.reason


async def test_a_failure_before_dispatch_releases_and_never_reads_usage(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    await _reserve(ledger_db, tenant, "run:1")
    client = _Client()

    async with ledger_db() as session:
        await budget.settle_conversation(
            session,
            client=client,
            tenant_id=tenant,
            agent_id=None,
            key="run:1",
            thread_id=None,
            dispatched=False,
            failed=True,
            reason="could not create a thread",
        )
        await session.commit()

    assert (await _row(ledger_db, tenant, "run:1")).state == budget.RELEASED
    assert client.usage_reads == 0


async def test_a_failure_after_dispatch_is_charged_what_it_used(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    await _reserve(ledger_db, tenant, "run:1")

    async with ledger_db() as session:
        await budget.settle_conversation(
            session,
            client=_Client(usage=(20, 5)),
            tenant_id=tenant,
            agent_id=None,
            key="run:1",
            thread_id="th-1",
            failed=True,
            reason="run failed: timeout",
        )
        await session.commit()

    row = await _row(ledger_db, tenant, "run:1")
    assert (row.state, row.outcome, row.charged_tokens) == (budget.SETTLED, "failed", 25)
    assert (await _snap(ledger_db, tenant)).reserved == 0


async def test_a_run_without_a_reservation_still_records_its_usage(ledger_db) -> None:
    """Runs queued before the ledger existed keep the old behaviour."""
    tenant = await _tenant(ledger_db)

    async with ledger_db() as session:
        result = await budget.settle_conversation(
            session, client=_Client(usage=(7, 3)), tenant_id=tenant, agent_id=None, key="run:old", thread_id="th-9"
        )
        await session.commit()

    assert result is None
    assert (await _snap(ledger_db, tenant)).charged == 10


async def test_a_run_written_off_as_lost_that_then_finishes_is_not_charged_twice(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    await _reserve(ledger_db, tenant, "run:1")
    async with ledger_db() as session:
        await budget.begin_dispatch(session, tenant_id=tenant, key="run:1", thread_id=None)
        await budget.settle_unknown(
            session, tenant_id=tenant, key="run:1", outcome=budget.OUTCOME_INTERRUPTED, reason="lease expired"
        )
        await session.commit()
    assert (await _snap(ledger_db, tenant)).charged == RESERVE

    async with ledger_db() as session:
        await budget.settle_conversation(
            session, client=_Client(usage=(40, 10)), tenant_id=tenant, agent_id=None, key="run:1", thread_id="th-1"
        )
        await session.commit()

    row = await _row(ledger_db, tenant, "run:1")
    assert (row.state, row.charged_tokens) == (budget.SETTLED, 50)
    # The snapshot (50) replaced the forfeited cap (300): not 350.
    assert (await _snap(ledger_db, tenant)).charged == 50


# --- unknown outcomes and the reaper ---------------------------------------


async def test_an_undispatched_lost_run_is_released_and_a_dispatched_one_forfeits(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    await _reserve(ledger_db, tenant, "run:queued")
    await _reserve(ledger_db, tenant, "run:running")
    async with ledger_db() as session:
        await budget.begin_dispatch(session, tenant_id=tenant, key="run:running", thread_id=None)
        for key in ("run:queued", "run:running"):
            await budget.settle_unknown(
                session, tenant_id=tenant, key=key, outcome=budget.OUTCOME_INTERRUPTED, reason="worker died"
            )
        await session.commit()

    assert (await _row(ledger_db, tenant, "run:queued")).state == budget.RELEASED
    assert (await _row(ledger_db, tenant, "run:running")).state == budget.FORFEITED


async def test_the_reaper_settles_reservations_that_outlived_their_run(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    run_id = uuid.uuid4()
    chat_id = uuid.uuid4()
    async with ledger_db() as session:
        agent = Agent(tenant_id=tenant, name="a", definition={}, deerflow_agent_name="a", status="published")
        session.add(agent)
        await session.flush()
        session.add(
            PlatformRun(
                id=run_id,
                tenant_id=tenant,
                agent_id=agent.id,
                agent_name="a",
                deerflow_user_id="u",
                status=run_service.SUCCEEDED,
                message="hi",
            )
        )
        await session.commit()
    await _reserve(ledger_db, tenant, budget.run_key(run_id), run_id=run_id)
    await _reserve(ledger_db, tenant, f"chat:{chat_id}")
    await _reserve(ledger_db, tenant, "chat:fresh")
    async with ledger_db() as session:
        stale = await budget._by_key(session, tenant, f"chat:{chat_id}")
        stale.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        await session.commit()

    async with ledger_db() as session:
        healed = await budget.reap(session)
    async with ledger_db() as session:
        again = await budget.reap(session)

    assert (healed, again) == (2, 0)
    # Neither was dispatched, so both are returned; the fresh chat is untouched.
    assert (await _row(ledger_db, tenant, budget.run_key(run_id))).state == budget.RELEASED
    assert (await _row(ledger_db, tenant, f"chat:{chat_id}")).state == budget.RELEASED
    assert (await _row(ledger_db, tenant, "chat:fresh")).state == budget.RESERVED


# --- a paused run (R-8.12 path B) -------------------------------------------


async def test_a_paused_run_keeps_its_reservation_and_records_no_usage(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    await _reserve(ledger_db, tenant, "run:1", thread_id="th-1")
    async with ledger_db() as session:
        await budget.begin_dispatch(session, tenant_id=tenant, key="run:1", thread_id="th-1")
        await session.commit()

    async with ledger_db() as session:
        row = await budget.hold(session, tenant_id=tenant, key="run:1")
        await session.commit()
        assert row.outcome == budget.OUTCOME_PAUSED

    async with ledger_db() as session:
        usage_rows = list(await session.scalars(select(UsageRecord)))
    assert usage_rows == []  # nothing was recorded while paused
    snap = await _snap(ledger_db, tenant)
    assert (snap.charged, snap.reserved) == (0, RESERVE)  # held, not consumed, not released

    # The run resumes and ends: one settlement, as if it had never paused.
    async with ledger_db() as session:
        await budget.settle_conversation(
            session, client=_Client(usage=(8, 2)), tenant_id=tenant, agent_id=None, key="run:1", thread_id="th-1"
        )
        await session.commit()
    row = await _row(ledger_db, tenant, "run:1")
    assert (row.state, row.charged_tokens) == (budget.SETTLED, 10)


async def test_the_approval_follow_up_turn_is_its_own_reserved_run(ledger_db) -> None:
    """R-8.12 path A queues a fresh run after a card decision; it reserves like any other."""
    tenant = await _tenant(ledger_db)
    async with ledger_db() as session:
        agent = Agent(tenant_id=tenant, name="a", definition={}, deerflow_agent_name="a", status="published")
        session.add(agent)
        await session.commit()
        follow_up = await run_service.submit(
            session,
            tenant_id=tenant,
            agent=agent,
            deerflow_user_id="u",
            message="approved, run it again",
            channel_context={"confirmation_decision": "approve"},
        )

    row = await _row(ledger_db, tenant, budget.run_key(follow_up.id))
    assert (row.state, row.run_id) == (budget.RESERVED, follow_up.id)


# --- the queue and the worker ------------------------------------------------


async def _agent(factory, tenant) -> Agent:
    async with factory() as session:
        agent = Agent(tenant_id=tenant, name="a", definition={}, deerflow_agent_name="a", status="published")
        session.add(agent)
        await session.commit()
        return agent


async def _submit(factory, tenant, agent, **kwargs) -> PlatformRun:
    async with factory() as session:
        return await run_service.submit(
            session, tenant_id=tenant, agent=agent, deerflow_user_id="u", message="hi", **kwargs
        )


async def test_submit_reserves_in_the_transaction_that_writes_the_run(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    agent = await _agent(ledger_db, tenant)

    run = await _submit(ledger_db, tenant, agent)

    row = await _row(ledger_db, tenant, budget.run_key(run.id))
    assert (row.state, row.reserved_tokens, row.run_id) == (budget.RESERVED, RESERVE, run.id)


async def test_submit_refuses_a_tenant_without_budget_and_writes_no_run(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    agent = await _agent(ledger_db, tenant)
    for _ in range(4):
        await _submit(ledger_db, tenant, agent)

    with pytest.raises(budget.BudgetExceeded):
        await _submit(ledger_db, tenant, agent)

    async with ledger_db() as session:
        runs = list(await session.scalars(select(PlatformRun)))
    assert len(runs) == 4


async def _claim_and_run(factory, client, *, adapter=None) -> PlatformRun:
    async with factory() as session:
        # ``claim_next`` uses a Postgres interval; the claim is not what is
        # under test, so the run is simply moved to running.
        run = await session.scalar(select(PlatformRun).where(PlatformRun.status == run_service.QUEUED))
        assert run is not None
        run.status = run_service.RUNNING
        run.lease_owner = "w-1"
        await session.commit()
        await runner.execute_run(session, run, client_factory=lambda _user: client, adapter=adapter)
        return run


class _ConversationClient(_Client):
    def __init__(self, *, usage=(10, 5), fail=False, run_error: DeerFlowError | None = None, thread_error=None):
        super().__init__(usage=usage, fail=fail)
        self.run_error = run_error
        self.thread_error = thread_error

    async def create_thread(self, payload):  # noqa: ARG002
        if self.thread_error:
            raise self.thread_error
        return {"thread_id": "th-1"}

    async def run_wait(self, thread_id, payload):  # noqa: ARG002
        if self.run_error:
            raise self.run_error
        return {"status": "completed", "messages": [{"role": "assistant", "content": "ok"}]}

    async def create_run(self, thread_id, payload):  # noqa: ARG002
        if self.run_error:
            raise self.run_error
        return {"run_id": "gr-1"}

    async def get_run(self, thread_id, run_id):  # noqa: ARG002
        return {"run_id": "gr-1", "status": "success"}

    async def get_thread(self, thread_id):  # noqa: ARG002
        return {
            "thread_id": "th-1",
            "status": "idle",
            "interrupts": {},
            "values": {"messages": [{"type": "ai", "content": "ok"}]},
        }


async def test_a_finished_run_settles_at_actual_and_frees_the_rest(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    agent = await _agent(ledger_db, tenant)
    run = await _submit(ledger_db, tenant, agent)

    await _claim_and_run(ledger_db, _ConversationClient(usage=(10, 5)))

    row = await _row(ledger_db, tenant, budget.run_key(run.id))
    assert (row.state, row.outcome, row.charged_tokens) == (budget.SETTLED, "completed", 15)
    snap = await _snap(ledger_db, tenant)
    assert (snap.charged, snap.reserved, snap.available) == (15, 0, LIMIT - 15)


async def test_a_run_refused_by_the_gateway_gives_the_reservation_back(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    agent = await _agent(ledger_db, tenant)
    run = await _submit(ledger_db, tenant, agent)

    client = _ConversationClient(run_error=DeerFlowError("422 unprocessable", status_code=422))
    await _claim_and_run(ledger_db, client)

    row = await _row(ledger_db, tenant, budget.run_key(run.id))
    assert (row.state, row.outcome, row.charged_tokens) == (budget.RELEASED, "not_dispatched", 0)
    assert client.usage_reads == 0
    assert (await _snap(ledger_db, tenant)).available == LIMIT


async def test_a_thread_that_could_not_be_created_gives_the_reservation_back(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    agent = await _agent(ledger_db, tenant)
    run = await _submit(ledger_db, tenant, agent)

    await _claim_and_run(ledger_db, _ConversationClient(thread_error=DeerFlowError("gateway down")))

    assert (await _row(ledger_db, tenant, budget.run_key(run.id))).state == budget.RELEASED


async def test_a_timeout_after_dispatch_settles_at_actual_when_it_can_be_read(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    agent = await _agent(ledger_db, tenant)
    run = await _submit(ledger_db, tenant, agent)

    await _claim_and_run(
        ledger_db, _ConversationClient(usage=(50, 20), run_error=DeerFlowError("the run timed out"))
    )

    row = await _row(ledger_db, tenant, budget.run_key(run.id))
    assert (row.state, row.outcome, row.charged_tokens) == (budget.SETTLED, "failed", 70)
    async with ledger_db() as session:
        stored = await session.get(PlatformRun, run.id)
    assert stored.status == run_service.FAILED


async def test_a_timeout_after_dispatch_with_unreadable_usage_forfeits_the_cap(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    agent = await _agent(ledger_db, tenant)
    run = await _submit(ledger_db, tenant, agent)

    await _claim_and_run(
        ledger_db, _ConversationClient(fail=True, run_error=DeerFlowError("502 bad gateway", status_code=502))
    )

    row = await _row(ledger_db, tenant, budget.run_key(run.id))
    assert (row.state, row.charged_tokens) == (budget.FORFEITED, RESERVE)


async def test_an_expired_lease_interrupts_the_run_and_settles_its_reservation(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    agent = await _agent(ledger_db, tenant)
    dispatched = await _submit(ledger_db, tenant, agent)
    queued = await _submit(ledger_db, tenant, agent)
    async with ledger_db() as session:
        run = await session.get(PlatformRun, dispatched.id)
        run.status = run_service.RUNNING
        run.lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)
        await budget.begin_dispatch(session, tenant_id=tenant, key=budget.run_key(run.id), thread_id=None)
        await session.commit()

    async with ledger_db() as session:
        assert await run_service.reap_expired(session) == 1

    assert (await _row(ledger_db, tenant, budget.run_key(dispatched.id))).state == budget.FORFEITED
    assert (await _row(ledger_db, tenant, budget.run_key(queued.id))).state == budget.RESERVED
    async with ledger_db() as session:
        assert (await session.get(PlatformRun, dispatched.id)).status == run_service.INTERRUPTED


# --- conversation classification --------------------------------------------


@pytest.mark.parametrize("code", [400, 401, 403, 404, 405, 413, 415, 422, 429])
async def test_a_refusal_at_the_http_stage_is_not_a_dispatch(code: int) -> None:
    client = _ConversationClient(run_error=DeerFlowError("refused", status_code=code))
    with pytest.raises(ConversationError) as failed:
        await run_conversation(client, agent_name="a", message="hi", thread_id="th-1")
    assert failed.value.dispatched is False


@pytest.mark.parametrize("code", [None, 408, 409, 500, 502, 504])
async def test_a_5xx_timeout_or_conflict_may_have_been_dispatched(code: int | None) -> None:
    client = _ConversationClient(run_error=DeerFlowError("boom", status_code=code))
    with pytest.raises(ConversationError) as failed:
        await run_conversation(client, agent_name="a", message="hi", thread_id="th-1")
    assert failed.value.dispatched is True


# --- what the callers see ----------------------------------------------------


async def test_quota_says_429_with_a_reason_once_confirmed_use_is_exhausted(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    async with ledger_db() as session:
        session.add(User(tenant_id=tenant, external_subject="alice", deerflow_user_id="df-alice"))
        session.add(UsageRecord(tenant_id=tenant, run_id="t", input_tokens=LIMIT, output_tokens=0))
        await session.commit()

    async with ledger_db() as session:
        response = await quota_router.get_quota("df-alice", session=session)

    assert response.status_code == 429
    import json

    body = json.loads(response.body)
    assert body["allowed"] is False and "consumed its token budget" in body["reason"]
    assert (body["charged"], body["reserved"]) == (LIMIT, 0)


async def test_quota_lets_an_admitted_run_continue_while_others_hold_the_rest(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    async with ledger_db() as session:
        session.add(User(tenant_id=tenant, external_subject="alice", deerflow_user_id="df-alice"))
        await session.commit()
    for index in range(4):
        await _reserve(ledger_db, tenant, f"run:{index}")  # everything is reserved

    async with ledger_db() as session:
        response = await quota_router.get_quota("df-alice", session=session)

    import json

    body = json.loads(response.body)
    assert response.status_code == 200 and body["allowed"] is True
    assert (body["charged"], body["reserved"], body["available"]) == (0, LIMIT, 0)


async def test_usage_reports_charged_and_reserved_as_two_numbers(ledger_db, monkeypatch) -> None:
    tenant = await _tenant(ledger_db)
    await _reserve(ledger_db, tenant, "run:1")
    principal = PlatformPrincipal(tenant_slug="acme", user_id="alice", role="owner", deerflow_user_id="df-alice")

    async def _resolve(session, slug):  # noqa: ARG001
        return tenant

    monkeypatch.setattr(usage_router, "resolve_tenant_id", _resolve)
    async with ledger_db() as session:
        report = await usage_router.get_usage(principal=principal, session=session)
        rows = await usage_router.list_reservations(principal=principal, session=session)

    assert (report["charged"], report["reserved"], report["used"]) == (0, RESERVE, 0)
    assert report["available"] == LIMIT - RESERVE
    assert [row["state"] for row in rows] == [budget.RESERVED]


async def test_a_refusal_reaches_the_client_as_a_readable_429() -> None:
    import json

    from app.main import _budget_refusal

    exc = budget.BudgetExceeded(budget.BudgetSnapshot(limit=LIMIT, charged=700, reserved=300))
    response = await _budget_refusal(None, exc)

    body = json.loads(response.body)
    assert response.status_code == 429
    assert "platform quota" in body["detail"]
    assert body["budget"]["available"] == 0


def test_the_new_read_routes_declare_their_permission() -> None:
    from app.auth.roles import PERMISSIONS

    route_permission = {"/platform/v1/usage": "usage:read", "/platform/v1/usage/reservations": "usage:read"}
    for role, granted in PERMISSIONS.items():
        for permission in route_permission.values():
            assert permission in granted, f"{role} lacks {permission}"
