"""Tenant quota endpoints.

The quota middleware inside the DeerFlow Gateway asks the control plane
whether the calling tenant may proceed. It only knows the DeerFlow effective
user id, so the tenant is resolved from the recorded mapping rather than from
a request header.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import get_session
from app.models import UsageRecord, User

router = APIRouter(prefix="/platform/v1", tags=["quota"])


@router.get("/quota/{user_id}")
async def get_quota(
    user_id: str,
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """Report the remaining budget for the tenant owning this DeerFlow user."""
    limit = settings.daily_token_quota
    since = datetime.now(UTC) - timedelta(days=1)

    row = await session.scalar(select(User).where(User.deerflow_user_id == user_id))
    if row is None:
        # Unknown identity: nothing is attributed to a tenant yet.
        return {
            "user_id": user_id,
            "limit": limit,
            "used": 0,
            "remaining": limit,
            "allowed": True,
            "resolved": False,
        }

    used = await session.scalar(
        select(
            func.coalesce(func.sum(UsageRecord.input_tokens + UsageRecord.output_tokens), 0)
        ).where(
            UsageRecord.tenant_id == row.tenant_id,
            UsageRecord.occurred_at >= since,
        )
    )
    used_tokens = int(used or 0)

    return {
        "user_id": user_id,
        "limit": limit,
        "used": used_tokens,
        "remaining": max(limit - used_tokens, 0),
        "allowed": limit <= 0 or used_tokens < limit,
        "resolved": True,
    }
