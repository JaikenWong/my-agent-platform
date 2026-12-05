"""Audit middleware.

Records tool invocations for the calling tenant. The platform control plane is
the durable sink; when it is unreachable the record is emitted to the
gateway's own log so nothing is silently lost.

Both the sync and the async hooks are implemented: the gateway drives the
agent asynchronously, so a middleware that only defines the sync hook fails
the run.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.runtime import Runtime

from platform_middlewares._context import resolve_effective_user_id

logger = logging.getLogger(__name__)


def _current_trace_id() -> str | None:
    # The gateway binds one trace id per run, so the audit record lands on the
    # same chain as the run and its runtime events.
    try:
        from deerflow.trace_context import get_current_trace_id

        return get_current_trace_id()
    except Exception:  # pragma: no cover - outside a DeerFlow process
        return None


def _args_digest(args: Any) -> str:
    try:
        payload = json.dumps(args, sort_keys=True, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        payload = repr(args)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


class PlatformAuditMiddleware(AgentMiddleware[AgentState]):
    """Emit one audit record per tool call."""

    def __init__(self, control_plane_url: str | None = None, timeout_seconds: float = 3.0) -> None:
        super().__init__()
        resolved = control_plane_url or os.environ.get("PLATFORM_CONTROL_PLANE_URL", "")
        self._control_plane_url = resolved.rstrip("/") if resolved else None
        self._timeout = timeout_seconds

    def release_policy_parameters(self) -> dict[str, object]:
        return {"control_plane_url": self._control_plane_url, "timeout_seconds": self._timeout}

    def _record(
        self,
        request: ToolCallRequest,
        outcome: str,
        duration_ms: float,
        error_type: str | None = None,
    ) -> dict[str, Any]:
        return {
            "trace_id": _current_trace_id(),
            "user_id": resolve_effective_user_id(getattr(request, "runtime", None)),
            "tool": str(request.tool_call.get("name") or ""),
            "args_digest": _args_digest(request.tool_call.get("args")),
            "outcome": outcome,
            "error_type": error_type,
            "duration_ms": round(duration_ms, 2),
        }

    def _emit(self, record: dict[str, Any]) -> None:
        if not self._control_plane_url:
            logger.info("audit %s", json.dumps(record, ensure_ascii=False, default=str))
            return
        try:
            import httpx

            httpx.post(
                f"{self._control_plane_url}/platform/v1/audit",
                json=record,
                timeout=self._timeout,
            )
        except Exception:  # noqa: BLE001 - auditing must not break a run
            logger.warning("audit emit failed", exc_info=True)
            logger.info("audit %s", json.dumps(record, ensure_ascii=False, default=str))

    async def _aemit(self, record: dict[str, Any]) -> None:
        if not self._control_plane_url:
            logger.info("audit %s", json.dumps(record, ensure_ascii=False, default=str))
            return
        try:
            import httpx

            async with httpx.AsyncClient(timeout=self._timeout) as client:
                await client.post(f"{self._control_plane_url}/platform/v1/audit", json=record)
        except Exception:  # noqa: BLE001 - auditing must not break a run
            logger.warning("audit emit failed", exc_info=True)
            logger.info("audit %s", json.dumps(record, ensure_ascii=False, default=str))

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Any],
    ) -> ToolMessage | Any:
        started = time.monotonic()
        try:
            result = handler(request)
        except Exception as exc:  # noqa: BLE001 - audit must observe failures too
            self._emit(self._record(request, "error", (time.monotonic() - started) * 1000, type(exc).__name__))
            raise
        self._emit(self._record(request, "ok", (time.monotonic() - started) * 1000))
        return result

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Any]],
    ) -> ToolMessage | Any:
        started = time.monotonic()
        try:
            result = await handler(request)
        except Exception as exc:  # noqa: BLE001 - audit must observe failures too
            await self._aemit(self._record(request, "error", (time.monotonic() - started) * 1000, type(exc).__name__))
            raise
        await self._aemit(self._record(request, "ok", (time.monotonic() - started) * 1000))
        return result

    def before_agent(self, state: AgentState, runtime: Runtime) -> None:
        logger.debug("audit middleware active for user %r", resolve_effective_user_id(runtime))
