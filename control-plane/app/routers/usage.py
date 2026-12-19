"""Tenant usage reporting."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import get_session
from app.security import PlatformPrincipal, require_permission
from app.services import budget, usage_report
from app.services.tenants import resolve_tenant_id

router = APIRouter(prefix="/platform/v1", tags=["usage"])


@router.get("/usage")
async def get_usage(
    principal: PlatformPrincipal = Depends(require_permission("usage:read")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """Report the calling tenant's token budget for the last day.

    ``charged`` (confirmed consumption) and ``reserved`` (set aside by runs
    in flight, not yet settled) are separate numbers on purpose: a full
    reservation is not consumption (ADR-0009). ``used`` is kept as an alias
    of ``charged`` for the clients that already read it.
    """
    limit = settings.daily_token_quota
    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    snap = await budget.snapshot(session, tenant_id)

    return {
        "tenant": principal.tenant_slug,
        "limit": limit,
        "used": snap.charged,
        "charged": snap.charged,
        "reserved": snap.reserved,
        "available": snap.available if limit else None,
        "remaining": max(limit - snap.charged, 0) if limit else None,
        "window_hours": snap.window_hours,
    }


@router.get("/usage/reservations")
async def list_reservations(
    state: str | None = None,
    limit: int = 50,
    principal: PlatformPrincipal = Depends(require_permission("usage:read")),
    session: AsyncSession = Depends(get_session),
) -> list[dict[str, object]]:
    """The tenant's recent budget reservations, newest first.

    Each row says what was reserved, what it settled at, and why -- the
    answer to "why was this run charged the whole cap".
    """
    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    rows = await budget.list_reservations(session, tenant_id, state=state, limit=limit)
    return [
        {
            "key": row.idempotency_key,
            "run_id": str(row.run_id) if row.run_id else None,
            "thread_id": row.thread_id,
            "state": row.state,
            "reserved_tokens": row.reserved_tokens,
            "charged_tokens": row.charged_tokens,
            "outcome": row.outcome,
            "reason": row.reason,
            "created_at": row.created_at.isoformat() if row.created_at else "",
            "settled_at": row.settled_at.isoformat() if row.settled_at else None,
        }
        for row in rows
    ]


@router.get("/usage/breakdown")
async def get_breakdown(
    principal: Annotated[PlatformPrincipal, Depends(require_permission("usage:read"))],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, object]:
    """Return tenant snapshot totals without exposing other users' private agents."""
    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    report = await usage_report.breakdown(session, tenant_id, principal.deerflow_user_id)
    return {"tenant": principal.tenant_slug, **report}
