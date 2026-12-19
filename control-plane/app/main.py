"""Control plane application entrypoint."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.config import settings
from app.middleware import TraceMiddleware
from app.services.budget import BudgetError, BudgetExceeded
from app.routers import a2a as a2a_router
from app.routers import agents as agents_router
from app.routers import alerts as alerts_router
from app.routers import auth as auth_router
from app.routers import audit as audit_router
from app.routers import authz as authz_router
from app.routers import catalog as catalog_router
from app.routers import channels as channels_router
from app.routers import confirmations as confirmations_router
from app.routers import knowledge_reviews as knowledge_reviews_router
from app.routers import lab as lab_router
from app.routers import langfuse as langfuse_router
from app.routers import logs as logs_router
from app.routers import runs as runs_router
from app.routers import metrics as metrics_router
from app.routers import quota as quota_router
from app.routers import traces as traces_router
from app.routers import usage as usage_router
from app.services.catalog import CatalogSyncError
from app.workers.runner import sweep_loop, worker_loop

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


def _admin_client():
    from app.deerflow.admin import DeerFlowAdminClient

    return DeerFlowAdminClient(
        settings.deerflow_base_url,
        email=settings.deerflow_admin_email,
        password=settings.deerflow_admin_password,
        timeout=settings.deerflow_timeout_seconds,
    )


async def _seed_catalog_when_ready() -> None:
    """Apply the platform catalog once the gateway answers.

    A fresh deployment starts with an empty extensions document, so the
    platform pushes its catalog as soon as the gateway is reachable. Later
    catalog changes are pushed by the catalog endpoints themselves.
    """
    from app.db import SessionFactory
    from app.services.catalog import sync_all

    for _ in range(150):
        await asyncio.sleep(2)
        client = _admin_client()
        try:
            await client.list_managed_models()
        except Exception:  # noqa: BLE001 - the gateway is not up yet
            await client.aclose()
            continue
        try:
            async with SessionFactory() as session:
                await sync_all(session, None, client)
            logger.info("pushed the catalog to the deployment")
        except Exception:  # noqa: BLE001 - seeding is best effort
            logger.warning("could not seed the catalog", exc_info=True)
        finally:
            await client.aclose()
        return


@asynccontextmanager
async def lifespan(_: FastAPI):
    """Prepare the schema and the runtime state the gateway expects.

    Local development convenience; a production deployment should run
    migrations and provision the extensions document itself.
    """
    from app.db import SessionFactory, init_schema
    from app.logs import configure_logging
    from app.services.extensions import ensure_extensions_file

    # Logs are JSON on stdout from the very first line: the collector that
    # ships them to the log store tails the container output, so the format
    # has to be settled before anything is written.
    configure_logging(settings.log_level)

    await init_schema()

    if settings.extensions_config_path:
        ensure_extensions_file(settings.extensions_config_path)

    seeder = asyncio.create_task(_seed_catalog_when_ready())
    workers = [
        asyncio.create_task(worker_loop(SessionFactory))
        for _ in range(settings.run_workers)
    ]
    sweeper = asyncio.create_task(sweep_loop(SessionFactory))
    try:
        yield
    finally:
        seeder.cancel()
        sweeper.cancel()
        for worker in workers:
            worker.cancel()
        with suppress(asyncio.CancelledError):
            await sweeper
        with suppress(asyncio.CancelledError):
            await seeder
        for worker in workers:
            with suppress(asyncio.CancelledError):
                await worker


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



@app.exception_handler(CatalogSyncError)
async def _catalog_refusal(_: Request, exc: CatalogSyncError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": str(exc)})


@app.exception_handler(BudgetError)
async def _budget_refusal(_: Request, exc: BudgetError) -> JSONResponse:
    """A refused reservation is a readable 429/503, never a bare 500."""
    body: dict[str, object] = {"detail": str(exc)}
    if isinstance(exc, BudgetExceeded):
        body["budget"] = exc.snapshot.as_dict()
    return JSONResponse(status_code=exc.status_code, content=body)


app.include_router(a2a_router.router)
app.include_router(agents_router.router)
app.include_router(alerts_router.router)
app.include_router(auth_router.router)
app.include_router(audit_router.router)
app.include_router(catalog_router.router)
app.include_router(channels_router.router)
app.include_router(confirmations_router.router)
app.include_router(authz_router.router)
app.include_router(runs_router.router)
app.include_router(knowledge_reviews_router.router)
app.include_router(lab_router.router)
app.include_router(langfuse_router.router)
app.include_router(logs_router.router)
app.include_router(metrics_router.router)
app.include_router(quota_router.router)
app.include_router(traces_router.router)
app.include_router(usage_router.router)

# Trace propagation wraps every request and records it as a span.
app.add_middleware(TraceMiddleware)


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


# The console is mounted last so the API routes keep priority.
_console = _console_dir()
if _console is not None:
    app.mount("/", StaticFiles(directory=_console, html=True), name="console")
    logger.info("console mounted from %s", _console)
else:
    logger.warning("console assets not found; only the API is served")
