"""Audit middleware.

Records tool invocations for the calling tenant. The platform control plane is
the durable sink; when it is unreachable the record is emitted to the
gateway's own log so nothing is silently lost.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Callable
from typing import Any

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.runtime import Runtime

from platform_middlewares._context import resolve_effective_user_id

logger = logging.getLogger(__name__)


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
        self._control_plane_url = control_plane_url.rstrip("/") if control_plane_url else None
        self._timeout = timeout_seconds

    def release_policy_parameters(self) -> dict[str, object]:
        return {"control_plane_url": self._control_plane_url, "timeout_seconds": self._timeout}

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

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Any],
    ) -> ToolMessage | Any:
        tool_name = str(request.tool_call.get("name") or "")
        started = time.monotonic()
        try:
            result = handler(request)
        except Exception as exc:  # noqa: BLE001 - audit must observe failures too
            self._emit(
                {
                    "user_id": resolve_effective_user_id(getattr(request, "runtime", None)),
                    "tool": tool_name,
                    "args_digest": _args_digest(request.tool_call.get("args")),
                    "outcome": "error",
                    "error_type": type(exc).__name__,
                    "duration_ms": round((time.monotonic() - started) * 1000, 2),
                }
            )
            raise

        self._emit(
            {
                "user_id": resolve_effective_user_id(getattr(request, "runtime", None)),
                "tool": tool_name,
                "args_digest": _args_digest(request.tool_call.get("args")),
                "outcome": "ok",
                "duration_ms": round((time.monotonic() - started) * 1000, 2),
            }
        )
        return result

    def before_agent(self, state: AgentState, runtime: Runtime) -> None:
        logger.debug("audit middleware active for user %r", resolve_effective_user_id(runtime))
