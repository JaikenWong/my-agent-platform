"""Call chain observability.

The control plane records its own API spans, and after an agent run it
records the DeerFlow side: the run summary, every runtime event and the
thread's token usage. All spans of one logical operation share a trace id.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.deerflow.client import DeerFlowClient
from app.models import TraceRecord


def new_trace_id() -> str:
    """Return a fresh trace id."""
    return uuid.uuid4().hex


async def record_span(
    session: AsyncSession,
    *,
    trace_id: str,
    tenant_id: uuid.UUID | None,
    kind: str,
    title: str,
    status: str = "ok",
    duration_ms: int | None = None,
    agent_id: uuid.UUID | None = None,
    agent_name: str | None = None,
    thread_id: str | None = None,
    run_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    """Store one span of the call chain."""
    session.add(
        TraceRecord(
            trace_id=trace_id,
            tenant_id=tenant_id,
            kind=kind,
            title=title,
            status=status,
            duration_ms=duration_ms,
            agent_id=agent_id,
            agent_name=agent_name,
            thread_id=thread_id,
            run_id=run_id,
            detail=detail or {},
        )
    )


async def collect_run_trace(
    session: AsyncSession,
    client: DeerFlowClient,
    *,
    trace_id: str,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    agent_name: str,
    thread_id: str,
) -> dict[str, Any]:
    """Record the DeerFlow side of a run: summary, events and token usage."""
    summary: dict[str, Any] = {}
    try:
        runs = await client.list_thread_runs(thread_id)
    except Exception:  # noqa: BLE001 - observability must not break a chat
        runs = []
    if runs:
        summary = runs[0]

    run_id = str(summary.get("run_id") or "")
    started = summary.get("created_at")
    duration_ms = None
    if isinstance(started, str) and started:
        try:
            created = datetime.fromisoformat(started.replace("Z", "+00:00"))
            duration_ms = max(int((datetime.now(UTC) - created).total_seconds() * 1000), 0)
        except ValueError:
            duration_ms = None

    await record_span(
        session,
        trace_id=trace_id,
        tenant_id=tenant_id,
        kind="run",
        title=f"run {run_id or thread_id}",
        status=str(summary.get("status") or "unknown"),
        duration_ms=duration_ms,
        agent_id=agent_id,
        agent_name=agent_name,
        thread_id=thread_id,
        run_id=run_id or None,
        detail={
            "llm_call_count": summary.get("llm_call_count"),
            "total_input_tokens": summary.get("total_input_tokens"),
            "total_output_tokens": summary.get("total_output_tokens"),
            "total_tokens": summary.get("total_tokens"),
            "lead_agent_tokens": summary.get("lead_agent_tokens"),
            "subagent_tokens": summary.get("subagent_tokens"),
            "middleware_tokens": summary.get("middleware_tokens"),
        },
    )

    if run_id:
        try:
            events = await client.list_run_events(thread_id, run_id)
        except Exception:  # noqa: BLE001
            events = []
        for event in events:
            await record_span(
                session,
                trace_id=trace_id,
                tenant_id=tenant_id,
                kind="event",
                title=str(event.get("event_type") or "event"),
                status="ok",
                agent_id=agent_id,
                agent_name=agent_name,
                thread_id=thread_id,
                run_id=run_id,
                detail={
                    "seq": event.get("seq"),
                    "category": event.get("category"),
                    "event_type": event.get("event_type"),
                    "content": _summarise(event.get("content")),
                    "metadata": event.get("metadata") or {},
                    "created_at": event.get("created_at"),
                },
            )

    return summary


def _summarise(content: Any) -> str:
    """Flatten an event payload into a short readable line."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content[:400]
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("type") or ""))
            else:
                parts.append(str(item))
        return " ".join(p for p in parts if p)[:400]
    if isinstance(content, dict):
        for key in ("text", "message", "name", "tool_name"):
            value = content.get(key)
            if isinstance(value, str) and value:
                return value[:400]
    return str(content)[:400]


async def list_traces(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    limit: int = 100,
    kind: str | None = None,
) -> list[dict[str, Any]]:
    """Return the recent spans of a tenant, newest first."""
    query = select(TraceRecord).where(TraceRecord.tenant_id == tenant_id)
    if kind:
        query = query.where(TraceRecord.kind == kind)
    query = query.order_by(TraceRecord.started_at.desc()).limit(limit)
    rows = list(await session.scalars(query))
    return [
        {
            "trace_id": row.trace_id,
            "kind": row.kind,
            "title": row.title,
            "status": row.status,
            "duration_ms": row.duration_ms,
            "agent_name": row.agent_name,
            "thread_id": row.thread_id,
            "run_id": row.run_id,
            "started_at": row.started_at.isoformat() if row.started_at else None,
            "detail": row.detail or {},
        }
        for row in rows
    ]
