"""Confirmation middleware (path A).

When a tool is listed in the agent definition's confirmation policy, this
middleware asks the control plane before calling the handler. The control
plane may allow the call, refuse it while a Feishu card is pending, or
deny it. The DeerFlow run is not paused mid-tool — a later turn consumes
an approval that matches the locked args digest.
"""

from __future__ import annotations

import logging
import os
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
    try:
        from deerflow.trace_context import get_current_trace_id

        return get_current_trace_id()
    except Exception:  # pragma: no cover - outside a DeerFlow process
        return None


class PlatformConfirmMiddleware(AgentMiddleware[AgentState]):
    """Refuse tool calls that still need a Feishu confirmation."""

    def __init__(
        self,
        control_plane_url: str | None = None,
        timeout_seconds: float = 5.0,
        fail_open: bool = True,
        user_header: str = "X-Platform-User",
    ) -> None:
        super().__init__()
        resolved = control_plane_url or os.environ.get("PLATFORM_CONTROL_PLANE_URL", "")
        self._control_plane_url = resolved.rstrip("/") if resolved else None
        self._timeout = timeout_seconds
        self._fail_open = fail_open
        self._user_header = user_header

    def release_policy_parameters(self) -> dict[str, object]:
        return {
            "control_plane_url": self._control_plane_url,
            "timeout_seconds": self._timeout,
            "fail_open": self._fail_open,
        }

    def _endpoint(self) -> str:
        return f"{self._control_plane_url}/platform/v1/confirmations/check"

    def _payload(self, request: ToolCallRequest) -> dict[str, Any]:
        args = request.tool_call.get("args")
        if not isinstance(args, dict):
            args = {"value": args}
        return {
            "user_id": resolve_effective_user_id(getattr(request, "runtime", None)),
            "tool": str(request.tool_call.get("name") or ""),
            "args": args,
            "trace_id": _current_trace_id(),
        }

    def _check(self, request: ToolCallRequest) -> dict[str, Any] | None:
        if not self._control_plane_url:
            return None
        tool = str(request.tool_call.get("name") or "")
        if not tool:
            return None
        try:
            import httpx

            response = httpx.post(
                self._endpoint(),
                json=self._payload(request),
                timeout=self._timeout,
                headers={self._user_header: resolve_effective_user_id(getattr(request, "runtime", None))},
            )
            if response.status_code >= 500:
                return None if self._fail_open else {"action": "deny", "message": "confirmation service unavailable"}
            if response.status_code >= 400:
                logger.warning("confirmation check HTTP %s: %s", response.status_code, response.text[:200])
                return None if self._fail_open else {"action": "deny", "message": "confirmation check refused"}
            body = response.json()
            return body if isinstance(body, dict) else None
        except Exception:  # noqa: BLE001 - confirmation must not crash a run
            logger.warning("confirmation check failed", exc_info=True)
            return None if self._fail_open else {"action": "deny", "message": "confirmation check failed"}

    async def _acheck(self, request: ToolCallRequest) -> dict[str, Any] | None:
        if not self._control_plane_url:
            return None
        tool = str(request.tool_call.get("name") or "")
        if not tool:
            return None
        try:
            import httpx

            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.post(
                    self._endpoint(),
                    json=self._payload(request),
                    headers={self._user_header: resolve_effective_user_id(getattr(request, "runtime", None))},
                )
            if response.status_code >= 500:
                return None if self._fail_open else {"action": "deny", "message": "confirmation service unavailable"}
            if response.status_code >= 400:
                logger.warning("confirmation check HTTP %s: %s", response.status_code, response.text[:200])
                return None if self._fail_open else {"action": "deny", "message": "confirmation check refused"}
            body = response.json()
            return body if isinstance(body, dict) else None
        except Exception:  # noqa: BLE001 - confirmation must not crash a run
            logger.warning("confirmation check failed", exc_info=True)
            return None if self._fail_open else {"action": "deny", "message": "confirmation check failed"}

    def _refusal(self, request: ToolCallRequest, verdict: dict[str, Any]) -> ToolMessage:
        tool_name = str(request.tool_call.get("name") or "")
        message = str(verdict.get("message") or f"Tool {tool_name!r} was refused pending user confirmation.")
        logger.warning("tool %r awaiting confirmation: %s", tool_name, verdict.get("confirmation_id"))
        return ToolMessage(
            content=message,
            tool_call_id=str(request.tool_call.get("id") or ""),
            name=tool_name,
            status="error",
        )

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Any],
    ) -> ToolMessage | Any:
        verdict = self._check(request)
        if verdict is not None and str(verdict.get("action") or "allow") != "allow":
            return self._refusal(request, verdict)
        return handler(request)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Any]],
    ) -> ToolMessage | Any:
        verdict = await self._acheck(request)
        if verdict is not None and str(verdict.get("action") or "allow") != "allow":
            return self._refusal(request, verdict)
        return await handler(request)

    def before_agent(self, state: AgentState, runtime: Runtime) -> None:
        logger.debug("confirm middleware active for user %r", resolve_effective_user_id(runtime))
