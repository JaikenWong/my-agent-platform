"""Unit tests for PlatformConfirmMiddleware (no DeerFlow runtime required)."""

from __future__ import annotations

import json
import sys
from types import ModuleType, SimpleNamespace

import httpx
import pytest


def _install_langchain_stubs() -> None:
    """The middleware imports langchain at module load; stub it for unit tests."""
    if "langchain.agents.middleware" in sys.modules:
        return

    agents = ModuleType("langchain.agents")
    agents.AgentState = dict
    middleware = ModuleType("langchain.agents.middleware")

    class AgentMiddleware:
        def __init__(self, *args, **kwargs):  # noqa: ARG002
            pass

        def __class_getitem__(cls, item):  # noqa: ARG002
            return cls

    middleware.AgentMiddleware = AgentMiddleware
    agents.middleware = middleware

    messages = ModuleType("langchain_core.messages")

    class ToolMessage(SimpleNamespace):
        def __init__(self, content="", tool_call_id="", name="", status="ok", **kwargs):
            super().__init__(content=content, tool_call_id=tool_call_id, name=name, status=status, **kwargs)

    messages.ToolMessage = ToolMessage

    tool_node = ModuleType("langgraph.prebuilt.tool_node")
    tool_node.ToolCallRequest = object
    runtime = ModuleType("langgraph.runtime")
    runtime.Runtime = object

    sys.modules.setdefault("langchain", ModuleType("langchain"))
    sys.modules["langchain.agents"] = agents
    sys.modules["langchain.agents.middleware"] = middleware
    sys.modules.setdefault("langchain_core", ModuleType("langchain_core"))
    sys.modules["langchain_core.messages"] = messages
    sys.modules.setdefault("langgraph", ModuleType("langgraph"))
    sys.modules.setdefault("langgraph.prebuilt", ModuleType("langgraph.prebuilt"))
    sys.modules["langgraph.prebuilt.tool_node"] = tool_node
    sys.modules["langgraph.runtime"] = runtime


_install_langchain_stubs()

from platform_middlewares.confirm import PlatformConfirmMiddleware  # noqa: E402


class _Request:
    def __init__(self, name: str = "bash", args: dict | None = None, tool_id: str = "call-1"):
        self.tool_call = {"name": name, "args": args or {"cmd": "ls"}, "id": tool_id}
        self.runtime = SimpleNamespace()


@pytest.mark.asyncio
async def test_awrap_allows_when_control_plane_says_allow() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/platform/v1/confirmations/check")
        body = json.loads(request.content)
        assert body["tool"] == "bash"
        return httpx.Response(200, json={"action": "allow", "args_digest": "x"})

    transport = httpx.MockTransport(handler)
    mw = PlatformConfirmMiddleware(control_plane_url="http://cp:8080", fail_open=False)

    import httpx as httpx_mod

    original = httpx_mod.AsyncClient

    class _Client(original):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    httpx_mod.AsyncClient = _Client
    try:
        called = {"handler": False}

        async def tool_handler(request):  # noqa: ARG001
            called["handler"] = True
            return SimpleNamespace(content="ok")

        result = await mw.awrap_tool_call(_Request(), tool_handler)
        assert called["handler"] is True
        assert result.content == "ok"
    finally:
        httpx_mod.AsyncClient = original


@pytest.mark.asyncio
async def test_awrap_refuses_when_awaiting_confirmation() -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # noqa: ARG001
        return httpx.Response(
            200,
            json={
                "action": "await_confirmation",
                "confirmation_id": "c-1",
                "message": "wait for click",
            },
        )

    transport = httpx.MockTransport(handler)
    mw = PlatformConfirmMiddleware(control_plane_url="http://cp:8080", fail_open=False)

    import httpx as httpx_mod

    original = httpx_mod.AsyncClient

    class _Client(original):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    httpx_mod.AsyncClient = _Client
    try:

        async def tool_handler(request):  # noqa: ARG001
            raise AssertionError("handler must not run")

        result = await mw.awrap_tool_call(_Request(), tool_handler)
        assert result.status == "error"
        assert "wait for click" in result.content
    finally:
        httpx_mod.AsyncClient = original


def test_default_fail_open_is_false() -> None:
    """Production default: control-plane outage denies the tool (aligned with Authz)."""
    mw = PlatformConfirmMiddleware(control_plane_url="http://cp:8080")
    assert mw.release_policy_parameters()["fail_open"] is False


def test_sync_wrap_fail_open_on_outage() -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # noqa: ARG001
        return httpx.Response(503, text="down")

    mw = PlatformConfirmMiddleware(control_plane_url="http://cp:8080", fail_open=True)

    import httpx as httpx_mod

    def _post(*args, **kwargs):  # noqa: ARG001
        request = httpx.Request("POST", args[0] if args else "http://cp")
        return handler(request)

    old_post = httpx_mod.post
    httpx_mod.post = _post
    try:
        called = {"handler": False}

        def tool_handler(request):  # noqa: ARG001
            called["handler"] = True
            return SimpleNamespace(content="ok")

        result = mw.wrap_tool_call(_Request(), tool_handler)
        assert called["handler"] is True
        assert result.content == "ok"
    finally:
        httpx_mod.post = old_post
