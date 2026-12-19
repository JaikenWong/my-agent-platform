"""Bounded OpenAI-compatible chat broker for the two native loops."""

import asyncio
import json
import os
import tempfile
import time
from pathlib import Path

import httpx
import sandbox

TOOL = {
    "type": "function",
    "function": {
        "name": "text_stats",
        "description": "Count characters, lines and UTF-8 bytes in the latest user message.",
        "parameters": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
}


class Refused(Exception):
    """Only fixed messages may be returned to the platform."""


def stats(backend, config, message):
    if backend not in ("docker", "seatbelt"):
        raise Refused("未授权工具执行环境。")
    with sandbox.worker(backend, config, text_stats=True) as child:
        child.stdin.write(json.dumps(message).encode() + b"\n")
        child.stdin.flush()
        child.wait(timeout=12)
        result = json.loads(child.stdout.readline())
        return json.dumps(result, separators=(",", ":"))


class Turn:
    def __init__(self, target, messages, *, config, root, client):
        self.target = target
        self.messages = list(messages)
        self.message = messages[-1]["content"]
        self.config = config
        self.root = root
        self.client = client
        self.enabled = target["sandbox"] != "disabled"
        self.pending = self.output = self.answer = None
        self.metrics = {"calls": 0, "tools": 0, "usage": [0, 0], "steps": []}

    async def measure(self, kind, invoke, *args):
        start = time.monotonic()
        step = {"kind": kind, "offset_ms": round((start - self.start) * 1000), "status": "error"}
        self.metrics["steps"].append(step)
        try:
            result = await invoke(*args)
            if kind == "model" and self.metrics["usage"] is not None:
                step.update(input=result["input"], output=result["output"])
            step["status"] = "ok"
            return result
        finally:
            step["duration_ms"] = round((time.monotonic() - start) * 1000)

    async def predict(self, event):
        if (
            self.pending
            or self.answer
            or self.metrics["calls"] >= 2
            or event.get("result") != self.output
        ):
            raise Refused("框架未按约定回传工具结果，已停止调用。")
        request = {
            "model": self.target["model"],
            "messages": self.messages,
            "max_tokens": 2048,
        }
        if self.enabled and not self.output:
            request["tools"] = [TOOL]
        self.metrics["calls"] += 1
        usage = self.metrics["usage"]
        self.metrics["usage"] = None
        response = await self.client.post("chat/completions", json=request)
        if response.status_code != 200:
            raise Refused(
                f"模型服务返回 HTTP {response.status_code}，请检查执行机上的模型配置。"
            )
        data = response.json()
        count = data.get("usage") or {}
        inputs, outputs = count.get("prompt_tokens"), count.get("completion_tokens")
        if usage is not None and all(
            type(n) is int and 0 <= n <= 10**8 for n in (inputs, outputs)
        ):
            self.metrics["usage"] = [usage[0] + inputs, usage[1] + outputs]
        step = {"input": inputs or 0, "output": outputs or 0}
        choice = data["choices"][0]
        message = choice["message"]
        calls = message.get("tool_calls") or []
        if calls:
            if not self.enabled or self.output or len(calls) != 1:
                raise Refused("拒绝未授权或重复的工具请求。")
            call = calls[0]
            function = call["function"]
            if (
                call["type"] != "function"
                or function["name"] != "text_stats"
                or json.loads(function["arguments"]) != {}
                or not isinstance(call["id"], str)
            ):
                raise Refused("只允许无参数的 text_stats 工具。")
            self.pending = call
            return {**step, "tool": True}
        self.answer = message.get("content")
        if (
            choice["finish_reason"] != "stop"
            or not isinstance(self.answer, str)
            or not self.answer.strip()
        ):
            raise Refused("模型未返回完整文本。")
        return {**step, "text": self.answer}

    async def tool(self):
        if not self.pending or self.metrics["tools"]:
            raise Refused("未授权的工具执行请求。")
        self.metrics["tools"] += 1
        self.output = await asyncio.to_thread(
            stats, self.target["sandbox"], self.config, self.message
        )
        self.messages.extend(
            [
                {"role": "assistant", "content": "", "tool_calls": [self.pending]},
                {
                    "role": "tool",
                    "tool_call_id": self.pending["id"],
                    "content": self.output,
                },
            ]
        )
        self.pending = None
        return self.output

    async def drive(self):
        with tempfile.TemporaryDirectory() as cwd:
            proc = await asyncio.create_subprocess_exec(
                "node",
                str(Path(__file__).with_name("loop.mjs")),
                self.target["harness"],
                str(self.root),
                env={"PATH": os.environ["PATH"], "HOME": cwd},
                cwd=cwd,
                limit=1024 * 1024,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                payload = {
                    "message": self.message,
                    "model": self.target["model"],
                    "enabled": self.enabled,
                }
                while True:
                    proc.stdin.write(json.dumps(payload).encode() + b"\n")
                    await proc.stdin.drain()
                    event = json.loads(await proc.stdout.readline())
                    if event["kind"] == "model":
                        payload = await self.measure("model", self.predict, event)
                    elif event["kind"] == "tool":
                        payload = await self.measure("tool", self.tool)
                    elif (
                        event["kind"] == "done"
                        and self.answer
                        and event.get("reply") == self.answer
                    ):
                        proc.stdin.close()
                        if await proc.wait():
                            raise Refused("执行框架异常退出。")
                        return self.answer
                    else:
                        raise Refused("执行框架返回了不匹配的结果。")
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()

    async def execute(self):
        self.start = time.monotonic()
        try:
            self.metrics["reply"] = await asyncio.wait_for(self.drive(), timeout=75)
        except Refused as exc:
            self.metrics["error"] = str(exc)
        except (TimeoutError, httpx.TimeoutException):
            self.metrics["error"] = "执行超时，未重试。"
        except httpx.HTTPError:
            self.metrics["error"] = "无法连接模型服务。"
        except Exception:
            self.metrics["error"] = "执行框架、模型响应或工具环境异常。请检查运行依赖。"
        self.metrics["duration_ms"] = round((time.monotonic() - self.start) * 1000)
        return self.metrics
