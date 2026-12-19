"""No real models, runtime credentials, shell commands or gateway required."""

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.db import get_session
from app.models import LabJob, LabRunner, Tenant
from app.routers import lab as routes
from app.security import PlatformPrincipal, get_principal
from app.services import lab

PATH = "/platform/v1/lab/jobs"
TARGETS = {"harnesses": ["pi", "dsh"], "sandboxes": ["local"]}
PLAN = {**TARGETS, "case": "lookup", "repeat": 2}
RESULT = {"harness": "pi", "sandbox": "local", "case": "lookup", "passed": True}


@pytest.fixture
async def api(ledger_db):
    factory = ledger_db
    app = FastAPI()
    app.include_router(routes.router)

    async def session():
        async with factory() as s:
            yield s

    def as_user(tenant="lab-a", role="owner"):
        app.dependency_overrides[get_principal] = lambda: PlatformPrincipal(tenant, "alex", role, "bucket")

    as_user()
    app.dependency_overrides[get_session] = session
    token = uuid.uuid4()
    async with factory.begin() as s:
        tenant = Tenant(slug="lab-a", name="A")
        s.add_all([tenant, Tenant(slug="lab-b", name="B")])
        await s.flush()
        assert await lab.register(s, tenant.id, token, TARGETS)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client, as_user, factory, tenant.id, token


async def test_tenant_isolation_and_roles(api):
    client, as_user, _, _, _ = api
    as_user(role="admin")
    response = await client.post(PATH, json=PLAN)
    assert response.status_code == 202
    handle = PATH + "/" + response.json()["id"]
    assert (await client.post(PATH, json=PLAN)).status_code == 409
    as_user(role="member")
    assert (await client.post(PATH, json=PLAN)).status_code == 403
    assert (await client.post(handle + "/cancel")).status_code == 403
    assert (await client.get(handle)).json()["actor"] == "alex"
    assert not (await client.get(PATH)).json()["can_write"]
    as_user(role="metrics_scraper")
    assert (await client.get(PATH)).status_code == 403
    as_user("lab-b")
    assert (await client.get(handle)).status_code == 404
    assert (await client.post(handle + "/cancel")).status_code == 404
    assert (await client.get(PATH)).json()["jobs"] == []
    assert (await client.post(PATH, json=PLAN)).status_code == 503


@pytest.mark.parametrize(
    "change",
    [
        {"live": True},
        {"command": "other"},
        {"case": "custom"},
        {"tenant": "someone"},
        {"repeat": True},
        {"repeat": 4},
        {"sandboxes": []},
        {"harnesses": ["pi", "pi"]},
        {"harnesses": ["custom"]},
        {"sandboxes": ["unknown"]},
    ],
)
async def test_plan_allows_only_fixed_tasks(api, change):
    client = api[0]
    assert (await client.post(PATH, json={**PLAN, **change})).status_code == 422


async def test_incompatible_target_and_queued_cancel(api):
    client = api[0]
    assert (await client.post(PATH, json={**PLAN, "sandboxes": ["docker"]})).status_code == 409
    handle = PATH + "/" + (await client.post(PATH, json=PLAN)).json()["id"]
    assert (await client.post(handle + "/cancel")).json()["status"] == "cancelled"
    assert (await client.post(handle + "/cancel")).status_code == 409
    assert (await client.post(PATH, json=PLAN)).status_code == 202


async def test_incremental_results_and_terminal_failure(api):
    client, _, factory, tenant, token = api
    handle = PATH + "/" + (await client.post(PATH, json=PLAN)).json()["id"]
    async with factory.begin() as s:
        job = await lab.tick(s, tenant, token)
        assert job.status == "running"
    for i, harness in enumerate(["pi", "dsh", "dsh", "pi"]):
        async with factory.begin() as s:
            await lab.tick(s, tenant, token, job_id=job.id, result={**RESULT, "harness": harness, "passed": i != 1})
        data = (await client.get(handle)).json()
        assert data["completed"] == i + 1 == len(data["report"]["trials"])
        assert data["total"] == 4
    assert data["status"] == "failed" and data["passed"] == 3
    assert (await client.post(handle + "/cancel")).status_code == 409


async def test_cancel_fences_late_write(api):
    client, _, factory, tenant, token = api
    handle = PATH + "/" + (await client.post(PATH, json=PLAN)).json()["id"]
    async with factory.begin() as s:
        job = await lab.tick(s, tenant, token)
    assert (await client.post(handle + "/cancel")).status_code == 200
    async with factory.begin() as s:
        assert await lab.tick(s, tenant, token, job_id=job.id, result=RESULT) is None
    assert (await client.get(handle)).json()["completed"] == 0


async def test_expiry_prevents_replay_and_old_worker_writes(api):
    client, _, factory, tenant, token = api
    handle = PATH + "/" + (await client.post(PATH, json=PLAN)).json()["id"]
    new_token = uuid.uuid4()
    async with factory.begin() as s:
        assert not await lab.register(s, tenant, new_token, TARGETS)
        job = await lab.tick(s, tenant, token)
        await lab.tick(s, tenant, token, job_id=job.id, result=RESULT)
        slot = await s.get(LabRunner, tenant)
        slot.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    assert (await client.get(handle)).json()["status"] == "interrupted"
    async with factory.begin() as s:
        assert await lab.register(s, tenant, new_token, TARGETS)
    async with factory.begin() as s:
        with pytest.raises(lab.LeaseLost):
            await lab.tick(s, tenant, token, job_id=job.id, result=RESULT)
        assert await lab.tick(s, tenant, new_token) is None
        assert (await s.scalar(select(LabJob))).status == "interrupted"
    assert (await client.get(handle)).json()["completed"] == 1


def test_mesh_allows_lab_for_console():
    policy = (Path(__file__).parents[2] / "deploy/istio/20-authorization-policy.yaml").read_text()
    console = policy.split("/sa/platform-console", 1)[1].split("- from:", 1)[0]
    assert f'"{PATH}"' in console and f'"{PATH}/*"' in console


async def test_local_model_opt_in_and_loss_never_downgrades_to_replay(api):
    client, _, factory, tenant, token = api
    plan = {**PLAN, "model": "gpt-oss-20b"}
    assert (await client.post(PATH, json={**PLAN, "model": "deepseek-flash"})).status_code == 422
    assert (await client.post(PATH, json=plan)).status_code == 409
    local = {**TARGETS, "local_model": plan["model"]}
    async with factory.begin() as session:
        await lab.tick(session, tenant, token, targets=local)
    response = await client.post(PATH, json=plan)
    assert response.status_code == 202
    async with factory.begin() as session:
        assert await lab.tick(session, tenant, token, targets=TARGETS) is None
    handle = PATH + "/" + response.json()["id"]
    record = (await client.get(handle)).json()
    assert record["status"] == "interrupted"
    assert record["report"]["model"] == "gpt-oss-20b"
    assert record["completed"] == 0
