"""Prometheus exposition of the platform's own call chain.

The numbers are derived from the recorded spans and usage records, so they
agree across replicas and survive a restart. The metrics are tenant
scoped: a scrape carries the same identity headers as the rest of the API.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.security import PlatformPrincipal, get_metrics_principal, require_permission
from app.services import alerts as alert_service
from app.services import budget
from app.services.observability import (
    load_spans,
    overview,
    render_metrics,
    summarise_traces,
    usage_totals,
)
from app.services.tenants import resolve_tenant_id

router = APIRouter(prefix="/platform/v1", tags=["observability"])

PROMETHEUS_MEDIA_TYPE = "text/plain; version=0.0.4; charset=utf-8"

# Session cookie (or dev headers) still work; Prometheus uses Bearer
# PLATFORM_METRICS_TOKEN + X-Platform-Tenant when identity is not dev.
_require_metrics_read = require_permission("traces:read", principal_dependency=get_metrics_principal)


@router.get("/metrics")
async def metrics(
    principal: Annotated[PlatformPrincipal, Depends(_require_metrics_read)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Expose the tenant's call chain metrics in the Prometheus format."""
    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    spans = await load_spans(session, tenant_id, limit=20000, aggregate=True)
    traces = summarise_traces(spans)

    run_statuses: dict[str, int] = {}
    for trace in traces:
        status_value = trace.get("run_status")
        if status_value:
            run_statuses[status_value] = run_statuses.get(status_value, 0) + 1

    _, _, alert_results = await alert_service.evaluate_tenant(session, tenant_id)

    body = render_metrics(
        {
            "overview": overview(traces),
            "usage": await usage_totals(session, tenant_id),
            "run_statuses": run_statuses,
            "budget": (await budget.snapshot(session, tenant_id)).as_dict() if budget.enabled() else None,
            "alerts": [result.as_dict() for result in alert_results],
        }
    )
    return Response(content=body, media_type=PROMETHEUS_MEDIA_TYPE)
