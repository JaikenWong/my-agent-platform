"""Tenant quota endpoints.

The quota middleware inside the DeerFlow Gateway asks the control plane
whether the calling tenant may proceed. It only knows the DeerFlow effective
user id, so the tenant is resolved from the recorded mapping rather than from
a request header.

The numbers come from the budget ledger (ADR-0009), read from the database on
every call, so every replica answers the same:

* ``charged``   what the tenant has confirmed consuming in the window
* ``reserved``  what runs in flight have set aside and not yet settled
* ``available`` ``limit - charged - reserved``: what a *new* run may reserve

A model call of a run that is already running is judged on ``charged`` alone:
the run holds its own reservation, so the cap other runs reserved must not
stop it. The verdict is a **429 with the reason** when confirmed consumption
has used the limit up; the middleware turns that into a readable message.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import get_session
from app.models import User
from app.services import budget

router = APIRouter(prefix="/platform/v1", tags=["quota"])


@router.get("/quota/{user_id}")
async def get_quota(
    user_id: str,
    session: AsyncSession = Depends(get_session),
) -> JSONResponse:
    """Report the budget of the tenant owning this DeerFlow user."""
    limit = settings.daily_token_quota

    row = await session.scalar(select(User).where(User.deerflow_user_id == user_id))
    if row is None:
        # Unknown identity: nothing is attributed to a tenant yet.
        return JSONResponse(
            {
                "user_id": user_id,
                "limit": limit,
                "used": 0,
                "charged": 0,
                "reserved": 0,
                "available": limit,
                "remaining": limit,
                "allowed": True,
                "resolved": False,
            }
        )

    snap = await budget.snapshot(session, row.tenant_id)
    allowed = limit <= 0 or not snap.exhausted
    body: dict[str, object] = {
        "user_id": user_id,
        "limit": limit,
        "used": snap.charged,
        "charged": snap.charged,
        "reserved": snap.reserved,
        "available": snap.available if limit > 0 else limit,
        "remaining": max(limit - snap.charged, 0),
        "allowed": allowed,
        "resolved": True,
    }
    if allowed:
        return JSONResponse(body)

    body["reason"] = (
        f"the tenant has consumed its token budget (charged {snap.charged} of {limit} in the last "
        f"{snap.window_hours}h); the platform quota refuses further model calls"
    )
    return JSONResponse(body, status_code=429)
