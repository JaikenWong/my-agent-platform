from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

from app.models import Agent, PlatformRun, UsageRecord
from app.routers.usage import get_breakdown
from app.security import PlatformPrincipal
from app.services import budget, usage
from app.services.tenants import resolve_tenant_id


async def test_ledger_visibility_and_costs(ledger_db):
    alice = PlatformPrincipal("acme", "a", "owner", "user-a")
    bob = PlatformPrincipal("acme", "b", "admin", "user-b")
    async with ledger_db() as db:
        tenant = await resolve_tenant_id(db, "acme")
        agent = Agent(
            tenant_id=tenant, name="my-secret", deerflow_owner_user_id="user-a", definition={"display_name": "订单助手"}
        )
        db.add(agent)
        await db.flush()
        run = PlatformRun(
            tenant_id=tenant,
            agent_id=agent.id,
            agent_name=agent.name,
            deerflow_user_id="user-a",
            message="hi",
            native_target={"harness": "pi", "billing": "local"},
        )
        db.add(run)
        await db.flush()
        # Old local records have no cost. A proven local target still has zero API charges.
        db.add_all(
            [
                UsageRecord(tenant_id=tenant, agent_id=agent.id, run_id=str(run.id), model="local", input_tokens=10),
                UsageRecord(tenant_id=tenant, run_id="missing", model="external", output_tokens=3),
                UsageRecord(tenant_id=tenant, run_id="known", model="external", cost=0.32, output_tokens=5),
                UsageRecord(
                    tenant_id=tenant,
                    model="stale",
                    input_tokens=11,
                    occurred_at=datetime.now(UTC) - timedelta(hours=25),
                ),
                UsageRecord(tenant_id=uuid4(), model="another", input_tokens=99, cost=8),
            ]
        )
        await db.commit()
        report = await get_breakdown(alice, db)
        assert report["total"]["tokens"] == (await budget.snapshot(db, tenant)).charged == 18
        assert report["total"]["known_cost"] == 0.32
        assert report["total"]["unknown_costs"] == 1
        assert report["groups"]["agent"][0]["label"] == "订单助手"
        assert report["groups"]["harness"][0]["key"] == "pi"
        assert report["groups"]["model"][0]["known_cost"] == 0
        for group in report["groups"].values():
            assert sum(item["tokens"] for item in group) == 18
        other = await get_breakdown(bob, db)
        assert other["total"] == report["total"]
        assert "my-secret" not in str(other) and "订单助手" not in str(other)
        assert other["groups"]["agent"][0]["key"] is None


async def test_snapshot_updates_and_unallocated_models(ledger_db):
    principal = PlatformPrincipal("acme", "a", "owner", "user-a")
    async with ledger_db() as db:
        tenant = await resolve_tenant_id(db, "acme")
        assert (await get_breakdown(principal, db))["total"]["records"] == 0
        for count in (8, 11):
            client = AsyncMock()
            client.get_thread_token_usage.return_value = {
                "total_input_tokens": count,
                "total_output_tokens": 1,
                "by_model": {"a": {}, "b": {}},
            }
            await usage.record_run_usage(db, client=client, tenant_id=tenant, agent_id=None, thread_id="same")
        report = await get_breakdown(principal, db)
        assert report["total"]["records"] == 1
        assert report["total"]["tokens"] == 12
        assert report["total"]["known_cost"] is None
        assert report["groups"]["model"][0]["key"] is None
