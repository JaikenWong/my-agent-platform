"""Boundary of the embedded, tenant-specific Langfuse view."""

from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.db import get_session
from app.models import Agent, TraceRecord
from app.routers import catalog as catalog_api
from app.routers.langfuse import router
from app.schemas import McpCatalogRequest, ModelCatalogRequest
from app.security import PlatformPrincipal, get_principal
from app.services import catalog, langfuse
from app.services.tenants import resolve_tenant_id

PATH = "/platform/v1/langfuse"


@pytest.fixture
async def view(ledger_db, monkeypatch):
    api = FastAPI()
    api.include_router(router)
    identity = ["acme", "admin"]
    api.dependency_overrides[get_principal] = lambda: PlatformPrincipal(identity[0], "reader", identity[1], "reader")

    async def session():
        async with ledger_db() as db:
            yield db

    api.dependency_overrides[get_session] = session
    async with ledger_db.begin() as db:
        tenant = await resolve_tenant_id(db, "acme")
        await resolve_tenant_id(db, "other")
        agent = Agent(name="demo", tenant_id=tenant, definition={}, deerflow_owner_user_id="publisher")
        db.add(agent)
        await db.flush()
        row = TraceRecord(tenant_id=tenant, agent_id=agent.id, kind="run", thread_id="session", trace_id="platform")
        db.add(row)
    for name in ("BASE_URL", "PUBLIC_KEY", "SECRET_KEY"):
        monkeypatch.setenv(
            "PLATFORM_LANGFUSE_" + name, "http://langfuse.invalid" if name == "BASE_URL" else uuid4().hex
        )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client:
        yield client, identity, str(row.id)


async def test_ownership_and_tree(view, monkeypatch):
    client, identity, key = view
    base = dict(
        type="AGENT",
        traceId="lf",
        metadata={"deerflow_trace_id": "platform", "secret": "DO_NOT_SHOW"},
        startTime="2026-01-01T00:00:00Z",
        endTime="2026-01-01T00:00:01Z",
        input="DO_NOT_SHOW",
    )
    root = dict(base, id="r", isRootObservation=True, sessionId="session", userId="publisher")
    child = dict(
        base,
        id="gen",
        parentObservationId="r",
        type="GENERATION",
        model="demo",
        usageDetails={"total": 7},
        inputUsage=5,
        outputUsage=2,
    )
    calls = []

    async def fake(http, **params):
        calls.append(params)
        if "sessionId" in params:
            return [root, dict(root, userId="foreign"), dict(root, sessionId="another"), dict(root, metadata={})]
        return [
            root,
            child,
            dict(base, id="tool", type="TOOL", parentObservationId="gen"),
            dict(child, id="x", userId="other"),
            dict(child, id="y", traceId="other"),
            dict(child, id="z", metadata={}),
            dict(child, id="o", parentObservationId="missing"),
        ]

    monkeypatch.setattr(langfuse, "observations", fake)
    assert (await client.get(PATH + "?trace_id=other")).json()["runs"] == []
    response = await client.get(PATH + "?trace_id=platform")
    assert [(r["id"], r["roots"]) for r in response.json()["runs"]] == [(key, 1)]
    detail = await client.get(PATH + "/" + key)
    assert "DO_NOT_SHOW" not in response.text + detail.text
    assert "publisher" not in detail.text
    assert calls == [{"sessionId": "session"}] * 2 + [{"traceId": "lf"}]
    spans = detail.json()["trees"][0]["spans"]
    assert [(r["kind"], r["depth"], r["tokens"], r["duration_ms"]) for r in spans] == [
        ("AGENT", 0, 0, 1000),
        ("GENERATION", 1, 7, 1000),
        ("TOOL", 2, 0, 1000),
    ]
    assert detail.json()["partial"]
    identity[0] = "other"
    assert (await client.get(PATH)).json()["runs"] == []
    assert (await client.get(PATH + "/" + key)).status_code == 404
    assert len(calls) == 3


@pytest.mark.parametrize("role", ["member", "metrics_scraper"])
async def test_denied(view, role):
    client, identity, key = view
    identity[1] = role
    for path in [PATH, PATH + "/" + key]:
        assert (await client.get(path)).status_code == 403


async def test_missing_config_and_bad_credentials(view, monkeypatch):
    client, _, _ = view

    async def denied(http, **params):
        response = httpx.Response(401, text="DO_NOT_SHOW", request=httpx.Request("GET", "http://invalid"))
        response.raise_for_status()

    monkeypatch.setattr(langfuse, "observations", denied)
    response = await client.get(PATH)
    assert response.status_code == 502 and "DO_NOT_SHOW" not in response.text
    monkeypatch.delenv("PLATFORM_LANGFUSE_SECRET_KEY")
    assert (await client.get(PATH)).status_code == 503


async def test_catalog_cannot_borrow_shared_credentials():
    # Validation must precede even the first write to the catalog.
    ref = "PLATFORM_LANGFUSE_SECRET_KEY"
    with pytest.raises(catalog.CatalogSyncError):
        await catalog_api.upsert_model(ModelCatalogRequest(name="demo", model="demo", secret_ref=ref))
    for field in ("header_secret_refs", "env_secret_refs"):
        with pytest.raises(catalog.CatalogSyncError):
            await catalog_api.upsert_mcp(McpCatalogRequest(installation_id="demo", **{field: {"test": ref}}))
    with pytest.raises(catalog.CatalogSyncError):
        catalog._catalog_secret("PLATFORM_LANGFUSE_SECRET_KEY")
