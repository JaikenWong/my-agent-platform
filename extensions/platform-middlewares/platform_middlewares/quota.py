"""Cluster-level quota middleware.

DeerFlow's own token_budget caps a single run; request_admission paces a
single process. Neither is a tenant quota across replicas. This middleware
asks the platform control plane for a verdict before each model call and
ends the run cleanly when the tenant is out of budget.

Failing open on a control-plane outage is a deliberate trade-off: a quota
service outage should not take every tenant's agents down. Set
fail_open=False to invert it.

Both the sync and the async hooks are implemented. The gateway drives the
agent asynchronously, so a middleware that only defines the sync hook fails
the run.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelCallResult, ModelRequest, ModelResponse
from langgraph.runtime import Runtime

from platform_middlewares._context import resolve_effective_user_id

logger = logging.getLogger(__name__)


class PlatformQuotaMiddleware(AgentMiddleware[AgentState]):
    """Refuse model calls once the tenant exceeds its budget."""

    def __init__(
        self,
        control_plane_url: str | None = None,
        timeout_seconds: float = 3.0,
        fail_open: bool = True,
        quota_header: str = "X-Platform-User",
    ) -> None:
        super().__init__()
        # The class path form of the extension spec cannot carry kwargs on
        # older DeerFlow releases, so the control plane URL may also come
        # from the environment.
        resolved = control_plane_url or os.environ.get("PLATFORM_CONTROL_PLANE_URL", "")
        self._control_plane_url = resolved.rstrip("/")
        self._timeout = timeout_seconds
        self._fail_open = fail_open
        self._quota_header = quota_header

    def release_policy_parameters(self) -> dict[str, object]:
        return {
            "control_plane_url": self._control_plane_url,
            "timeout_seconds": self._timeout,
            "fail_open": self._fail_open,
        }

    def _quota_endpoint(self, user_id: str) -> str:
        return f"{self._control_plane_url}/platform/v1/quota/{user_id}"

    def _verdict(self, status_code: int) -> bool:
        """Turn a control plane status code into an allow/deny decision."""
        if status_code == 429:
            return False
        if status_code in (404, 405):
            # No quota endpoint deployed: nothing to enforce.
            return True
        if status_code >= 500:
            return self._fail_open
        return status_code < 400

    def _check(self, user_id: str) -> bool:
        try:
            import httpx

            response = httpx.get(
                self._quota_endpoint(user_id),
                timeout=self._timeout,
                headers={self._quota_header: user_id},
            )
            return self._verdict(response.status_code)
        except Exception:  # noqa: BLE001 - the quota path must never crash a run
            logger.warning("quota check failed for %r", user_id, exc_info=True)
            return self._fail_open

    async def _acheck(self, user_id: str) -> bool:
        try:
            import httpx

            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.get(
                    self._quota_endpoint(user_id),
                    headers={self._quota_header: user_id},
                )
            return self._verdict(response.status_code)
        except Exception:  # noqa: BLE001 - the quota path must never crash a run
            logger.warning("quota check failed for %r", user_id, exc_info=True)
            return self._fail_open

    def _exhausted_response(self) -> ModelCallResult:
        from langchain_core.messages import AIMessage

        return ModelResponse(
            result=[AIMessage(content="The tenant's usage quota has been exhausted. The run was stopped.")],
        )

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelCallResult:
        user_id = resolve_effective_user_id(getattr(request, "runtime", None))
        if user_id and not self._check(user_id):
            logger.warning("tenant %r exceeded its quota; ending the run", user_id)
            return self._exhausted_response()
        return handler(request)

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelCallResult:
        user_id = resolve_effective_user_id(getattr(request, "runtime", None))
        if user_id and not await self._acheck(user_id):
            logger.warning("tenant %r exceeded its quota; ending the run", user_id)
            return self._exhausted_response()
        return await handler(request)

    def before_agent(self, state: AgentState, runtime: Runtime) -> None:
        logger.debug("quota middleware active for user %r", resolve_effective_user_id(runtime))
