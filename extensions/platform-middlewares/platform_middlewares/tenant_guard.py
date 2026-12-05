"""Tenant guard middleware.

Enforces the platform's per-tenant tool policy at runtime. DeerFlow already
scopes agent definitions and memory by user id; this middleware adds the
runtime half of the isolation story: a tool call that is not permitted for
the calling tenant is refused before it reaches the tool.

It is deliberately fail-open on policy lookup failures for deny-lists that are
empty, and fail-closed when an explicit deny list exists. An empty policy
means "no extra restriction", which keeps the middleware inert in
single-tenant development deployments.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.runtime import Runtime

from platform_middlewares._context import resolve_effective_user_id

logger = logging.getLogger(__name__)


class PlatformTenantGuardMiddleware(AgentMiddleware[AgentState]):
    """Refuse tool calls that the calling tenant is not allowed to make."""

    def __init__(
        self,
        denied_tools: list[str] | None = None,
        denied_tool_prefixes: list[str] | None = None,
        allowed_tools: list[str] | None = None,
        deny_when_user_unresolved: bool = False,
    ) -> None:
        super().__init__()
        self._denied_tools = {t for t in (denied_tools or [])}
        self._denied_prefixes = tuple(denied_tool_prefixes or [])
        self._allowed_tools = {t for t in (allowed_tools or [])}
        self._deny_when_user_unresolved = deny_when_user_unresolved

    # Declared policy identity. DeerFlow's assembly descriptor prefers a
    # declared contract over probing private attributes, so changing a policy
    # changes the agent's behaviour fingerprint.
    def release_policy_parameters(self) -> dict[str, object]:
        return {
            "denied_tools": sorted(self._denied_tools),
            "denied_tool_prefixes": list(self._denied_prefixes),
            "allowed_tools": sorted(self._allowed_tools),
            "deny_when_user_unresolved": self._deny_when_user_unresolved,
        }

    def _is_denied(self, tool_name: str) -> bool:
        if tool_name in self._denied_tools:
            return True
        if self._denied_prefixes and tool_name.startswith(self._denied_prefixes):
            return True
        if self._allowed_tools and tool_name not in self._allowed_tools:
            return True
        return False

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Any],
    ) -> ToolMessage | Any:
        tool_name = str(request.tool_call.get("name") or "")
        if not tool_name:
            return handler(request)

        user_id = resolve_effective_user_id(getattr(request, "runtime", None))
        if user_id == "unknown" and self._deny_when_user_unresolved:
            return ToolMessage(
                content="The caller identity could not be resolved; the tool call was refused.",
                tool_call_id=str(request.tool_call.get("id") or ""),
                name=tool_name,
                status="error",
            )

        if self._is_denied(tool_name):
            return ToolMessage(
                content=(
                    f"Tool {tool_name!r} is not available to this agent. "
                    "Ask the operator to enable it in the agent's tool policy."
                ),
                tool_call_id=str(request.tool_call.get("id") or ""),
                name=tool_name,
                status="error",
            )

        return handler(request)

    def before_agent(self, state: AgentState, runtime: Runtime) -> None:
        user_id = resolve_effective_user_id(runtime)
        logger.debug("tenant guard active for user %r", user_id)
