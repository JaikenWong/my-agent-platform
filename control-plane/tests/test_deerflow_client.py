"""The DeerFlow client talks to the gateway with two different time budgets.

A CRUD call answers in milliseconds; a run waits for the agent to finish,
which is minutes for a real task. Sharing one timeout means the platform
gives up while the gateway is still working -- and then the answer, the
token usage and the call chain are all lost.
"""

from __future__ import annotations

import httpx

from app.deerflow.client import DeerFlowClient


def _client(handler, **kwargs) -> DeerFlowClient:
    # The injected client mirrors what the client builds for itself: the
    # CRUD budget. The run budget travels with the request.
    crud_timeout = kwargs.get("timeout", 30.0)
    return DeerFlowClient.for_owner(
        "http://deerflow.test",
        internal_token="internal-token",
        owner_user_id="platform:acme:alice",
        client=httpx.AsyncClient(
            base_url="http://deerflow.test",
            transport=httpx.MockTransport(handler),
            timeout=crud_timeout,
        ),
        **kwargs,
    )


async def test_a_run_gets_the_run_timeout_and_a_crud_call_keeps_the_short_one() -> None:
    seen: list[float | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        timeout = request.extensions.get("timeout")
        if isinstance(timeout, dict):
            seen.append(timeout.get("read"))
        else:
            seen.append(getattr(timeout, "read", None))
        if request.url.path.endswith("/runs/wait"):
            return httpx.Response(200, json={"status": "completed"})
        return httpx.Response(200, json={"agents": []})

    client = _client(handler, timeout=30.0, run_timeout=600.0)

    await client.run_wait("thread-1", {"input": {"messages": []}})
    await client.list_agents()

    assert seen == [600.0, 30.0]


async def test_the_run_timeout_defaults_to_the_crud_timeout() -> None:
    client = _client(lambda request: httpx.Response(200, json={}), timeout=45.0)

    assert client._run_timeout == 45.0
