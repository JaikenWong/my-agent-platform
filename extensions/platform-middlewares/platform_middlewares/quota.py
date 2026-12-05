"""Cluster-level quota middleware.

DeerFlow's own token_budget caps a single run; request_admission paces a
single process. Neither is a tenant quota across replicas. This middleware
asks the platform control plane for a verdict before each model call and
ends the run cleanly when the tenant is out of budget.

Failing open on a control-plane outage is a deliberate trade-off: a quota
service outage should not take every tenant's agents down. Set
fail_open=False to invert it.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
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
        control_plane_url: str,
        timeout_seconds: float = 3.0,
        fail_open: bool = True,
        quota_header: str = "X-Platform-User",
    ) -> None:
        super().__init__()
        self._control_plane_url = control_plane_url.rstrip("/")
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

    def _check(self, user_id: str) -> bool:
        """Return True when the tenant may proceed."""
        try:
            import httpx

            response = httpx.get(
                self._quota_endpoint(user_id),
                timeout=self._timeout,
                headers={self._quota_header: user_id},
            )
            if response.status_code == 429:
                return False
            if response.status_code >= 500:
                return self._fail_open
            return response.status_code < 400
        except Exception:  # noqa: BLE001 - the quota path must never crash a run
            logger.warning("quota check failed for %r", user_id, exc_info=True)
            return self._fail_open

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelCallResult:
        user_id = resolve_effective_user_id(request.runtime if hasattr(request, "runtime") else None)
        if user_id and not self._check(user_id):
            logger.warning("tenant %r exceeded its quota; ending the run", user_id)
            return self._exhausted_response()
        return handler(request)

    def _exhausted_response(self) -> ModelCallResult:
        from langchain_core.messages import AIMessage

        return ModelResponse(
            result=[AIMessage(content="The tenant's usage quota has been exhausted. The run was stopped.")],
        )

    def before_agent(self, state: AgentState, runtime: Runtime) -> None:
        logger.debug("quota middleware active for user %r", resolve_effective_user_id(runtime))
