"""Runtime authorization middleware.

Before every tool call this middleware asks the control plane
``POST /platform/v1/authz/check``. A deny becomes a ToolMessage error and
**never** reaches confirmation (no Feishu card). Control-plane unreachability
is **fail-closed** by default (unlike ``PlatformConfirmMiddleware``), because
an unauthorized tool call is worse than a missed confirmation click.

Configure with ``PLATFORM_CONTROL_PLANE_URL`` / ``PLATFORM_AUTHZ_FAIL_OPEN``
(default false).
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


def _env_fail_open(default: bool = False) -> bool:
    raw = os.environ.get("PLATFORM_AUTHZ_FAIL_OPEN")
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _current_trace_id() -> str | None:
    try:
        from deerflow.trace_context import get_current_trace_id

        return get_current_trace_id()
    except Exception:  # pragma: no cover - outside a DeerFlow process
        return None


def _runtime_context(runtime: object) -> dict[str, Any]:
    context = getattr(runtime, "context", None)
    return context if isinstance(context, dict) else {}


def _current_thread_id(runtime: object) -> str | None:
    thread_id = _runtime_context(runtime).get("thread_id")
    if thread_id:
        return str(thread_id)
    try:
        from langgraph.config import get_config

        configurable = (get_config() or {}).get("configurable") or {}
        value = configurable.get("thread_id")
        return str(value) if value else None
    except Exception:  # noqa: BLE001
        return None


class PlatformAuthMiddleware(AgentMiddleware[AgentState]):
    """Refuse tool calls the agent's authz policy does not allow."""

    def __init__(
        self,
        control_plane_url: str | None = None,
        timeout_seconds: float = 5.0,
        fail_open: bool | None = None,
        user_header: str = "X-Platform-User",
    ) -> None:
        super().__init__()
        resolved = control_plane_url or os.environ.get("PLATFORM_CONTROL_PLANE_URL", "")
        self._control_plane_url = resolved.rstrip("/") if resolved else None
        self._timeout = timeout_seconds
        # Locked decision: fail-closed when the control plane is unreachable.
        self._fail_open = _env_fail_open(False) if fail_open is None else fail_open
        self._user_header = user_header

    def release_policy_parameters(self) -> dict[str, object]:
        return {
            "control_plane_url": self._control_plane_url,
            "timeout_seconds": self._timeout,
            "fail_open": self._fail_open,
        }

    def _endpoint(self) -> str:
        return f"{self._control_plane_url}/platform/v1/authz/check"

    def _payload(self, request: ToolCallRequest) -> dict[str, Any]:
        args = request.tool_call.get("args")
        if not isinstance(args, dict):
            args = {"value": args}
        runtime = getattr(request, "runtime", None)
        return {
            "user_id": resolve_effective_user_id(runtime),
            "tool": str(request.tool_call.get("name") or ""),
            "args": args,
            "trace_id": _current_trace_id(),
            "thread_id": _current_thread_id(runtime),
            "tool_call_id": str(request.tool_call.get("id") or "") or None,
            "is_subagent": bool(_runtime_context(runtime).get("is_subagent")),
        }

    def _unavailable(self, reason: str) -> dict[str, Any]:
        return {
            "action": "deny",
            "message": (
                f"authz denied: control plane {reason}; "
                "PlatformAuthMiddleware is fail-closed (set PLATFORM_AUTHZ_FAIL_OPEN=true only to override)"
            ),
        }

    def _check(self, request: ToolCallRequest) -> dict[str, Any] | None:
        if not self._control_plane_url:
            return None if self._fail_open else self._unavailable("URL is not configured")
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
                return None if self._fail_open else self._unavailable("is unavailable")
            if response.status_code >= 400:
                logger.warning("authz check HTTP %s: %s", response.status_code, response.text[:200])
                return None if self._fail_open else self._unavailable("refused the check")
            body = response.json()
            return body if isinstance(body, dict) else None
        except Exception:  # noqa: BLE001 - authz must not crash a run
            logger.warning("authz check failed", exc_info=True)
            return None if self._fail_open else self._unavailable("check failed")

    async def _acheck(self, request: ToolCallRequest) -> dict[str, Any] | None:
        if not self._control_plane_url:
            return None if self._fail_open else self._unavailable("URL is not configured")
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
                return None if self._fail_open else self._unavailable("is unavailable")
            if response.status_code >= 400:
                logger.warning("authz check HTTP %s: %s", response.status_code, response.text[:200])
                return None if self._fail_open else self._unavailable("refused the check")
            body = response.json()
            return body if isinstance(body, dict) else None
        except Exception:  # noqa: BLE001
            logger.warning("authz check failed", exc_info=True)
            return None if self._fail_open else self._unavailable("check failed")

    def _refusal(self, request: ToolCallRequest, verdict: dict[str, Any]) -> ToolMessage:
        tool_name = str(request.tool_call.get("name") or "")
        message = str(
            verdict.get("message")
            or f"authz denied tool {tool_name!r} (no reason from control plane)"
        )
        logger.warning("tool %r denied by authz: %s", tool_name, verdict.get("rule_id") or "default")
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
        action = str((verdict or {}).get("action") or "allow")
        if verdict is None or action == "allow":
            return handler(request)
        return self._refusal(request, verdict)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Any]],
    ) -> ToolMessage | Any:
        verdict = await self._acheck(request)
        action = str((verdict or {}).get("action") or "allow")
        if verdict is None or action == "allow":
            return await handler(request)
        return self._refusal(request, verdict)

    def before_agent(self, state: AgentState, runtime: Runtime) -> None:
        logger.debug("authz middleware active for user %r", resolve_effective_user_id(runtime))
