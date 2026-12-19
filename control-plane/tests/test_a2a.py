from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.config import settings
from app.db import get_session
from app.models import Agent, AuditLog, BudgetReservation, PlatformRun
from app.routers import a2a
from app.routers import runs as run_api
from app.security import PlatformPrincipal, get_principal
from app.services import alerts, runs
from app.services.tenants import resolve_tenant_id
from app.workers import runner

ROOT = "/platform/v1/agents/example/a2a"
CARD = ROOT + "/.well-known/agent-card.json"
SEND = ROOT + "/message:send"


def message(text="synthetic question"):
    return {
        "message": {"role": "ROLE_USER", "messageId": "msg-1", "parts": [{"text": text}]},
        "configuration": {"returnImmediately": True},
    }


@pytest.fixture
async def client(ledger_db, monkeypatch):
    monkeypatch.setattr(settings, "identity_provider", "feishu")
    monkeypatch.setattr(settings, "public_url", "https://studio.test")
    monkeypatch.setattr(settings, "daily_token_quota", 10000)
    monkeypatch.setattr(settings, "run_token_reserve", 100)
    app = FastAPI()
    app.include_router(a2a.router)
    app.include_router(run_api.router)
    async with ledger_db() as db:
        tenant = await resolve_tenant_id(db, "acme")
        db.add(
            Agent(
                tenant_id=tenant,
                name="example",
                status="published",
                deerflow_agent_name="example",
                deerflow_owner_user_id="alice",
                definition={"display_name": "差旅助手", "system_prompt": "private"},
            )
        )
        await db.commit()

    async def session():
        async with ledger_db() as db:
            yield db

    def login(user="alice", role="owner", tenant="acme"):
        app.dependency_overrides[get_principal] = lambda: PlatformPrincipal(tenant, user, role, user)

    app.dependency_overrides[get_session] = session
    login()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://studio.test") as http:
        yield http, login


async def test_card_and_rejections(client):
    http, login = client
    card = (await http.get(CARD)).json()
    assert card["name"] == "差旅助手"
    assert card["supportedInterfaces"][0]["url"] == "https://studio.test" + ROOT
    assert "system_prompt" not in str(card)
    assert (await http.get(CARD, headers={"A2A-Version": "0.3"})).status_code == 400
    assert (await http.post(SEND, json=message(), headers={"Origin": "https://other.test"})).status_code == 403
    assert (await http.post(SEND, json=message(""))).status_code == 422
    unsupported = message()
    unsupported["message"]["contextId"] = "arbitrary"
    assert (await http.post(SEND, json=unsupported)).status_code == 422
    login("bob")
    assert (await http.get(CARD)).status_code == 404
    login(role="member")
    assert (await http.get(CARD)).status_code == 403
    assert (await http.post(SEND, json=message())).status_code == 403


async def test_idempotent_cancel_and_isolation(client, ledger_db):
    http, login = client
    sent = await http.post(SEND, json=message(), headers={"Content-Type": "application/a2a+json"})
    task = sent.json()["task"]
    key = task["id"]
    assert sent.headers["content-type"] == "application/a2a+json"
    assert task["status"]["state"] == "TASK_STATE_SUBMITTED"
    assert (await http.post(SEND, json=message())).json()["task"] == task
    assert (await http.post(SEND, json=message("different"))).status_code == 409
    path = ROOT + "/tasks/" + key
    for name, tenant in [("bob", "acme"), ("alice", "other")]:
        login(name, tenant=tenant)
        assert (await http.get(path)).status_code == 404
        assert (await http.post(path + ":cancel")).status_code == 404
        assert (await http.get("/platform/v1/agents/example/runs/" + key)).status_code == 404
        assert (await http.get("/platform/v1/agents/example/runs/" + key + "/events")).status_code == 404
        assert (await http.get("/platform/v1/agents/example/runs")).json() == []
    login()
    for _ in range(2):
        assert (await http.post(path + ":cancel")).json()["status"]["state"] == "TASK_STATE_CANCELED"
    async with ledger_db() as db:
        assert (await db.scalars(select(BudgetReservation))).one().state == "released"
        assert (await db.scalars(select(PlatformRun))).one().status == runs.CANCELED
        tenant = await resolve_tenant_id(db, "acme")
        facts = await alerts.collect_facts(db, tenant)
        assert facts.finished == facts.failed == facts.interrupted == 0
        events = await runs.list_events(db, UUID(key))
        assert [e.kind for e in events] == ["run.queued", "run.canceled"]
        audit = (await db.scalars(select(AuditLog))).all()
        assert {a.action for a in audit} == {"a2a.submit", "a2a.deduplicated", "a2a.cancel"}
        assert "synthetic question" not in str([a.detail for a in audit])


async def test_claimed_cannot_be_canceled_and_result_is_readable(client, ledger_db):
    http, _ = client
    key = (await http.post(SEND, json=message())).json()["task"]["id"]
    path = ROOT + "/tasks/" + key
    async with ledger_db() as db:
        row = await db.get(PlatformRun, UUID(key))
        row.status = runs.RUNNING
        await db.commit()
        assert (await http.post(path + ":cancel")).status_code == 409
        gateway = AsyncMock()
        gateway.create_thread.return_value = {"thread_id": "a2a-thread"}
        gateway.create_run.return_value = {"run_id": "a2a-downstream"}
        gateway.get_run.return_value = {"run_id": "a2a-downstream", "status": "success"}
        gateway.get_thread.return_value = {
            "thread_id": "a2a-thread",
            "status": "idle",
            "interrupts": {},
            "values": {"messages": [{"type": "ai", "content": "测试回复"}]},
        }
        gateway.get_thread_token_usage.return_value = {"total_input_tokens": 10, "total_output_tokens": 5}
        await runner.execute_run(db, row, client_factory=lambda _: gateway, poll_interval=0.001)
        assert row.thread_id == "a2a-thread" and row.deerflow_run_id == "a2a-downstream"
        assert row.status == runs.SUCCEEDED
        assert (await db.scalars(select(BudgetReservation))).one().charged_tokens == 15
        gateway.create_run.assert_awaited_once()
    result = (await http.get(path)).json()
    assert result["artifacts"][0]["parts"] == [{"text": "测试回复"}]
    payload = message()
    del payload["configuration"]
    assert (await http.post(SEND, json=payload)).json()["task"] == result
