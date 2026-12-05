"""Control plane application entrypoint."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.config import settings
from app.middleware import TraceMiddleware
from app.routers import agents as agents_router
from app.routers import audit as audit_router
from app.routers import catalog as catalog_router
from app.routers import quota as quota_router
from app.routers import traces as traces_router
from app.routers import usage as usage_router

logger = logging.getLogger(__name__)


def _console_dir() -> Path | None:
    """Locate the console assets.

    The console is a no-build single page app. It lives next to the control
    plane in the repository and next to the package inside the image.
    """
    override = os.environ.get("PLATFORM_CONSOLE_DIR")
    if override:
        candidate = Path(override)
        return candidate if candidate.is_dir() else None

    here = Path(__file__).resolve()
    for candidate in (here.parent.parent / "console", here.parents[2] / "console"):
        if candidate.is_dir():
            return candidate
    return None


@asynccontextmanager
async def lifespan(_: FastAPI):
    """Create the platform schema on boot.

    Local development convenience; a production deployment should run
    migrations instead.
    """
    from app.db import init_schema

    await init_schema()
    yield


app = FastAPI(
    title="my-agent-platform control plane",
    version="0.1.0",
    description="Multi-tenant control plane for the DeerFlow-based agent platform.",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(agents_router.router)
app.include_router(audit_router.router)
app.include_router(catalog_router.router)
app.include_router(quota_router.router)
app.include_router(traces_router.router)

# Trace propagation wraps every request and records it as a span.
app.add_middleware(TraceMiddleware)
app.include_router(usage_router.router)


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz")
async def readyz() -> dict[str, object]:
    """Report whether the platform can actually reach DeerFlow.

    DeerFlow's agent management API is gated by agents_api.enabled; without it
    the platform cannot publish agents, so readiness must fail loudly.
    """
    from app.deerflow.client import DeerFlowClient

    token = os.environ.get("DEER_FLOW_INTERNAL_AUTH_TOKEN", "")
    checks: dict[str, object] = {
        "deerflow_base_url": settings.deerflow_base_url,
        "internal_auth_configured": bool(token),
    }

    if token:
        client = DeerFlowClient.for_owner(
            settings.deerflow_base_url,
            internal_token=token,
            owner_user_id="readiness-probe",
            timeout=5.0,
            service_email=settings.deerflow_service_email,
            service_password=settings.deerflow_service_password,
        )
        try:
            await client.list_agents()
            checks["deerflow_agents_api"] = "ok"
        except Exception as exc:  # noqa: BLE001 - readiness must never raise
            checks["deerflow_agents_api"] = f"unavailable: {exc}"
        finally:
            await client.aclose()
    else:
        checks["deerflow_agents_api"] = "not probed: internal token missing"

    checks["ready"] = checks.get("deerflow_agents_api") == "ok"
    return checks


# The console is mounted last so the API routes above keep priority.
_console = _console_dir()
if _console is not None:
    app.mount("/", StaticFiles(directory=_console, html=True), name="console")
    logger.info("console mounted from %s", _console)
else:
    logger.warning("console assets not found; only the API is served")
