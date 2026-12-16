"""Confirmation API for the gateway middleware and the console.

``POST /confirmations/check`` is called from DeerFlow (mesh-authenticated),
like quota and audit. ``GET /confirmations`` is for operators and requires
``confirmations:read``.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import PendingConfirmation
from app.schemas import (
    ConfirmationCheckRequest,
    ConfirmationCheckResponse,
    ConfirmationRecord,
)
from app.security import PlatformPrincipal, require_permission
from app.services import confirmations as confirm_service
from app.services.tenants import resolve_tenant_id

router = APIRouter(prefix="/platform/v1", tags=["confirmations"])


@router.post("/confirmations/check", response_model=ConfirmationCheckResponse)
async def check_confirmation(
    body: ConfirmationCheckRequest,
    session: AsyncSession = Depends(get_session),
) -> ConfirmationCheckResponse:
    """Gateway: may this tool call proceed, or must the user click first?"""
    return await confirm_service.check_tool_call(
        session,
        user_id=body.user_id,
        tool=body.tool,
        args=body.args,
        trace_id=body.trace_id,
        thread_id=body.thread_id,
        tool_call_id=body.tool_call_id,
        capabilities=body.capabilities,
    )


@router.get("/confirmations", response_model=list[ConfirmationRecord])
async def list_confirmations(
    agent: str | None = Query(default=None, max_length=63, description="Only this agent's requests."),
    principal: PlatformPrincipal = Depends(require_permission("confirmations:read")),
    session: AsyncSession = Depends(get_session),
) -> list[ConfirmationRecord]:
    """Recent confirmation requests of the caller's tenant."""
    await confirm_service.expire_stale(session)
    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    query = select(PendingConfirmation).where(PendingConfirmation.tenant_id == tenant_id)
    if agent:
        query = query.where(PendingConfirmation.agent_name == agent)
    rows = list(await session.scalars(query.order_by(PendingConfirmation.created_at.desc()).limit(100)))
    return [
        ConfirmationRecord(
            id=str(row.id),
            agent=row.agent_name,
            tool_name=row.tool_name,
            args_digest=row.args_digest,
            status=row.status,
            external_user_id=row.external_user_id,
            channel=row.channel,
            chat_id=row.chat_id,
            expires_at=row.expires_at.isoformat(),
            decided_at=row.decided_at.isoformat() if row.decided_at else None,
            error=row.card_error,
            mode=row.mode or "refuse",
            run_id=str(row.run_id) if row.run_id else None,
            created_at=row.created_at.isoformat() if row.created_at else "",
        )
        for row in rows
    ]
