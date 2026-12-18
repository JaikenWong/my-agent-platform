"""PlatformQuotaMiddleware: the verdict, the reason, and the outage policy."""

from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace

import httpx
import pytest


def _install_stubs() -> None:
    """The middleware imports langchain at module load; stub what is missing."""
    agents = sys.modules.get("langchain.agents") or ModuleType("langchain.agents")
    agents.AgentState = getattr(agents, "AgentState", dict)
    middleware = sys.modules.get("langchain.agents.middleware") or ModuleType("langchain.agents.middleware")
    if not hasattr(middleware, "AgentMiddleware"):

        class AgentMiddleware:
            def __init__(self, *args, **kwargs):  # noqa: ARG002
                pass

            def __class_getitem__(cls, item):  # noqa: ARG002
                return cls

        middleware.AgentMiddleware = AgentMiddleware
    agents.middleware = middleware

    types_module = ModuleType("langchain.agents.middleware.types")
    types_module.ModelCallResult = object
    types_module.ModelRequest = object

    class ModelResponse(SimpleNamespace):
        pass

    types_module.ModelResponse = ModelResponse

    messages = sys.modules.get("langchain_core.messages") or ModuleType("langchain_core.messages")

    class AIMessage(SimpleNamespace):
        pass

    messages.AIMessage = AIMessage

    runtime = sys.modules.get("langgraph.runtime") or ModuleType("langgraph.runtime")
    runtime.Runtime = getattr(runtime, "Runtime", object)

    sys.modules.setdefault("langchain", ModuleType("langchain"))
    sys.modules["langchain.agents"] = agents
    sys.modules["langchain.agents.middleware"] = middleware
    sys.modules["langchain.agents.middleware.types"] = types_module
    sys.modules.setdefault("langchain_core", ModuleType("langchain_core"))
    sys.modules["langchain_core.messages"] = messages
    sys.modules.setdefault("langgraph", ModuleType("langgraph"))
    sys.modules["langgraph.runtime"] = runtime


_install_stubs()

from platform_middlewares.quota import PlatformQuotaMiddleware  # noqa: E402


def _middleware(**kwargs) -> PlatformQuotaMiddleware:
    return PlatformQuotaMiddleware(control_plane_url="http://cp:8080", **kwargs)


def test_a_429_carries_the_control_plane_reason_to_the_message() -> None:
    reason = "the tenant has consumed its token budget (charged 1000 of 1000 in the last 24h)"

    verdict = _middleware()._verdict(429, {"allowed": False, "reason": reason})

    assert verdict.allowed is False
    assert verdict.reason == reason
    response = _middleware()._exhausted_response(verdict)
    assert reason in response.result[0].content
    assert "platform quota" in response.result[0].content


def test_a_200_with_allowed_false_is_still_a_denial() -> None:
    """The endpoint used to answer 200 with allowed=false and the middleware ignored it."""
    verdict = _middleware()._verdict(200, {"allowed": False})

    assert verdict.allowed is False


def test_a_healthy_answer_allows_the_call() -> None:
    assert _middleware()._verdict(200, {"allowed": True, "available": 5}).allowed is True


def test_no_quota_endpoint_means_nothing_to_enforce() -> None:
    assert _middleware()._verdict(404).allowed is True


def test_default_fail_open_is_false() -> None:
    """Production default: an unreachable control plane stops in-flight model calls."""
    assert _middleware().release_policy_parameters()["fail_open"] is False


@pytest.mark.parametrize("fail_open", [True, False])
def test_an_outage_follows_the_configured_policy_and_says_so(fail_open: bool) -> None:
    verdict = _middleware(fail_open=fail_open)._verdict(503)

    assert verdict.allowed is fail_open
    assert "could not be reached" in verdict.reason
    assert ("fail_open" if fail_open else "fail_closed") in verdict.reason


@pytest.mark.asyncio
async def test_an_unreachable_control_plane_is_reported_with_the_policy() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    original = httpx.AsyncClient

    class _Client(original):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(refuse)
            super().__init__(*args, **kwargs)

    httpx.AsyncClient = _Client
    try:
        closed = await _middleware(fail_open=False)._acheck("user-1")
        open_ = await _middleware(fail_open=True)._acheck("user-1")
    finally:
        httpx.AsyncClient = original

    assert closed.allowed is False and "ConnectError" in closed.reason
    assert open_.allowed is True and "fail_open" in open_.reason


@pytest.mark.asyncio
async def test_a_refused_model_call_does_not_reach_the_model() -> None:
    def deny(request: httpx.Request) -> httpx.Response:  # noqa: ARG001
        return httpx.Response(429, json={"allowed": False, "reason": "budget used up"})

    original = httpx.AsyncClient

    class _Client(original):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(deny)
            super().__init__(*args, **kwargs)

    httpx.AsyncClient = _Client
    called = {"model": False}

    async def handler(request):  # noqa: ARG001
        called["model"] = True

    import platform_middlewares.quota as quota_module

    original_resolve = quota_module.resolve_effective_user_id
    quota_module.resolve_effective_user_id = lambda runtime: "user-1"  # noqa: ARG005
    try:
        result = await _middleware().awrap_model_call(SimpleNamespace(runtime=None), handler)
    finally:
        httpx.AsyncClient = original
        quota_module.resolve_effective_user_id = original_resolve

    assert called["model"] is False
    assert "budget used up" in result.result[0].content
