"""Tenant usage reporting."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import get_session
from app.models import UsageRecord
from app.security import PlatformPrincipal, get_principal, require_permission
from app.services.tenants import resolve_tenant_id

router = APIRouter(prefix="/platform/v1", tags=["usage"])


@router.get("/usage")
async def get_usage(
    principal: PlatformPrincipal = Depends(require_permission("usage:read")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """Report the calling tenant's token usage for the last day."""
    limit = settings.daily_token_quota
    since = datetime.now(UTC) - timedelta(days=1)
    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)

    used = await session.scalar(
        select(
            func.coalesce(func.sum(UsageRecord.input_tokens + UsageRecord.output_tokens), 0)
        ).where(
            UsageRecord.tenant_id == tenant_id,
            UsageRecord.occurred_at >= since,
        )
    )
    used_tokens = int(used or 0)

    return {
        "tenant": principal.tenant_slug,
        "limit": limit,
        "used": used_tokens,
        "remaining": max(limit - used_tokens, 0) if limit else None,
        "window_hours": 24,
    }
