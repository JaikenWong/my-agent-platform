"""The budget ledger under real concurrency (needs Postgres).

SQLite serialises writers, so it cannot show whether two replicas reading
"100 tokens left" at the same time both get them. The tenant advisory lock is
what prevents that, and only Postgres has it. Set ``PLATFORM_TEST_DATABASE_URL``
to run these (the CI of this repository has no database service, so they are
skipped by default)::

    PLATFORM_TEST_DATABASE_URL=postgresql+asyncpg://platform@localhost:5432/platform_test \\
        ./.venv/bin/python -m pytest tests/test_budget_postgres.py
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.models import SCHEMA, Base, BudgetReservation, Tenant
from app.services import budget

URL = os.environ.get("PLATFORM_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="PLATFORM_TEST_DATABASE_URL is not set")

LIMIT = 1_000
RESERVE = 100


@pytest.fixture
async def pg():
    engine = create_async_engine(URL, pool_size=20)
    async with engine.begin() as conn:
        await conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}"))
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.fixture(autouse=True)
def _budget_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "daily_token_quota", LIMIT)
    monkeypatch.setattr(settings, "run_token_reserve", RESERVE)


async def _tenant(factory) -> uuid.UUID:
    async with factory() as session:
        tenant = Tenant(slug=f"t-{uuid.uuid4().hex[:8]}", name="t")
        session.add(tenant)
        await session.commit()
        return tenant.id


async def _try_reserve(factory, tenant_id, key: str) -> str:
    async with factory() as session:
        try:
            await budget.reserve(session, tenant_id=tenant_id, key=key)
            await session.commit()
            return "reserved"
        except budget.BudgetExceeded:
            return "refused"


async def test_concurrent_reserves_never_hand_out_more_than_the_limit(pg) -> None:
    tenant = await _tenant(pg)

    results = await asyncio.gather(*[_try_reserve(pg, tenant, f"run:{index}") for index in range(40)])

    # 1000 / 100 = exactly ten caps exist, however the forty races interleave.
    assert results.count("reserved") == LIMIT // RESERVE
    assert results.count("refused") == 40 - LIMIT // RESERVE
    async with pg() as session:
        snap = await budget.snapshot(session, tenant)
    assert (snap.reserved, snap.available) == (LIMIT, 0)


async def test_concurrent_reserves_of_one_key_take_a_single_cap(pg) -> None:
    tenant = await _tenant(pg)

    await asyncio.gather(*[_try_reserve(pg, tenant, "run:same") for _ in range(20)])

    async with pg() as session:
        rows = list(
            await session.scalars(
                BudgetReservation.__table__.select().where(BudgetReservation.tenant_id == tenant)
            )
        )
        snap = await budget.snapshot(session, tenant)
    assert len(rows) == 1
    assert snap.reserved == RESERVE


async def test_concurrent_settlements_of_one_reservation_charge_once(pg) -> None:
    tenant = await _tenant(pg)
    await _try_reserve(pg, tenant, "run:1")

    async def _settle(kind: str) -> None:
        async with pg() as session:
            if kind == "forfeit":
                await budget.forfeit(session, tenant_id=tenant, key="run:1", outcome="expired")
            elif kind == "release":
                await budget.release(session, tenant_id=tenant, key="run:1")
            else:
                await budget.settle_actual(session, tenant_id=tenant, key="run:1", actual_tokens=7)
            await session.commit()

    await asyncio.gather(*[_settle(kind) for kind in ("forfeit", "release", "actual") * 6])

    async with pg() as session:
        row = await budget._by_key(session, tenant, "run:1")
        snap = await budget.snapshot(session, tenant)
    assert row.state in (budget.FORFEITED, budget.RELEASED, budget.SETTLED)
    assert snap.reserved == 0
    # Whichever settlement won, the others changed nothing.
    assert row.charged_tokens in (0, 7, RESERVE)
    assert snap.charged == (RESERVE if row.state == budget.FORFEITED else 0)


async def test_two_tenants_do_not_wait_for_each_other(pg) -> None:
    first, second = await _tenant(pg), await _tenant(pg)

    results = await asyncio.gather(
        *[_try_reserve(pg, first, f"a:{index}") for index in range(12)],
        *[_try_reserve(pg, second, f"b:{index}") for index in range(12)],
    )

    assert results[:12].count("reserved") == 10
    assert results[12:].count("reserved") == 10


async def test_usage_report_shared_between_replicas(pg):
    from app.models import Agent, PlatformRun, UsageRecord
    from app.services.usage_report import breakdown

    tenant = await _tenant(pg)
    async with pg() as session:
        agent = Agent(tenant_id=tenant, name="demo", definition={"display_name": "演示"}, deerflow_owner_user_id="me")
        session.add(agent)
        await session.flush()
        run = PlatformRun(
            tenant_id=tenant, agent_id=agent.id, agent_name="demo", message="hello",
            deerflow_user_id="me", native_target={"harness": "dsh", "billing": "local"},
        )
        session.add(run)
        await session.flush()
        session.add(UsageRecord(tenant_id=tenant, agent_id=agent.id, run_id=str(run.id), input_tokens=100))
        await session.commit()

    async def read():
        async with pg() as session:
            return await breakdown(session, tenant, "me")

    first, second = await asyncio.gather(read(), read())
    assert first == second
    assert first["groups"]["agent"][0]["label"] == "演示"
    assert first["groups"]["harness"][0]["key"] == "dsh"
    assert first["total"]["known_cost"] == 0
    assert first["total"]["tokens"] == 100


async def test_replay_rechecks_access_after_concurrent_revoke(pg):
    from fastapi import HTTPException

    from app.models import KnowledgeReview
    from app.routers.knowledge_reviews import replay_review
    from app.security import PlatformPrincipal

    tenant = await _tenant(pg)
    async with pg() as db:
        owner = await db.get(Tenant, tenant)
        viewer = PlatformPrincipal(owner.slug, "viewer", "member", "bob")
        row = KnowledgeReview(tenant_id=tenant, owner="alice", access="replay", sample={}, result={})
        db.add(row)
        await db.commit()
        async with pg() as other:
            cached = await other.get(KnowledgeReview, row.id)
            assert cached.access == "replay"
            row.access = "private"
            await db.flush()
            request = asyncio.create_task(replay_review(row.id, viewer, other))
            await asyncio.sleep(0.05)
            await db.commit()
            with pytest.raises(HTTPException) as error:
                await request
            assert error.value.status_code == 404


async def test_a2a_duplicate_delivery_reserves_once(pg):
    from types import SimpleNamespace

    from app.models import Agent, PlatformRun
    from app.routers.a2a import Send, send
    from app.security import PlatformPrincipal

    tenant = await _tenant(pg)
    async with pg() as db:
        principal = PlatformPrincipal((await db.get(Tenant, tenant)).slug,"alice","owner","alice")
        db.add(Agent(tenant_id=tenant, name="demo", status="published", deerflow_agent_name="demo",
                     deerflow_owner_user_id="alice", definition={}))
        await db.commit()

    async def deliver():
        async with pg() as db:
            body = Send.model_validate({"message":{"messageId":"one", "role":"ROLE_USER","parts":[{"text":"hi"}]},
                                        "configuration":{"returnImmediately":True}})
            return (await send("demo", body, SimpleNamespace(state=SimpleNamespace()), principal, db)).body

    responses = await asyncio.gather(*(deliver() for _ in range(5)))
    assert len(set(responses)) == 1
    async with pg() as db:
        from sqlalchemy import select
        assert (await db.scalars(select(PlatformRun).where(PlatformRun.tenant_id == tenant))).one().message == "hi"
        assert (await budget.snapshot(db, tenant)).reserved == RESERVE
