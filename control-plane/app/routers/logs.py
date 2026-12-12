"""The log lane's query API.

A separate surface from the traces: the log store is a different service
with a different availability, and the console shows the two side by side
without one depending on the other.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, status

from app.config import settings
from app.schemas import LogEntry, LogQuery
from app.security import PlatformPrincipal, require_permission
from app.services.logs import LogStore, LogStoreError, build_query

router = APIRouter(prefix="/platform/v1", tags=["logs"])


@router.get("/logs", response_model=list[LogEntry])
async def query_logs(
    query: LogQuery = Depends(),
    principal: PlatformPrincipal = Depends(require_permission("logs:read")),
) -> list[LogEntry]:
    """The log lines of this tenant.

    The tenant is always part of the query: the log lane is not a way
    around the data range of the caller.
    """
    if not settings.loki_url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="the log store is not configured (PLATFORM_LOKI_URL is empty)",
        )

    expression = query.query or build_query(
        service=query.service,
        level=query.level,
        keyword=query.keyword,
        trace_id=query.trace_id,
        tenant=principal.tenant_slug,
    )
    if query.trace_id and not query.query:
        expression = build_query(
            service=query.service,
            level=query.level,
            keyword=query.keyword,
            trace_id=query.trace_id,
            tenant=principal.tenant_slug,
        )

    since = datetime.now(UTC) - timedelta(minutes=max(1, min(query.since_minutes, 7 * 24 * 60)))
    store = LogStore(settings.loki_url, timeout=settings.log_query_timeout_seconds)
    try:
        lines = await store.query(query=expression, since=since, limit=query.limit)
    except LogStoreError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    finally:
        await store.aclose()

    return [LogEntry(**line.as_dict()) for line in lines]
