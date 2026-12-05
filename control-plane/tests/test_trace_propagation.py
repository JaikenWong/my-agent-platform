"""The platform trace id reaches DeerFlow, so both sides share one chain."""

from __future__ import annotations

import httpx

from app.deerflow.client import DeerFlowClient


def _client(seen: list[httpx.Request]) -> DeerFlowClient:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"models": []})

    return DeerFlowClient(
        "http://deerflow.test",
        internal_token="token",
        owner_user_id="owner",
        trace_id="trace-123",
        client=httpx.AsyncClient(
            base_url="http://deerflow.test",
            transport=httpx.MockTransport(handler),
        ),
    )


async def test_the_trace_id_is_sent_to_deerflow() -> None:
    seen: list[httpx.Request] = []
    client = _client(seen)
    await client.list_models()
    assert seen[0].headers["X-Trace-Id"] == "trace-123"
    assert seen[0].headers["X-DeerFlow-Owner-User-Id"] == "owner"
    await client.aclose()


async def test_no_trace_id_means_no_header() -> None:
    seen: list[httpx.Request] = []
    client = _client(seen)
    client.trace_id = None
    await client.list_models()
    assert "X-Trace-Id" not in seen[0].headers
    await client.aclose()
