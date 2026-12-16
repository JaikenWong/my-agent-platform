"""Alert rules and the dashboard of the calling tenant (R-5.6).

Both views are computed from persisted rows on every call, so any replica
answers the same and nothing has to be warmed up after a restart.

    GET /platform/v1/alerts            -> the rules, their state and thresholds
    GET /platform/v1/alerts/dashboard  -> the board: alerts + the numbers behind them
"""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.security import PlatformPrincipal, require_permission
from app.services import alerts as alert_service
from app.services.tenants import resolve_tenant_id

router = APIRouter(prefix="/platform/v1", tags=["alerts"])


@router.get("/alerts")
async def list_alerts(
    principal: PlatformPrincipal = Depends(require_permission("alerts:read")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """Evaluate every alert rule for the tenant, right now.

    ``state`` is ``ok`` / ``warning`` / ``critical``; a rule that has too
    few samples (or whose feature is off) reports ``no_data`` / ``disabled``
    instead of a guess. ``examples`` carries the latest offending rows with
    the reason the platform recorded.
    """
    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    now = datetime.now(UTC)
    _, th, results = await alert_service.evaluate_tenant(session, tenant_id, now=now)
    return {
        "tenant": principal.tenant_slug,
        "evaluated_at": now.isoformat(),
        "window_seconds": th.window_seconds,
        "state": alert_service.overall_state(results),
        "firing": sum(1 for result in results if result.firing),
        "alerts": [result.as_dict() for result in results],
    }


@router.get("/alerts/dashboard")
async def get_dashboard(
    principal: PlatformPrincipal = Depends(require_permission("alerts:read")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """The dashboard: budget, run outcomes over time, confirmations, alerts."""
    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    board = await alert_service.dashboard(session, tenant_id)
    board["tenant"] = principal.tenant_slug
    return board
