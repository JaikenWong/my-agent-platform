"""Call chain observability endpoints."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import TraceRecord
from app.security import PlatformPrincipal, get_principal
from app.services.tenants import resolve_tenant_id

router = APIRouter(prefix="/platform/v1/traces", tags=["traces"])


@router.get("")
async def list_traces(
    principal: PlatformPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
    limit: int = Query(default=100, ge=1, le=500),
    kind: str | None = Query(default=None),
) -> dict[str, Any]:
    """List the recent spans of the calling tenant."""
    from app.services.tracing import list_traces

    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    spans = await list_traces(session, tenant_id=tenant_id, limit=limit, kind=kind)
    traces: dict[str, dict[str, Any]] = {}
    for span in spans:
        entry = traces.setdefault(
            span["trace_id"],
            {"trace_id": span["trace_id"], "spans": [], "agent_name": span.get("agent_name")},
        )
        entry["spans"].append(span)
        if span.get("agent_name") and not entry.get("agent_name"):
            entry["agent_name"] = span["agent_name"]
    return {"traces": list(traces.values())}


@router.get("/{trace_id}")
async def get_trace(
    trace_id: str,
    principal: PlatformPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Return every span of one trace."""
    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    rows = list(
        await session.scalars(
            select(TraceRecord)
            .where(TraceRecord.tenant_id == tenant_id, TraceRecord.trace_id == trace_id)
            .order_by(TraceRecord.started_at)
        )
    )
    if not rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"trace {trace_id!r} not found",
        )
    return {
        "trace_id": trace_id,
        "agent_name": next((r.agent_name for r in rows if r.agent_name), None),
        "spans": [
            {
                "kind": row.kind,
                "title": row.title,
                "status": row.status,
                "duration_ms": row.duration_ms,
                "thread_id": row.thread_id,
                "run_id": row.run_id,
                "started_at": row.started_at.isoformat() if row.started_at else None,
                "detail": row.detail or {},
            }
            for row in rows
        ],
    }
