"""Cluster-level quota middleware.

DeerFlow's own token_budget caps a single run; request_admission paces a
single process. Neither is a tenant quota across replicas. The tenant budget
lives in the platform control plane (ADR-0009) and works in two lines:

1. **Admission** -- a run reserves its cap in the control plane's database
   before it is queued. That check is the hard one and it fails *closed*:
   no reservation, no run. It does not run in this middleware.
2. **This middleware** -- before each model call of an admitted run it asks
   the control plane whether the tenant's *confirmed* consumption has used
   the budget up, and ends the run cleanly when it has. The reason the
   control plane gives (who refused, how much was charged) is passed on.

When the control plane cannot be reached the answer depends on
``fail_open``. The default is ``True``: the run holds a reservation made
while the control plane was up, so letting an admitted run finish is bounded
and a quota outage does not take every tenant's agents down mid-task. Set
``fail_open=False`` to stop the run instead; either way the message says that
the control plane was unreachable and which policy decided.

Both the sync and the async hooks are implemented. The gateway drives the
agent asynchronously, so a middleware that only defines the sync hook fails
the run.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelCallResult, ModelRequest, ModelResponse
from langgraph.runtime import Runtime

from platform_middlewares._context import resolve_effective_user_id

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Verdict:
    """What the quota check decided, and why in words a person can read."""

    allowed: bool
    reason: str = ""


class PlatformQuotaMiddleware(AgentMiddleware[AgentState]):
    """Refuse model calls once the tenant has consumed its budget."""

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

    def _unreachable(self, why: str) -> Verdict:
        """The control plane gave no usable answer: apply the configured policy."""
        policy = "fail_open: the run continues" if self._fail_open else "fail_closed: the run is stopped"
        return Verdict(
            allowed=self._fail_open,
            reason=(
                f"the platform quota service could not be reached ({why}); "
                f"policy {policy}. An admitted run holds a reservation made while the control plane was up"
            ),
        )

    def _verdict(self, status_code: int, body: Any = None) -> Verdict:
        """Turn a control plane answer into an allow/deny decision."""
        if status_code == 429:
            reason = ""
            if isinstance(body, dict):
                reason = str(body.get("reason") or "")
            return Verdict(
                allowed=False,
                reason=reason or "the platform quota refused the call: the tenant's token budget is used up",
            )
        if status_code in (404, 405):
            # No quota endpoint deployed: nothing to enforce.
            return Verdict(allowed=True)
        if status_code >= 500:
            return self._unreachable(f"the control plane answered {status_code}")
        if status_code >= 400:
            return Verdict(allowed=False, reason=f"the platform quota service answered {status_code}")
        if isinstance(body, dict) and body.get("allowed") is False:
            return Verdict(allowed=False, reason=str(body.get("reason") or "the tenant's token budget is used up"))
        return Verdict(allowed=True)

    @staticmethod
    def _json(response: Any) -> Any:
        try:
            return response.json()
        except Exception:  # noqa: BLE001 - the body is only used to explain a denial
            return None

    def _check(self, user_id: str) -> Verdict:
        try:
            import httpx

            response = httpx.get(
                self._quota_endpoint(user_id),
                timeout=self._timeout,
                headers={self._quota_header: user_id},
            )
            return self._verdict(response.status_code, self._json(response))
        except Exception as exc:  # noqa: BLE001 - the quota path must never crash a run
            logger.warning("quota check failed for %r", user_id, exc_info=True)
            return self._unreachable(type(exc).__name__)

    async def _acheck(self, user_id: str) -> Verdict:
        try:
            import httpx

            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.get(
                    self._quota_endpoint(user_id),
                    headers={self._quota_header: user_id},
                )
            return self._verdict(response.status_code, self._json(response))
        except Exception as exc:  # noqa: BLE001 - the quota path must never crash a run
            logger.warning("quota check failed for %r", user_id, exc_info=True)
            return self._unreachable(type(exc).__name__)

    def _exhausted_response(self, verdict: Verdict) -> ModelCallResult:
        from langchain_core.messages import AIMessage

        reason = verdict.reason or "the tenant's token budget is used up"
        return ModelResponse(
            result=[AIMessage(content=f"The run was stopped by the platform quota: {reason}")],
        )

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelCallResult:
        user_id = resolve_effective_user_id(getattr(request, "runtime", None))
        if user_id:
            verdict = self._check(user_id)
            if not verdict.allowed:
                logger.warning("quota refused the model call of %r: %s", user_id, verdict.reason)
                return self._exhausted_response(verdict)
            if verdict.reason:
                logger.warning("quota check for %r let the call through: %s", user_id, verdict.reason)
        return handler(request)

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelCallResult:
        user_id = resolve_effective_user_id(getattr(request, "runtime", None))
        if user_id:
            verdict = await self._acheck(user_id)
            if not verdict.allowed:
                logger.warning("quota refused the model call of %r: %s", user_id, verdict.reason)
                return self._exhausted_response(verdict)
            if verdict.reason:
                logger.warning("quota check for %r let the call through: %s", user_id, verdict.reason)
        return await handler(request)

    def before_agent(self, state: AgentState, runtime: Runtime) -> None:
        logger.debug("quota middleware active for user %r", resolve_effective_user_id(runtime))
