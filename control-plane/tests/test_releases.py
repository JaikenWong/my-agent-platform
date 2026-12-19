"""Release snapshots must survive rollback, conflicts and Gateway refusals."""

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.db import get_session
from app.deerflow.client import DeerFlowError
from app.models import Agent, AgentVersion, AuditLog, Tenant
from app.routers import agents
from app.schemas import AgentDefinition
from app.security import PlatformPrincipal, get_principal

PATH = "/platform/v1/agents/release"
FIRST = {"name": "release", "display_name": "初版", "system_prompt": "one", "mcp": {"installations": []}}
SECOND = {**FIRST, "display_name": "第二版", "system_prompt": "two"}


class Gateway:
    owner_user_id = "original"
    reject = False

    def __init__(self):
        self.applied = []

    async def update_agent(self, name, payload):
        if self.reject:
            raise DeerFlowError("refused")
        self.applied.append((name, payload))

    async def aclose(self):
        pass


@pytest.fixture
async def release(ledger_db, monkeypatch):
    async with ledger_db.begin() as db:
        tenant = Tenant(slug="acme", name="A")
        db.add_all([tenant, Tenant(slug="other", name="B")])
        await db.flush()
        payload = AgentDefinition.model_validate(FIRST).model_dump(mode="json")
        agent = Agent(
            tenant_id=tenant.id,
            name="release",
            definition=payload,
            version=1,
            status="published",
            deerflow_agent_name="release",
            deerflow_owner_user_id="original",
        )
        db.add(agent)
        await db.flush()
        db.add(AgentVersion(agent_id=agent.id, version=1, definition=payload))

    app = FastAPI()
    app.include_router(agents.router)
    gateway = Gateway()

    def client(principal, owner):
        assert owner == "original"
        return gateway

    monkeypatch.setattr(agents, "_client", client)

    def identify(tenant="acme", role="owner"):
        app.dependency_overrides[get_principal] = lambda: PlatformPrincipal(tenant, "actor", role, "actor")

    async def connection():
        async with ledger_db() as db:
            yield db

    identify()
    app.dependency_overrides[get_session] = connection
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as browser:
        yield browser, gateway, identify


async def test_publish_restore_version_and_fence(release, ledger_db):
    browser, gateway, identify = release
    result = await browser.put(PATH + "?expected_version=1", json=SECOND)
    assert result.status_code == 200, result.text
    assert result.json()["version"] == 2
    assert (await browser.put(PATH + "?expected_version=1", json=FIRST)).status_code == 409
    restore = PATH + "/versions/1/restore?expected_version=2"
    identify(role="member")
    assert (await browser.get(PATH + "/versions/1")).status_code == 403
    assert (await browser.post(restore)).status_code == 403
    identify(tenant="other")
    assert (await browser.get(PATH + "/versions/1")).status_code == 404
    assert (await browser.post(restore)).status_code == 404
    identify(role="admin")
    restored = await browser.post(restore)
    assert restored.status_code == 200, restored.text
    assert restored.json()["version"] == 3
    assert restored.json()["definition"]["system_prompt"] == "one"
    assert (await browser.post(restore)).status_code == 409
    assert (await browser.get(PATH + "/versions")).json()["versions"] == [3, 2, 1]
    assert (await browser.get(PATH + "/versions/2")).json()["definition"]["system_prompt"] == "two"
    assert [value["soul"] for _, value in gateway.applied] == ["two", "one"]
    assert gateway.applied[-1][1]["mcp_plugins"] == []
    async with ledger_db() as db:
        event = await db.scalar(select(AuditLog).where(AuditLog.action == "agent.restore"))
        assert event.detail == {"actor": "actor", "version": 3, "restored_from": 1}


async def test_gateway_refusal_rolls_back_snapshot(release):
    browser, gateway, _ = release
    assert (await browser.put(PATH + "?expected_version=1", json=SECOND)).status_code == 200
    gateway.reject = True
    refused = await browser.post(PATH + "/versions/1/restore?expected_version=2")
    assert refused.status_code == 409
    assert (await browser.get(PATH + "/versions")).json()["versions"] == [2, 1]
    current = (await browser.get(PATH)).json()
    assert current["status"] == "published"
    assert current["definition"]["system_prompt"] == "two"


@pytest.mark.parametrize("route", ["authz", "confirmation"])
async def test_stale_policy_cannot_overwrite_release(release, route):
    browser, _, _ = release
    result = await browser.put(PATH + "/" + route + "?expected_version=2", json={route: None})
    assert result.status_code == 409
    assert "版本已改变" in result.json()["detail"]


async def test_concurrent_release_has_one_winner(monkeypatch):
    import asyncio
    import os
    import uuid

    from sqlalchemy import delete, text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.models import SCHEMA, Base
    from app.services.agents import create_draft

    url = os.getenv("PLATFORM_TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires dedicated PostgreSQL test database")
    engine = create_async_engine(url)
    db = async_sessionmaker(engine, expire_on_commit=False)
    tenant = Tenant(slug="releases-" + uuid.uuid4().hex, name="lab")
    identity = PlatformPrincipal(tenant.slug, "test", "owner", "original")
    gateway = Gateway()
    monkeypatch.setattr(agents, "_client", lambda *_: gateway)
    async with engine.begin() as conn:
        await conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}"))
        await conn.run_sync(Base.metadata.create_all)
    async with db.begin() as session:
        session.add(tenant)
    async with db() as session:
        agent = await create_draft(
            session, tenant_id=tenant.id, actor_id=None, definition=AgentDefinition.model_validate(FIRST)
        )
        agent.deerflow_agent_name = agent.name
        agent.status = "published"
        await session.commit()

    async def attempt():
        from fastapi import HTTPException

        async with db() as session:
            try:
                await agents.update_agent("release", AgentDefinition.model_validate(SECOND), identity, session, 1)
            except HTTPException as exc:
                return exc.status_code
            return 200

    try:
        assert sorted(await asyncio.gather(attempt(), attempt())) == [200, 409]
        assert len(gateway.applied) == 1
    finally:
        async with db.begin() as session:
            await session.execute(delete(AgentVersion).where(AgentVersion.agent_id == agent.id))
            await session.execute(delete(AuditLog).where(AuditLog.tenant_id == tenant.id))
            await session.execute(delete(Agent).where(Agent.id == agent.id))
            await session.execute(delete(Tenant).where(Tenant.id == tenant.id))
        await engine.dispose()
