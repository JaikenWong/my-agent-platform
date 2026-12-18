"""Runtime authz API for the gateway middleware and the console.

``POST /authz/check`` is called from DeerFlow (mesh-authenticated), like
confirmations and quota. ``GET /authz/decisions`` is for operators and
requires ``authz:read``.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import AuditLog
from app.schemas import AuthzCheckRequest, AuthzCheckResponse, AuthzDecisionRecord
from app.security import PlatformPrincipal, require_permission
from app.services import authz as authz_service
from app.services.tenants import resolve_tenant_id

router = APIRouter(prefix="/platform/v1", tags=["authz"])


@router.post("/authz/check", response_model=AuthzCheckResponse)
async def check_authz(
    body: AuthzCheckRequest,
    session: AsyncSession = Depends(get_session),
) -> AuthzCheckResponse:
    """Gateway: may this tool call proceed under the agent's authz policy?"""
    return await authz_service.check_tool_call(
        session,
        user_id=body.user_id,
        tool=body.tool,
        args=body.args,
        trace_id=body.trace_id,
        thread_id=body.thread_id,
        tool_call_id=body.tool_call_id,
        is_subagent=body.is_subagent,
    )


@router.get("/authz/decisions", response_model=list[AuthzDecisionRecord])
async def list_authz_decisions(
    agent: str | None = Query(default=None, max_length=63, description="Only this agent's decisions."),
    principal: PlatformPrincipal = Depends(require_permission("authz:read")),
    session: AsyncSession = Depends(get_session),
) -> list[AuthzDecisionRecord]:
    """Recent authz decisions of the caller's tenant (from audit_logs)."""
    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    query = (
        select(AuditLog)
        .where(AuditLog.tenant_id == tenant_id, AuditLog.action == "authz.decision")
        .order_by(AuditLog.created_at.desc())
        .limit(100)
    )
    rows = list(await session.scalars(query))
    out: list[AuthzDecisionRecord] = []
    for row in rows:
        detail = row.detail or {}
        if agent and detail.get("agent") != agent:
            continue
        out.append(
            AuthzDecisionRecord(
                id=str(row.id),
                agent=detail.get("agent"),
                tool_name=str(detail.get("tool_name") or ""),
                effect=str(detail.get("effect") or ""),
                rule_id=detail.get("rule_id"),
                subject_kind=detail.get("subject_kind"),
                subject_id=detail.get("subject_id"),
                message=detail.get("message"),
                default_applied=bool(detail.get("default_applied")),
                created_at=row.created_at.isoformat() if row.created_at else "",
            )
        )
    return out
