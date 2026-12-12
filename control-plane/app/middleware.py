"""Trace propagation for the control plane.

Every control plane request gets a trace id, taken from the incoming
X-Trace-Id header or freshly generated. The id is returned to the caller and
recorded as a span, so a browser session and the DeerFlow run it triggered
can be followed as one chain.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from app.logs import log_context
from app.services.tracing import new_trace_id, record_span

TRACE_HEADER = "X-Trace-Id"


class TraceMiddleware(BaseHTTPMiddleware):
    """Assign a trace id and record the request as a span."""

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        trace_id = request.headers.get(TRACE_HEADER) or new_trace_id()
        request.state.trace_id = trace_id

        # Every log line written while this request is handled carries the
        # trace id and the tenant, so a log and a trace can be tied together
        # without the call sites repeating themselves.
        tenant = request.headers.get("X-Platform-Tenant")
        with log_context(trace_id=trace_id, tenant=tenant):
            started = time.monotonic()
            status_code = 500
            response: Response | None = None
            try:
                response = await call_next(request)
                status_code = response.status_code
            finally:
                duration_ms = int((time.monotonic() - started) * 1000)
                if response is not None:
                    response.headers[TRACE_HEADER] = trace_id
                await self._record(request, trace_id, status_code, duration_ms)
            return response

    async def _record(self, request: Request, trace_id: str, status_code: int, duration_ms: int) -> None:
        """Persist the span, ignoring failures."""
        path = request.url.path
        if not path.startswith("/platform/v1"):
            return
        try:
            from app.db import SessionFactory
            from app.services.tenants import resolve_tenant_id

            async with SessionFactory() as session:
                tenant_id = None
                slug = request.headers.get("X-Platform-Tenant")
                if slug:
                    tenant_id = await resolve_tenant_id(session, slug)
                await record_span(
                    session,
                    trace_id=trace_id,
                    tenant_id=tenant_id,
                    kind="api",
                    title=f"{request.method} {path}",
                    status="ok" if status_code < 400 else "error",
                    duration_ms=duration_ms,
                    detail={"status_code": status_code, "method": request.method, "path": path},
                )
                await session.commit()
        except Exception:  # noqa: BLE001 - observability must never break a request
            return
