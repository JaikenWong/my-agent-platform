"""Exercise the actual DSH/Pi loops without a provider, database or API key."""

import asyncio
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/harness-lab"))
import run
import sandbox
from provider import Turn


async def check(client, harness, backend, root, config):
    turn = Turn(
        {"model": "offline", "harness": harness, "sandbox": backend},
        [{"role": "system", "content": "Count"}, {"role": "user", "content": "一\nA"}],
        config=config,
        root=root,
        client=client,
    )
    out = await turn.execute()
    tools = int(backend != "disabled")
    steps = out.pop("steps")
    duration = out.pop("duration_ms")
    assert [s["kind"] for s in steps] == (["model", "tool", "model"] if tools else ["model"])
    assert all(s["status"] == "ok" and 0 <= s["offset_ms"] <= duration for s in steps)
    assert all(s["input"] == 11 and s["output"] == 3 for s in steps if s["kind"] == "model")
    assert out == {
        "reply": "done",
        "calls": 1 + tools,
        "tools": tools,
        "usage": [11 * (1 + tools), 3 * (1 + tools)],
    }, out
    print(harness, backend, "PASS")


def chat(request):
    body = json.loads(request.content)
    messages = body["messages"]
    assert messages[0]["content"] == "Count"
    if "tools" in body:
        assert [tool["function"]["name"] for tool in body["tools"]] == ["text_stats"]
        call = {
            "type": "function",
            "id": "stats",
            "function": {"name": "text_stats", "arguments": "{}"},
        }
        message, reason = {"tool_calls": [call]}, "tool_calls"
    else:
        if messages[-1]["role"] == "tool":
            assert messages[-1]["tool_call_id"] == "stats"
            assert json.loads(messages[-1]["content"]) == {
                "characters": 3,
                "lines": 2,
                "utf8_bytes": 5,
            }
        message, reason = {"content": "done"}, "stop"
    return httpx.Response(
        200,
        json={
            "choices": [{"message": message, "finish_reason": reason}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 3},
        },
    )


async def main():
    async with httpx.AsyncClient(
        base_url="https://offline.invalid", transport=httpx.MockTransport(chat)
    ) as client:
        for harness in ("dsh", "pi"):
            _, command = run.command(harness)
            for backend in ("disabled", *sys.argv[1:]):
                if backend not in ("disabled", "seatbelt", "docker"):
                    raise SystemExit("Expected seatbelt or docker")
                config = None if backend == "disabled" else sandbox.prepare(backend)
                await check(client, harness, backend, command[-1], config)


if __name__ == "__main__":
    asyncio.run(main())
