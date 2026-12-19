"""Resolve tenant-authorized platform runs before querying the shared project."""

from __future__ import annotations

import asyncio
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import Agent, TraceRecord
from app.security import PlatformPrincipal, require_permission
from app.services import langfuse
from app.services.tenants import resolve_tenant_id

router = APIRouter(prefix="/platform/v1/langfuse", tags=["traces"])


Reader = Annotated[PlatformPrincipal, Depends(require_permission("langfuse:read"))]
Session = Annotated[AsyncSession, Depends(get_session)]


async def records(session, principal, record_id=None, trace_id=None):
    tenant = await resolve_tenant_id(session, principal.tenant_slug)
    query = (
        select(TraceRecord, Agent.deerflow_owner_user_id)
        .join(Agent, TraceRecord.agent_id == Agent.id)
        .where(
            TraceRecord.tenant_id == tenant,
            Agent.tenant_id == tenant,
            TraceRecord.kind == "run",
            TraceRecord.thread_id.is_not(None),
            Agent.deerflow_owner_user_id.is_not(None),
        )
    )
    if trace_id:
        query = query.where(TraceRecord.trace_id == trace_id)
    if record_id:
        query = query.where(TraceRecord.id == record_id)
    rows = (await session.execute(query.order_by(TraceRecord.started_at.desc()).limit(30))).all()
    # Don't occupy a pooled connection while waiting on the observations API.
    await session.commit()
    return rows


@router.get("")
async def recent(
    principal: Reader,
    session: Session,
    trace_id: str | None = None,
):
    runs = await records(session, principal, trace_id=trace_id)
    sessions = list(dict.fromkeys(record.thread_id for record, _ in runs if record.thread_id))[:8]
    async with langfuse.client() as http:
        pages = await asyncio.gather(*(langfuse.observations(http, sessionId=key) for key in sessions))
        by_session = dict(zip(sessions, pages, strict=True))
        items = []
        for record, owner in runs:
            roots = [r for r in by_session.get(record.thread_id, []) if langfuse.belongs(r, record, owner)]
            if roots:
                items.append(
                    {
                        "id": record.id,
                        "agent": record.agent_name,
                        "trace_id": record.trace_id,
                        "started_at": record.started_at,
                        "duration_ms": record.duration_ms,
                        "roots": len(roots),
                    }
                )
        return {"runs": items, "sessions": len(sessions)}


@router.get("/{record_id}")
async def detail(
    record_id: UUID,
    principal: Reader,
    session: Session,
):
    rows = await records(session, principal, record_id)
    if not rows:
        raise HTTPException(404, "本租户没有该运行记录。")
    record, owner = rows[0]
    async with langfuse.client() as http:
        page = await langfuse.observations(http, sessionId=record.thread_id)
        roots = [r for r in page if langfuse.belongs(r, record, owner)]
        if not roots:
            raise HTTPException(404, "Langfuse 暂无与该运行匹配的观测，请稍后刷新。")
        trees = await asyncio.gather(*(langfuse.tree(http, r, record, owner) for r in roots[:6]))
        return {"trees": trees, "partial": len(roots) > 6 or len(page) >= 100 or any(t["partial"] for t in trees)}
