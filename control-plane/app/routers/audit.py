"""Audit receiver for the platform audit middleware.

The middleware runs inside the DeerFlow process and reports every tool call
back to the platform. It carries the run's trace id, so the record joins the
same chain as the run and its runtime events.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session

router = APIRouter(prefix="/platform/v1", tags=["audit"])


class AuditEvent(BaseModel):
    """A tool call reported by the platform audit middleware."""

    model_config = ConfigDict(extra="ignore")

    trace_id: str | None = None
    user_id: str | None = None
    tool: str = ""
    args_digest: str | None = None
    outcome: str = "ok"
    error_type: str | None = None
    duration_ms: float | None = None


@router.post("/audit")
async def record_audit(
    event: AuditEvent,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Record a tool call as a span of the run trace."""
    from app.models import TraceRecord, User
    from app.services.tracing import record_span

    tenant_id = None
    if event.user_id:
        row = await session.scalar(
            select(User).where(User.deerflow_user_id == event.user_id)
        )
        if row is not None:
            tenant_id = row.tenant_id

    trace_id = event.trace_id or (str(tenant_id) if tenant_id else "audit")
    await record_span(
        session,
        trace_id=trace_id,
        tenant_id=tenant_id,
        kind="audit",
        title=f"tool {event.tool}",
        status="ok" if event.outcome == "ok" else "err",
        duration_ms=int(event.duration_ms) if event.duration_ms is not None else None,
        detail={
            "tool": event.tool,
            "args_digest": event.args_digest,
            "outcome": event.outcome,
            "error_type": event.error_type,
        },
    )
    await session.commit()
    return {"recorded": True, "trace_id": trace_id}
