"""Native conversation queue isolation, budget accounting and fencing."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select

from app.config import settings
from app.models import Agent, BudgetReservation, UsageRecord
from app.schemas import AgentDefinition, ChatRequest
from app.security import PlatformPrincipal
from app.services import native, runs
from app.services.tenants import resolve_tenant_id

OWNER = PlatformPrincipal("acme", "alice", "owner", "user-alice")
MEMBER = PlatformPrincipal("acme", "alice", "member", "user-alice")
PROFILE = {"harness": "pi", "sandbox": "disabled", "memory_enabled": False}
TARGETS = {"harnesses": {"pi": "a"}, "sandboxes": ["disabled"], "model": "test"}
DEFINITION = {"name": "demo", "model": {"ref": "test"}, "system_prompt": "help", "runtime": PROFILE}


@pytest.fixture
async def setup(ledger_db, monkeypatch):
    monkeypatch.setattr(settings, "daily_token_quota", 10000000)
    async with ledger_db() as db:
        tenant = await resolve_tenant_id(db, "acme")
        agent = Agent(
            tenant_id=tenant,
            name="demo",
            deerflow_owner_user_id=OWNER.deerflow_user_id,
            definition=DEFINITION,
            status="published",
        )
        db.add(agent)
        await db.commit()
        token = uuid4()
        await native.register(db, tenant, token, TARGETS)
        await db.commit()
        yield db, agent, tenant, token


@pytest.mark.parametrize(
    "changes",
    [
        {"visibility": "tenant"},
        {"mcp": {"installations": []}},
        {"runtime": dict(PROFILE, memory_enabled=True)},
        {"runtime": dict(PROFILE, sandbox="gateway")},
        {"runtime": {"harness": "deerflow", "sandbox": "docker"}},
    ],
)
def test_reject_incompatible_configuration(changes):
    with pytest.raises(ValidationError):
        AgentDefinition.model_validate({**DEFINITION, **changes})


async def test_admission(setup):
    db, agent, tenant, token = setup
    assert not native.visible(agent, PlatformPrincipal("acme", "bob", "owner", "user-bob"))
    with pytest.raises(native.LeaseLost):
        await native.register(db, tenant, uuid4(), TARGETS)
    for expected, user, thread in [(403, MEMBER, None), (404, OWNER, "other")]:
        with pytest.raises(HTTPException) as error:
            await native.submit(db, agent, user, ChatRequest(message="hi", thread_id=thread), None)
        assert error.value.status_code == expected
    assert not await native.claim(db, tenant, token)
    assert not await native.slot(db, uuid4())


async def test_turns(setup):
    db, agent, tenant, token = setup
    run = await native.submit(db, agent, OWNER, ChatRequest(message="first"), "trace")
    assert runs.to_record(run).status == "queued"
    follow = ChatRequest(message="second", thread_id=run.thread_id)
    with pytest.raises(HTTPException, match="上一轮"):
        await native.submit(db, agent, OWNER, follow, None)
    key, target, history = await native.claim(db, tenant, token)
    assert key == run.id and target["build"] == "a" and history[-1]["content"] == "first"
    result = {"usage": [11, 4], "calls": 1, "tools": 0, "reply": "answer"}
    with pytest.raises(native.LeaseLost):
        await native.finish(db, tenant, uuid4(), key, result)
    await native.finish(db, tenant, token, key, result)
    with pytest.raises(native.LeaseLost):
        await native.finish(db, tenant, token, key, result)
    assert (await db.scalar(select(UsageRecord))).input_tokens == 11
    assert (await db.scalar(select(BudgetReservation))).charged_tokens == 15
    await native.submit(db, agent, OWNER, follow, None)
    key, _, messages = await native.claim(db, tenant, token)
    assert [m["content"] for m in messages] == ["help", "first", "answer", "second"]
    await native.finish(db, tenant, token, key, dict(result, usage=None))
    assert (await db.scalar(select(BudgetReservation).where(BudgetReservation.run_id == key))).state == "forfeited"
    agent.version += 1
    await db.commit()
    with pytest.raises(HTTPException, match="新会话"):
        await native.submit(db, agent, OWNER, follow, None)


@pytest.mark.parametrize("started", [False, True])
async def test_worker_lost(setup, started):
    db, agent, tenant, token = setup
    run = await native.submit(db, agent, OWNER, ChatRequest(message="hi"), None)
    past = datetime.now(UTC) - timedelta(minutes=10)
    if started:
        await native.claim(db, tenant, token)
        run.lease_expires_at = past
    else:
        run.created_at = past
    await db.commit()
    await native.sweep(db)
    assert run.status == "interrupted"
    assert (await db.scalar(select(BudgetReservation))).state == ("forfeited" if started else "released")
    assert not await native.claim(db, tenant, token)


async def test_private_observation_visibility_and_accounting(setup):
    from app.routers.traces import get_trace
    from app.services.observability import load_spans, overview, summarise_traces

    db, agent, tenant, token = setup
    await native.submit(db, agent, OWNER, ChatRequest(message="private-prompt"), "private")
    key, _, _ = await native.claim(db, tenant, token)
    step = {"kind": "model", "duration_ms": 10, "offset_ms": 5, "status": "ok", "input": 11, "output": 4}
    result = {"usage": [11, 4], "calls": 1, "tools": 0, "reply": "private-reply", "steps": [step], "duration_ms": 20}
    await native.finish(db, tenant, token, key, result)
    peer = PlatformPrincipal("acme", "bob", "owner", "user-bob")
    assert not await load_spans(db, tenant, viewer=peer.deerflow_user_id)
    assert not await load_spans(db, uuid4(), viewer=OWNER.deerflow_user_id)
    assert not await load_spans(db, tenant)
    with pytest.raises(HTTPException) as denied:
        await get_trace("private", peer, db)
    assert denied.value.status_code == 404
    trace = await get_trace("private", OWNER, db)
    assert [s["kind"] for s in trace["spans"]] == ["run", "model"]
    assert "private-prompt" not in str(trace) and "private-reply" not in str(trace)
    assert trace["overview"]["tokens"]["total"] == 15
    assert trace["overview"]["duration_ms"]["sum"] == 20
    assert len(await load_spans(db, tenant, viewer=OWNER.deerflow_user_id, kind="model")) == 1
    assert not await load_spans(db, tenant, viewer=OWNER.deerflow_user_id, agent_name="other")
    assert overview(summarise_traces(await load_spans(db, tenant, aggregate=True))) == trace["overview"]


async def test_long_turn_renews_lease_and_preserves_reservation(setup):
    db, agent, tenant, token = setup
    run = await native.submit(db, agent, OWNER, ChatRequest(message="hello"), "long")
    await native.claim(db, tenant, token)
    run.lease_expires_at = datetime.now(UTC) + timedelta(seconds=8)
    await db.commit()
    await native.renew(db, tenant, token, run.id)
    await db.commit()
    assert run.lease_expires_at.replace(tzinfo=UTC) > datetime.now(UTC) + timedelta(seconds=35)
    await native.sweep(db)
    assert run.status == runs.NATIVE_RUNNING
    assert (await db.scalar(select(BudgetReservation))).state == "reserved"
    await native.finish(db, tenant, token, run.id, {"usage": [3, 7], "calls": 1, "tools": 0, "reply": "ok"})
    assert (await db.scalar(select(BudgetReservation))).charged_tokens == 10
