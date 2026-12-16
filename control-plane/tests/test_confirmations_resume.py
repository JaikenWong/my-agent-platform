"""Path B (pause / resume) of the tool confirmation, on a real (SQLite) ledger.

The Gateway is out of the picture here; ``tests/e2e/test_gateway_pause_resume.py``
runs the same flows against a real one. These tests pin the platform side:
who may decide, what is written once, which race has which winner.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.config import settings
from app.models import Agent, BudgetReservation, PendingConfirmation, PlatformRun, PlatformRunEvent, Tenant
from app.schemas import ConfirmationPolicy
from app.services import budget
from app.services import confirmations as confirm_service
from app.services import runs as run_service

OWNER = "owner-1"


class _Card:
    def __init__(self, **kwargs) -> None:
        self.__dict__.update(kwargs)


class _Adapter:
    name = "feishu"

    def __init__(self) -> None:
        self.cards: list[_Card] = []
        self.replies: list[str] = []
        self.fail_card = False

    async def send_confirmation_card(self, **kwargs):
        if self.fail_card:
            raise RuntimeError("feishu 99991663: card denied")
        self.cards.append(_Card(**kwargs))
        return f"card-{len(self.cards)}"

    async def reply(self, message, text):  # noqa: ARG002
        self.replies.append(text)
        return "om_reply"


@pytest.fixture(autouse=True)
def _path_b_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "confirmation_default_mode", "resume")
    monkeypatch.setattr(settings, "daily_token_quota", 100_000)
    monkeypatch.setattr(settings, "run_token_reserve", 5_000)


async def _seed(factory, *, confirmation: dict | None = None):
    async with factory() as session:
        tenant = Tenant(slug="acme", name="acme")
        session.add(tenant)
        await session.commit()
        agent = Agent(
            tenant_id=tenant.id,
            name="lead_agent",
            definition={
                "schema_version": "1.0",
                "name": "lead-agent",
                "system_prompt": "x",
                "confirmation": confirmation or {"tools": ["write_file"], "timeout_seconds": 30},
            },
            deerflow_agent_name="lead_agent",
            status="published",
        )
        session.add(agent)
        await session.commit()
        return tenant.id, agent


async def _running_run(factory, tenant_id, agent, *, thread="thread-1", after_run_id=None) -> uuid.UUID:
    async with factory() as session:
        run = await run_service.submit(
            session,
            tenant_id=tenant_id,
            agent=agent,
            deerflow_user_id=OWNER,
            message="write it",
            trace_id=f"tr-{uuid.uuid4().hex[:6]}",
            channel_context={"channel": "feishu", "chat_id": "oc_1", "user_id": "on_alice", "message_id": "om_1"},
            after_run_id=after_run_id,
        )
        run.status = run_service.RUNNING
        run.lease_owner = "w1"
        run.thread_id = thread
        await session.commit()
        return run.id


async def _check(
    factory, adapter, *, call="call-1", args=None, tool="write_file", caps=("interrupt",), thread="thread-1"
):
    async with factory() as session:
        return await confirm_service.check_tool_call(
            session,
            user_id=OWNER,
            tool=tool,
            args=args or {"path": "/a"},
            thread_id=thread,
            tool_call_id=call,
            capabilities=list(caps),
            adapter=adapter,
        )


async def _row(factory, run_id, call="call-1") -> PendingConfirmation:
    async with factory() as session:
        return await session.scalar(
            select(PendingConfirmation).where(
                PendingConfirmation.run_id == run_id, PendingConfirmation.tool_call_id == call
            )
        )


async def _run(factory, run_id) -> PlatformRun:
    async with factory() as session:
        return await session.scalar(
            select(PlatformRun).where(PlatformRun.id == run_id).execution_options(populate_existing=True)
        )


class _Interrupt:
    def __init__(self, id, value) -> None:
        self.id, self.value = id, value


async def _pause(factory, run_id, rows) -> None:
    """What the worker does when it sees the thread's interrupts."""
    async with factory() as session:
        run = await session.get(PlatformRun, run_id)
        matched, unknown = await confirm_service.bind_interrupts(
            session,
            run=run,
            interrupts=[
                _Interrupt(
                    f"int-{row.tool_call_id}",
                    {"kind": confirm_service.INTERRUPT_KIND, "confirmation_id": str(row.id)},
                )
                for row in rows
            ],
        )
        assert len(matched) == len(rows) and not unknown
        await run_service.mark_paused(
            session, run, deerflow_run_id="gw-1", confirmations=matched, reason="confirmation"
        )
        await session.commit()


async def _click(factory, row, decision, adapter, *, user="on_alice", token=None):
    async with factory() as session:
        return await confirm_service.decide_from_card(
            session,
            confirmation_id=str(row.id),
            decision=decision,
            action_token=token or row.action_token,
            operator_user_id=user,
            adapter=adapter,
        )


# -- mode selection --------------------------------------------------------


def test_effective_mode_needs_capability_and_call_id(monkeypatch: pytest.MonkeyPatch) -> None:
    policy = ConfirmationPolicy(tools=["write_file"])
    assert confirm_service.effective_mode(policy, capabilities=["interrupt"], tool_call_id="c1") == "resume"
    assert confirm_service.effective_mode(policy, capabilities=[], tool_call_id="c1") == "refuse"
    assert confirm_service.effective_mode(policy, capabilities=["interrupt"], tool_call_id=None) == "refuse"


def test_effective_mode_agent_overrides_global_default(monkeypatch: pytest.MonkeyPatch) -> None:
    caps = ["interrupt"]
    refuse = ConfirmationPolicy(tools=["x"], mode="refuse")
    assert confirm_service.effective_mode(refuse, capabilities=caps, tool_call_id="c") == "refuse"
    monkeypatch.setattr(settings, "confirmation_default_mode", "refuse")
    plain = ConfirmationPolicy(tools=["x"])
    assert confirm_service.effective_mode(plain, capabilities=caps, tool_call_id="c") == "refuse"
    resume = ConfirmationPolicy(tools=["x"], mode="resume")
    assert confirm_service.effective_mode(resume, capabilities=caps, tool_call_id="c") == "resume"


async def test_middleware_without_interrupt_capability_falls_back_to_path_a(ledger_db) -> None:
    tenant_id, agent = await _seed(ledger_db)
    run_id = await _running_run(ledger_db, tenant_id, agent)
    adapter = _Adapter()
    verdict = await _check(ledger_db, adapter, caps=())
    assert verdict.action == "await_confirmation"
    async with ledger_db() as session:
        row = await session.scalar(select(PendingConfirmation).where(PendingConfirmation.run_id == run_id))
    assert row.mode == "refuse" and row.interrupt_id is None


# -- the check -------------------------------------------------------------


async def test_check_opens_one_confirmation_and_replay_is_idempotent(ledger_db) -> None:
    tenant_id, agent = await _seed(ledger_db)
    run_id = await _running_run(ledger_db, tenant_id, agent)
    adapter = _Adapter()

    first = await _check(ledger_db, adapter)
    again = await _check(ledger_db, adapter)

    assert first.action == "interrupt" and again.action == "interrupt"
    assert first.confirmation_id == again.confirmation_id
    assert len(adapter.cards) == 1, "the replayed node must not send a second card"
    async with ledger_db() as session:
        rows = list(await session.scalars(select(PendingConfirmation).where(PendingConfirmation.run_id == run_id)))
    assert len(rows) == 1 and rows[0].mode == "resume" and rows[0].tool_call_id == "call-1"


async def test_two_tool_calls_get_two_confirmations(ledger_db) -> None:
    tenant_id, agent = await _seed(ledger_db)
    run_id = await _running_run(ledger_db, tenant_id, agent)
    adapter = _Adapter()
    a = await _check(ledger_db, adapter, call="call-a", args={"path": "/a"})
    b = await _check(ledger_db, adapter, call="call-b", args={"path": "/b"})
    assert a.confirmation_id != b.confirmation_id and len(adapter.cards) == 2
    row_a, row_b = await _row(ledger_db, run_id, "call-a"), await _row(ledger_db, run_id, "call-b")
    assert row_a.args_digest != row_b.args_digest


async def test_replay_with_different_arguments_is_refused(ledger_db) -> None:
    tenant_id, agent = await _seed(ledger_db)
    await _running_run(ledger_db, tenant_id, agent)
    adapter = _Adapter()
    await _check(ledger_db, adapter, args={"path": "/a"})
    verdict = await _check(ledger_db, adapter, args={"path": "/etc/passwd"})
    assert verdict.action == "deny"
    assert "not the ones the user was asked to confirm" in verdict.message
    assert len(adapter.cards) == 1


async def test_card_send_failure_is_a_refusal_with_the_reason(ledger_db) -> None:
    tenant_id, agent = await _seed(ledger_db)
    run_id = await _running_run(ledger_db, tenant_id, agent)
    adapter = _Adapter()
    adapter.fail_card = True
    verdict = await _check(ledger_db, adapter)
    assert verdict.action == "deny"
    assert "card-denied" in verdict.message.replace(" ", "-") or "card denied" in verdict.message
    row = await _row(ledger_db, run_id)
    assert row.status == "send_failed"
    replay = await _check(ledger_db, adapter)
    assert replay.action == "deny", "a replay of an undelivered call must stay refused"


async def test_tool_outside_the_policy_is_allowed(ledger_db) -> None:
    tenant_id, agent = await _seed(ledger_db)
    await _running_run(ledger_db, tenant_id, agent)
    verdict = await _check(ledger_db, _Adapter(), tool="read_file")
    assert verdict.action == "allow"


# -- decisions -------------------------------------------------------------


async def test_approve_queues_the_resume_and_locks_the_digest(ledger_db) -> None:
    tenant_id, agent = await _seed(ledger_db)
    run_id = await _running_run(ledger_db, tenant_id, agent)
    adapter = _Adapter()
    await _check(ledger_db, adapter)
    row = await _row(ledger_db, run_id)
    await _pause(ledger_db, run_id, [row])
    assert (await _run(ledger_db, run_id)).status == run_service.PAUSED

    outcome = await _click(ledger_db, row, "approve", adapter)
    assert outcome["ok"] is True

    run = await _run(ledger_db, run_id)
    assert run.status == run_service.QUEUED and run.lease_owner is None
    ((interrupt_id, payload),) = run.resume_command["resume"].items()
    assert interrupt_id == "int-call-1"
    assert payload["decision"] == "approve"
    assert payload["args_digest"] == row.args_digest
    assert payload["tool_call_id"] == "call-1"
    assert payload["decided_by"] == "on_alice"
    assert (await _row(ledger_db, run_id)).status == "approved"


async def test_reject_resume_command_says_who_and_why(ledger_db) -> None:
    tenant_id, agent = await _seed(ledger_db)
    run_id = await _running_run(ledger_db, tenant_id, agent)
    adapter = _Adapter()
    await _check(ledger_db, adapter)
    row = await _row(ledger_db, run_id)
    await _pause(ledger_db, run_id, [row])
    await _click(ledger_db, row, "reject", adapter)
    payload = (await _run(ledger_db, run_id)).resume_command["resume"]["int-call-1"]
    assert payload["decision"] == "reject"
    assert "on_alice" in payload["message"] and "write_file" in payload["message"]


async def test_non_speaker_cannot_decide_and_run_stays_paused(ledger_db) -> None:
    tenant_id, agent = await _seed(ledger_db)
    run_id = await _running_run(ledger_db, tenant_id, agent)
    adapter = _Adapter()
    await _check(ledger_db, adapter)
    row = await _row(ledger_db, run_id)
    await _pause(ledger_db, run_id, [row])

    denied = await _click(ledger_db, row, "approve", adapter, user="on_mallory")
    assert denied["ok"] is False and "原发言人" in denied["toast"]
    bad_token = await _click(ledger_db, row, "approve", adapter, token="nope")
    assert bad_token["ok"] is False
    assert (await _run(ledger_db, run_id)).status == run_service.PAUSED
    assert (await _row(ledger_db, run_id)).status == "pending"


async def test_second_click_is_refused_and_resumes_nothing_twice(ledger_db) -> None:
    tenant_id, agent = await _seed(ledger_db)
    run_id = await _running_run(ledger_db, tenant_id, agent)
    adapter = _Adapter()
    await _check(ledger_db, adapter)
    row = await _row(ledger_db, run_id)
    await _pause(ledger_db, run_id, [row])
    assert (await _click(ledger_db, row, "approve", adapter))["ok"] is True
    second = await _click(ledger_db, row, "reject", adapter)
    assert second["ok"] is False
    run = await _run(ledger_db, run_id)
    assert run.resume_command["resume"]["int-call-1"]["decision"] == "approve"


async def test_parallel_interrupts_resume_only_when_all_are_decided(ledger_db) -> None:
    tenant_id, agent = await _seed(ledger_db)
    run_id = await _running_run(ledger_db, tenant_id, agent)
    adapter = _Adapter()
    await _check(ledger_db, adapter, call="call-a", args={"path": "/a"})
    await _check(ledger_db, adapter, call="call-b", args={"path": "/b"})
    a, b = await _row(ledger_db, run_id, "call-a"), await _row(ledger_db, run_id, "call-b")
    await _pause(ledger_db, run_id, [a, b])

    await _click(ledger_db, a, "approve", adapter)
    assert (await _run(ledger_db, run_id)).status == run_service.PAUSED, "one answer is not enough"
    await _click(ledger_db, b, "reject", adapter)

    run = await _run(ledger_db, run_id)
    assert run.status == run_service.QUEUED
    resume = run.resume_command["resume"]
    assert set(resume) == {"int-call-a", "int-call-b"}
    assert resume["int-call-a"]["decision"] == "approve" and resume["int-call-b"]["decision"] == "reject"


# -- timeout sweep ---------------------------------------------------------


async def _expire(factory, row) -> None:
    async with factory() as session:
        stale = await session.get(PendingConfirmation, row.id)
        stale.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()


async def test_sweep_rejects_on_timeout_and_resumes(ledger_db) -> None:
    tenant_id, agent = await _seed(ledger_db)
    run_id = await _running_run(ledger_db, tenant_id, agent)
    adapter = _Adapter()
    await _check(ledger_db, adapter)
    row = await _row(ledger_db, run_id)
    await _pause(ledger_db, run_id, [row])
    await _expire(ledger_db, row)

    async with ledger_db() as session:
        assert await confirm_service.sweep(session) == 1
    run = await _run(ledger_db, run_id)
    assert run.status == run_service.QUEUED
    payload = run.resume_command["resume"]["int-call-1"]
    assert payload["decision"] == "reject" and "automatically" in payload["message"]
    done = await _row(ledger_db, run_id)
    assert (done.status, done.decided_by) == ("expired", "timeout")

    late = await _click(ledger_db, row, "approve", adapter)
    assert late["ok"] is False, "a click after the timeout cannot turn it into an approval"
    async with ledger_db() as session:
        assert await confirm_service.sweep(session) == 0, "a second sweep (another replica) finds nothing to do"


async def test_late_click_on_expired_resumable_card_rejects_and_resumes(ledger_db) -> None:
    tenant_id, agent = await _seed(ledger_db)
    run_id = await _running_run(ledger_db, tenant_id, agent)
    adapter = _Adapter()
    await _check(ledger_db, adapter)
    row = await _row(ledger_db, run_id)
    await _pause(ledger_db, run_id, [row])
    await _expire(ledger_db, row)
    outcome = await _click(ledger_db, row, "approve", adapter)
    assert outcome["ok"] is False
    run = await _run(ledger_db, run_id)
    assert run.status == run_service.QUEUED
    assert run.resume_command["resume"]["int-call-1"]["decision"] == "reject"


# -- run state machine & budget --------------------------------------------


async def test_pause_holds_the_reservation_and_resume_keeps_it(ledger_db) -> None:
    tenant_id, agent = await _seed(ledger_db)
    run_id = await _running_run(ledger_db, tenant_id, agent)
    adapter = _Adapter()
    await _check(ledger_db, adapter)
    row = await _row(ledger_db, run_id)
    await _pause(ledger_db, run_id, [row])

    async with ledger_db() as session:
        held = await budget._by_key(session, tenant_id, budget.run_key(run_id))
    assert (held.state, held.outcome) == (budget.RESERVED, budget.OUTCOME_PAUSED)

    async with ledger_db() as session:
        assert await run_service.queue_resume(session, run_id, command={"resume": {"i": {}}}, reason="t") is True
    async with ledger_db() as session:
        assert await run_service.queue_resume(session, run_id, command={"resume": {"i": {}}}, reason="t") is False
    async with ledger_db() as session:
        events = list(
            await session.scalars(
                select(PlatformRunEvent.kind).where(PlatformRunEvent.run_id == run_id).order_by(PlatformRunEvent.seq)
            )
        )
    assert events.count("run.resumed") == 1 and "run.paused" in events


async def test_paused_run_is_not_claimable_and_resumed_run_is(ledger_db) -> None:
    tenant_id, agent = await _seed(ledger_db)
    run_id = await _running_run(ledger_db, tenant_id, agent)
    adapter = _Adapter()
    await _check(ledger_db, adapter)
    row = await _row(ledger_db, run_id)
    await _pause(ledger_db, run_id, [row])
    async with ledger_db() as session:
        assert await session.scalar(select(PlatformRun.id).where(run_service.claimable())) is None
    await _click(ledger_db, row, "approve", adapter)
    async with ledger_db() as session:
        assert await session.scalar(select(PlatformRun.id).where(run_service.claimable())) == run_id


async def test_fail_paused_charges_the_reservation(ledger_db) -> None:
    tenant_id, agent = await _seed(ledger_db)
    run_id = await _running_run(ledger_db, tenant_id, agent)
    adapter = _Adapter()
    await _check(ledger_db, adapter)
    row = await _row(ledger_db, run_id)
    await _pause(ledger_db, run_id, [row])
    async with ledger_db() as session:
        assert await run_service.fail_paused(session, run_id, error="gateway lost the thread") is True
    run = await _run(ledger_db, run_id)
    assert run.status == run_service.FAILED and "gateway lost the thread" in run.error
    async with ledger_db() as session:
        reservation = await budget._by_key(session, tenant_id, budget.run_key(run_id))
        assert isinstance(reservation, BudgetReservation) and reservation.state != budget.RESERVED


# -- conversation serialization --------------------------------------------


async def test_blocking_run_serializes_the_conversation(ledger_db) -> None:
    tenant_id, agent = await _seed(ledger_db)
    run_id = await _running_run(ledger_db, tenant_id, agent)
    adapter = _Adapter()
    await _check(ledger_db, adapter)
    row = await _row(ledger_db, run_id)
    async with ledger_db() as session:
        assert await run_service.blocking_run(session, tenant_id=tenant_id, thread_id="thread-1") is None
    await _pause(ledger_db, run_id, [row])
    async with ledger_db() as session:
        blocker = await run_service.blocking_run(session, tenant_id=tenant_id, thread_id="thread-1")
        assert blocker is not None and blocker.id == run_id
        assert await run_service.blocking_run(session, tenant_id=tenant_id, thread_id="other") is None

    follow_up = await _running_run(ledger_db, tenant_id, agent, thread="thread-1", after_run_id=run_id)
    async with ledger_db() as session:
        later = await session.get(PlatformRun, follow_up)
        later.status = run_service.QUEUED
        later.lease_owner = None
        await session.commit()
        claimable = set(await session.scalars(select(PlatformRun.id).where(run_service.claimable())))
    assert follow_up not in claimable, "a message behind a paused run waits for it"

    await _click(ledger_db, row, "approve", adapter)
    async with ledger_db() as session:
        claimable = set(await session.scalars(select(PlatformRun.id).where(run_service.claimable())))
    assert claimable == {run_id}, "the resumed run goes first; the follow-up still waits"
    async with ledger_db() as session:
        run = await session.get(PlatformRun, run_id)
        await run_service.mark_succeeded(session, run, reply="done", thread_id="thread-1")
    async with ledger_db() as session:
        claimable = set(await session.scalars(select(PlatformRun.id).where(run_service.claimable())))
    assert claimable == {follow_up}
