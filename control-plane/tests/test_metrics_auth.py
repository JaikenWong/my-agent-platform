"""Machine scrape of /platform/v1/metrics: Bearer service token + tenant header."""

from __future__ import annotations

import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from starlette.requests import Request

from app.auth.roles import ROLE_METRICS_SCRAPER, can
from app.config import Settings, settings
from app.db import get_session
from app.security import get_metrics_principal


ROOT = Path(__file__).resolve().parents[2]


def _request(*, authorization: str | None = None, tenant: str | None = None) -> Request:
    headers: list[tuple[bytes, bytes]] = []
    if authorization is not None:
        headers.append((b"authorization", authorization.encode()))
    if tenant is not None:
        headers.append((b"x-platform-tenant", tenant.encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/platform/v1/metrics",
        "raw_path": b"/platform/v1/metrics",
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 123),
        "server": ("test", 80),
    }
    return Request(scope)


def test_platform_confirmation_default_mode_is_refuse() -> None:
    field = Settings.model_fields["confirmation_default_mode"]
    assert field.default == "refuse"


def test_metrics_scraper_role_can_only_read_observability() -> None:
    assert can(ROLE_METRICS_SCRAPER, "traces:read")
    assert can(ROLE_METRICS_SCRAPER, "alerts:read")
    assert not can(ROLE_METRICS_SCRAPER, "agents:write")
    assert not can(ROLE_METRICS_SCRAPER, "confirmations:write")


@pytest.mark.asyncio
async def test_metrics_bearer_token_resolves_a_scraper_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "metrics_token", "scraping-secret")
    monkeypatch.setattr(settings, "identity_provider", "feishu")

    principal = await get_metrics_principal(
        _request(authorization="Bearer scraping-secret", tenant="acme"),
        x_platform_tenant="acme",
        x_platform_user=None,
        x_platform_role=None,
        session=AsyncMock(),
    )
    assert principal.tenant_slug == "acme"
    assert principal.role == ROLE_METRICS_SCRAPER
    assert principal.user_id == "metrics-scraper"


@pytest.mark.asyncio
async def test_metrics_bearer_without_tenant_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "metrics_token", "scraping-secret")
    monkeypatch.setattr(settings, "identity_provider", "feishu")

    with pytest.raises(HTTPException) as raised:
        await get_metrics_principal(
            _request(authorization="Bearer scraping-secret"),
            x_platform_tenant=None,
            x_platform_user=None,
            x_platform_role=None,
            session=AsyncMock(),
        )
    assert raised.value.status_code == 401
    assert "X-Platform-Tenant" in raised.value.detail


@pytest.mark.asyncio
async def test_wrong_metrics_token_falls_through_to_session_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "metrics_token", "scraping-secret")
    monkeypatch.setattr(settings, "identity_provider", "feishu")

    async def _no_session(*_args, **_kwargs):
        raise HTTPException(status_code=401, detail="not signed in")

    monkeypatch.setattr("app.security.get_principal", _no_session)

    with pytest.raises(HTTPException) as raised:
        await get_metrics_principal(
            _request(authorization="Bearer wrong", tenant="acme"),
            x_platform_tenant="acme",
            x_platform_user=None,
            x_platform_role=None,
            session=AsyncMock(),
        )
    assert raised.value.status_code == 401
    assert raised.value.detail == "not signed in"


@pytest.mark.asyncio
async def test_metrics_endpoint_accepts_the_service_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """End-to-end on the metrics router: Bearer + tenant, no session cookie."""
    from app.routers import metrics as metrics_router

    monkeypatch.setattr(settings, "metrics_token", "scraping-secret")
    monkeypatch.setattr(settings, "identity_provider", "feishu")

    tenant_id = uuid.uuid4()

    async def _resolve_tenant(_session, _slug):
        return tenant_id

    async def _empty_spans(*_args, **_kwargs):
        return []

    async def _empty_usage(*_args, **_kwargs):
        return {}

    async def _empty_alerts(*_args, **_kwargs):
        return None, None, []

    monkeypatch.setattr(metrics_router, "resolve_tenant_id", _resolve_tenant)
    monkeypatch.setattr(metrics_router, "load_spans", _empty_spans)
    monkeypatch.setattr(metrics_router, "summarise_traces", lambda *_a, **_k: [])
    monkeypatch.setattr(metrics_router, "overview", lambda *_a, **_k: {"trace_count": 0})
    monkeypatch.setattr(metrics_router, "usage_totals", _empty_usage)
    monkeypatch.setattr(metrics_router.alert_service, "evaluate_tenant", _empty_alerts)
    monkeypatch.setattr(metrics_router, "render_metrics", lambda *_a, **_k: "# HELP ok\n")
    monkeypatch.setattr(metrics_router.budget, "enabled", lambda: False)

    app = FastAPI()
    app.include_router(metrics_router.router)
    app.dependency_overrides[get_session] = lambda: object()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        ok = await client.get(
            "/platform/v1/metrics",
            headers={"Authorization": "Bearer scraping-secret", "X-Platform-Tenant": "acme"},
        )

    assert ok.status_code == 200, ok.text
    assert "# HELP ok" in ok.text


def test_deploy_confirm_and_quota_are_fail_closed() -> None:
    text = (ROOT / "deploy/k8s/10-config.yaml").read_text()
    confirm_block = text.split("platform_middlewares.confirm:PlatformConfirmMiddleware")[1].split(
        "platform_middlewares.quota:PlatformQuotaMiddleware"
    )[0]
    quota_block = text.split("platform_middlewares.quota:PlatformQuotaMiddleware")[1].split(
        "platform_middlewares.audit:PlatformAuditMiddleware"
    )[0]
    assert "fail_open: false" in confirm_block
    assert "fail_open: false" in quota_block
    assert "fail_open: true" not in confirm_block
    assert "fail_open: true" not in quota_block


def test_metrics_scraper_may_call_metrics_through_the_mesh() -> None:
    text = (ROOT / "deploy/istio/20-authorization-policy.yaml").read_text()
    assert "sa/platform-metrics-scraper" in text
    scraper_rule = text.split("sa/platform-metrics-scraper")[1].split("---")[0]
    assert '"/platform/v1/metrics"' in scraper_rule


def test_metrics_token_is_only_a_secret_ref_in_deploy() -> None:
    secrets = (ROOT / "deploy/k8s/05-secrets.example.yaml").read_text()
    control = (ROOT / "deploy/k8s/20-control-plane.yaml").read_text()
    assert "metrics-token:" in secrets
    assert "PLATFORM_METRICS_TOKEN" in control
    assert "key: metrics-token" in control
    assert 'metrics-token: ""' in secrets
    assert "PLATFORM_CONFIRMATION_DEFAULT_MODE" in control
    assert 'value: "refuse"' in control or "value: refuse" in control
