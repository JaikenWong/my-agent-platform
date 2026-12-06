"""Call chain observability endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import TraceRecord
from app.security import PlatformPrincipal, get_principal, require_permission
from app.services.observability import load_spans, overview, summarise_traces
from app.services.tenants import resolve_tenant_id

router = APIRouter(prefix="/platform/v1/traces", tags=["traces"])


def _parse_since(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"since is not an ISO timestamp: {value!r}",
        ) from exc


@router.get("")
async def list_traces(
    principal: PlatformPrincipal = Depends(require_permission("traces:read")),
    session: AsyncSession = Depends(get_session),
    limit: int = Query(default=100, ge=1, le=500),
    kind: str | None = Query(default=None),
    status: str | None = Query(default=None),
    agent: str | None = Query(default=None),
    since: str | None = Query(default=None),
) -> dict[str, Any]:
    """List the recent traces of the calling tenant.

    The spans of one logical operation share a trace id, so the response
    groups them and adds the aggregate of each group: how long it took, how
    many spans it holds, how many failed and how many tokens it burned.
    """
    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    spans = await load_spans(
        session,
        tenant_id,
        limit=2000,
        kind=kind,
        status=status,
        agent_name=agent,
        since=_parse_since(since),
    )
    grouped = summarise_traces(spans)
    return {
        "traces": [
            {
                "trace_id": trace["trace_id"],
                "agent_name": trace["agent_name"],
                "span_count": trace["span_count"],
                "kinds": trace["kinds"],
                "error_count": trace["error_count"],
                "run_status": trace["run_status"],
                "duration_ms": trace["duration_ms"],
                "started_at": trace["started_at"],
                "tokens": trace["tokens"],
                "spans": trace["spans"],
            }
            for trace in grouped[:limit]
        ],
        "overview": overview(grouped),
    }


@router.get("/{trace_id}")
async def get_trace(
    trace_id: str,
    principal: PlatformPrincipal = Depends(require_permission("traces:read")),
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
    spans = [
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
    ]
    agent_name = next((row.agent_name for row in rows if row.agent_name), None)
    summary = summarise_traces(
        [
            {
                "trace_id": trace_id,
                "kind": span["kind"],
                "title": span["title"],
                "status": span["status"],
                "duration_ms": span["duration_ms"],
                "agent_name": agent_name,
                "started_at": span["started_at"],
                "detail": span["detail"],
            }
            for span in spans
        ]
    )
    return {
        "trace_id": trace_id,
        "agent_name": agent_name,
        "spans": spans,
        "overview": overview(summary),
    }
