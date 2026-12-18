"""Confirmation middleware.

When a tool is listed in the agent definition's confirmation policy, this
middleware asks the control plane before calling the handler. The control
plane answers one of:

``allow``
    run the tool.
``interrupt`` (path B, the default)
    the run **pauses here** with LangGraph's ``interrupt()``. The control plane
    sends a Feishu card, and the click -- or the timeout, which is a rejection --
    comes back as the value of ``interrupt()`` when the run is resumed on the
    same thread and checkpoint. Approved: the tool runs with its original
    arguments (checked against the digest the user saw). Rejected: the tool
    answers with the reason, and the agent carries on.
``await_confirmation`` / ``deny`` (path A, the fallback)
    the tool is refused with a message; a later turn consumes an approval
    that matches the locked args digest.

The policy lives in the control plane (per agent); this middleware only
asks. It advertises ``capabilities=["interrupt"]`` so a control plane never
asks an old middleware to pause, and drops it inside a sub-agent, whose
graph cannot be resumed from the platform (those calls are held the path A
way).

Replay: resuming re-runs this node from its start, so everything before
``interrupt()`` runs twice. The check is wrapped in a LangGraph ``task`` (its
result is checkpointed, like upstream's own approval middleware does), and
the control plane answers a repeated ``(run, tool_call_id)`` from the row it
already has -- no second card, no second row.
"""

from __future__ import annotations

import hashlib
import json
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


INTERRUPT_KIND = "platform_confirm"


def args_digest(args: Any) -> str:
    """Same digest the control plane computes (``services/confirmations.args_digest``)."""
    try:
        payload = json.dumps(args, sort_keys=True, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        payload = repr(args)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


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
    except Exception:  # noqa: BLE001 - outside a graph there is no thread
        return None


class PlatformConfirmMiddleware(AgentMiddleware[AgentState]):
    """Hold tool calls that still need a Feishu confirmation."""

    def __init__(
        self,
        control_plane_url: str | None = None,
        timeout_seconds: float = 5.0,
        fail_open: bool = False,
        user_header: str = "X-Platform-User",
        interrupt_enabled: bool = True,
    ) -> None:
        super().__init__()
        self._interrupt_enabled = interrupt_enabled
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
            "interrupt_enabled": self._interrupt_enabled,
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
            "thread_id": _current_thread_id(getattr(request, "runtime", None)),
            "tool_call_id": str(request.tool_call.get("id") or "") or None,
            "capabilities": self._capabilities(request),
        }

    def _capabilities(self, request: ToolCallRequest) -> list[str]:
        if not self._interrupt_enabled:
            return []
        if _runtime_context(getattr(request, "runtime", None)).get("is_subagent"):
            return []
        return ["interrupt"]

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

    def _interrupt_payload(self, request: ToolCallRequest, verdict: dict[str, Any]) -> dict[str, Any]:
        args = request.tool_call.get("args")
        return {
            "kind": INTERRUPT_KIND,
            "version": 1,
            "confirmation_id": verdict.get("confirmation_id"),
            "tool": str(request.tool_call.get("name") or ""),
            "tool_call_id": str(request.tool_call.get("id") or ""),
            "args_digest": verdict.get("args_digest") or args_digest(args),
            "expires_at": verdict.get("expires_at"),
        }

    def _after_decision(
        self, request: ToolCallRequest, verdict: dict[str, Any], answer: Any
    ) -> ToolMessage | None:
        """Turn the resume value into "run the tool" (``None``) or a refusal.

        Anything that is not a clear approval for *this* confirmation and *these*
        arguments refuses the tool: a missing, foreign or malformed answer must
        never run it.
        """
        tool_name = str(request.tool_call.get("name") or "")
        if not isinstance(answer, dict):
            return self._refusal(
                request, {"message": f"Tool {tool_name!r} was NOT executed: the confirmation answer was not understood."}
            )
        if answer.get("confirmation_id") != verdict.get("confirmation_id"):
            return self._refusal(
                request,
                {"message": f"Tool {tool_name!r} was NOT executed: the answer belongs to a different confirmation."},
            )
        if answer.get("decision") != "approve":
            return self._refusal(
                request,
                {
                    "message": answer.get("message")
                    or f"Tool {tool_name!r} was NOT executed: the confirmation was rejected.",
                    "confirmation_id": answer.get("confirmation_id"),
                },
            )
        locked = answer.get("args_digest") or verdict.get("args_digest")
        if args_digest(request.tool_call.get("args")) != locked:
            return self._refusal(
                request,
                {
                    "message": (
                        f"Tool {tool_name!r} was NOT executed: its arguments are not the ones the user approved "
                        f"(approved digest {locked})."
                    )
                },
            )
        return None

    async def _cached_check(self, request: ToolCallRequest) -> dict[str, Any] | None:
        """The control plane's verdict, checkpointed so a resumed run does not ask again.

        Without the checkpoint a replay would ask a second time, and a control
        plane that happened to be down at that moment would (under ``fail_open``)
        turn a rejected call into an allowed one.
        """
        try:
            from langgraph.config import get_config
            from langgraph.func import task

            get_config()
        except Exception:  # noqa: BLE001 - no graph around (unit tests): ask directly
            return await self._acheck(request)

        @task(name="platform_confirm_check")
        async def check() -> dict[str, Any] | None:
            return await self._acheck(request)

        return await check()

    def _cached_check_sync(self, request: ToolCallRequest) -> dict[str, Any] | None:
        try:
            from langgraph.config import get_config
            from langgraph.func import task

            get_config()
        except Exception:  # noqa: BLE001
            return self._check(request)

        @task(name="platform_confirm_check")
        def check() -> dict[str, Any] | None:
            return self._check(request)

        return check().result()

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Any],
    ) -> ToolMessage | Any:
        verdict = self._cached_check_sync(request)
        action = str((verdict or {}).get("action") or "allow")
        if verdict is None or action == "allow":
            return handler(request)
        if action == "interrupt":
            from langgraph.types import interrupt

            # Not inside any try/except: the interrupt is an exception the graph must see.
            answer = interrupt(self._interrupt_payload(request, verdict))
            refusal = self._after_decision(request, verdict, answer)
            return refusal if refusal is not None else handler(request)
        return self._refusal(request, verdict)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Any]],
    ) -> ToolMessage | Any:
        verdict = await self._cached_check(request)
        action = str((verdict or {}).get("action") or "allow")
        if verdict is None or action == "allow":
            return await handler(request)
        if action == "interrupt":
            from langgraph.types import interrupt

            # Not inside any try/except: the interrupt is an exception the graph must see.
            answer = interrupt(self._interrupt_payload(request, verdict))
            refusal = self._after_decision(request, verdict, answer)
            return refusal if refusal is not None else await handler(request)
        return self._refusal(request, verdict)

    def before_agent(self, state: AgentState, runtime: Runtime) -> None:
        logger.debug("confirm middleware active for user %r", resolve_effective_user_id(runtime))
