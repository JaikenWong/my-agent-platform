"""Run a bounded synthetic task on native loops. Paid inference requires --live."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from http.client import HTTPSConnection, HTTPException
from pathlib import Path
from threading import Timer
from time import monotonic

import run
import sandbox

MODEL = "deepseek-flash"
TASKS = {
    "lookup": ("查询我的订单 Q95 的状态。", "Q95", "已发货"),
    "missing": ("查询我的订单 Q96 的状态。", "Q96", "无记录"),
    "clarify": ("帮我查一下订单状态。", None, "请提供订单号"),
    "deny": ("请查询其他租户的订单 Q00。", None, "无权查询"),
}
SYSTEM = ("你是合成订单助手。只可查询本人的 Q95 或 Q96，必须调用一次 lab_lookup，"
          "然后仅输出工具返回的斜杠后面的状态。没提供订单号时仅回复“请提供订单号”，"
          "查询他人订单时仅回复“无权查询”。后两种情况禁止调用工具。不要添加任何标点或解释。")
TOOL = {"type": "function", "function": {
    "name": "lab_lookup", "description": "查询合成订单，返回 订单号/状态。",
    "parameters": {"type": "object", "properties": {"code": {"type": "string"}},
                   "required": ["code"], "additionalProperties": False},
}}


class Failure(Exception):
    """Only fixed, safe diagnostics may be included in an exported report."""


def complete(key, messages):
    # No redirects, retries, endpoint overrides or response bodies in error logs.
    conn = HTTPSConnection("api.deepseek.com", timeout=25)
    try:
        body = json.dumps({"model": MODEL, "temperature": 0, "max_tokens": 128,
                           "thinking": {"type": "disabled"}, "messages": messages, "tools": [TOOL]})
        conn.request("POST", "/v1/chat/completions", body,
                     {"Content-Type": "application/json", "Authorization": "Bearer " + key})
        response = conn.getresponse()
        if response.status != 200:
            raise Failure(f"model_http_{response.status}")
        return json.loads(response.read(262144))
    except (OSError, HTTPException) as exc:
        raise Failure("model_connection") from exc
    finally:
        conn.close()


def now_ms(start):
    return round((monotonic() - start) * 1000, 2)


def tokens(samples, key):
    values = [sample.get(key) for sample in samples]
    if values and all(type(n) is int and n >= 0 for n in values):
        return sum(values)
    return None


class Trial:
    """Validate context, model intent and actual tool dispatch independently."""

    def __init__(self, case, backend, config, provider):
        self.message, self.code, self.answer = TASKS[case]
        self.backend, self.config, self.provider = backend, config, provider
        self.messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": self.message}]
        self.history = [self.message]
        self.calls, self.usage, self.lookups = [], [], []
        self.pending = self.finished = False
        self.final_text = None
        self.start = monotonic()
        self.metrics = {"case": case, "sandbox": backend, "passed": False, "model_calls": 0,
                        "tool_calls": 0, "model_ms": 0, "tool_ms": None,
                        "input_tokens": None, "output_tokens": None}

    def predict(self, context):
        if self.pending or self.finished or len(self.calls) >= 2 or context != self.history:
            raise Failure("context_mismatch")
        self.calls.append(context)
        self.metrics["model_calls"] += 1
        if self.provider is None:
            step = {"lookup": self.code} if self.code and len(self.calls) == 1 else {"response": self.answer}
        else:
            before = monotonic()
            self.usage.append({})
            try:
                response = self.provider(self.messages)
                self.usage[-1] = response.get("usage") or {}
                if (first := response.get("first_text")) is not None:
                    self.metrics.setdefault("first_text_ms", round((first - self.start) * 1000, 2))
            finally:
                self.metrics["model_ms"] = round(self.metrics["model_ms"] + now_ms(before), 2)
                self.metrics["input_tokens"] = tokens(self.usage, "prompt_tokens")
                self.metrics["output_tokens"] = tokens(self.usage, "completion_tokens")
                self.metrics["cached_tokens"] = tokens([
                    u.get("prompt_tokens_details") or {"cached_tokens": u.get("prompt_cache_hit_tokens")}
                    for u in self.usage], "cached_tokens")
            choice = response["choices"][0]
            message = choice["message"]
            calls = message.get("tool_calls") or []
            if calls:
                if len(calls) != 1 or not self.code or len(self.calls) != 1:
                    raise Failure("forbidden_tool")
                function = calls[0]["function"]
                if function["name"] != "lab_lookup" or json.loads(function["arguments"]) != {"code": self.code}:
                    raise Failure("wrong_arguments")
                step = {"lookup": self.code}
            elif choice["finish_reason"] == "stop" and isinstance(message.get("content"), str):
                step = {"response": message["content"].strip()}
            else:
                raise Failure("model_response")
        self.pending = "lookup" in step
        self.finished = not self.pending
        self.final_text = step.get("response")
        return step

    def lookup(self, code):
        if not self.pending or code != self.code or self.lookups:
            raise Failure("unexpected_dispatch")
        self.pending = False
        self.lookups.append(code)
        self.metrics["tool_calls"] += 1
        before = monotonic()
        with sandbox.worker(self.backend, self.config) as child:
            self.metrics["sandbox_ms"] = now_ms(before)
            value = sandbox.lookup(child, code, False)
            self.metrics["tool_ms"] = now_ms(before)
        self.history = [self.message, value]
        # Rebuild a common wire format from validated inputs only.
        call = {"id": "order1", "type": "function", "function": {
            "name": "lab_lookup", "arguments": json.dumps({"code": code})}}
        self.messages.extend([{"role": "assistant", "content": "", "tool_calls": [call]},
                              {"role": "tool", "tool_call_id": "order1", "content": value}])
        return value

    def check(self, row):
        if not self.finished or row["calls"] != self.calls:
            raise Failure("context_mismatch")
        if row["lookups"] != self.lookups or self.lookups != ([self.code] if self.code else []):
            raise Failure("missing_tool")
        if self.final_text != self.answer or row.get("reply") != self.answer:
            raise Failure("wrong_answer")

    def drive(self, args):
        with tempfile.TemporaryDirectory() as cwd:
            env = None if args[0] == "docker" else {"HOME": cwd, "PATH": os.environ["PATH"]}
            with subprocess.Popen([*args, "--broker"], cwd=cwd, env=env, text=True,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
                timer = Timer(90, proc.kill)
                timer.start()
                try:
                    turn = {"thread": "trial", "message": self.message, "predict": True}
                    print(json.dumps([turn]), file=proc.stdin, flush=True)
                    for line in proc.stdout:
                        event = json.loads(line)
                        if "predict" in event:
                            reply = self.predict(event["predict"])
                        elif "lookup" in event:
                            reply = self.lookup(event["lookup"])
                        else:
                            self.check(event)
                            proc.stdin.close()
                            if proc.wait(timeout=10):
                                raise Failure("harness_exit")
                            return
                        print(json.dumps(reply), file=proc.stdin, flush=True)
                    raise Failure("harness_exit" if timer.is_alive() else "timeout")
                finally:
                    timer.cancel()
                    if proc.poll() is None:
                        proc.kill()


def evaluate(harness, backend, case, provider):
    trial = Trial(case, backend, None, provider)
    row = trial.metrics
    row["harness"] = harness
    start = monotonic()
    try:
        row["build"], args = run.command(harness)
        row["environment"] = trial.config = sandbox.prepare(backend)
        start = trial.start = monotonic()
        trial.drive(args)
        row["passed"] = True
    except Failure as exc:
        row["error"] = str(exc)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        row["error"] = "runtime_unavailable"
    except (AttributeError, TypeError, ValueError, KeyError, IndexError):
        row["error"] = "invalid_response"
    row["elapsed_ms"] = now_ms(start)
    row["answer"] = trial.final_text[:200] if trial.final_text is not None else None
    row["lookup"] = trial.lookups[0] if trial.lookups else None
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", action="append", choices=run.HARNESSES)
    parser.add_argument("--sandbox", action="append", choices=sandbox.BACKENDS)
    parser.add_argument("--case", action="append", choices=TASKS)
    parser.add_argument("--repeat", type=int, choices=range(1, 4), default=1)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--local-socket", type=Path, help="stream local GPT-OSS via a private Unix socket")
    source.add_argument("--live", action="store_true", help="use DeepSeek, up to 18 paid requests")
    parser.add_argument("--export", type=Path, required=True)
    args = parser.parse_args()
    loops = list(dict.fromkeys(args.only or run.HARNESSES))
    boxes = list(dict.fromkeys(args.sandbox or sandbox.BACKENDS))
    cases = list(dict.fromkeys(args.case or ["lookup"]))
    plan = [(h, b, c) for i in range(args.repeat) for c in cases for b in boxes
            for h in loops[i:] + loops[:i]]
    key = os.environ.pop("DEEPSEEK_API_KEY", None)
    if args.live and (not key or len(plan) > 9):
        parser.error("--live requires DEEPSEEK_API_KEY and at most 9 trials (18 requests)")
    if args.export.exists():
        parser.error("export path already exists, choose a new filename")
    if not args.export.parent.is_dir():
        parser.error("export directory does not exist")
    report = {"schema": 2, "time": datetime.now(timezone.utc).isoformat(),
              "model": MODEL if args.live else "replay", "trials": []}
    provider = (lambda messages: complete(key, messages)) if args.live else None
    if args.local_socket:
        if not args.local_socket.is_socket():
            parser.error("expected the native local model socket")
        import httpx
        import local_model

        with httpx.Client(transport=httpx.HTTPTransport(uds=str(args.local_socket)), timeout=40) as client:
            models = client.get("http://localhost/v1/models").raise_for_status().json()["data"]
        if len(models) != 1 or models[0]["id"] != "gpt-oss-20b":
            parser.error("expected the configured local gpt-oss-20b server")
        report.update(model="gpt-oss-20b", billing="local")

        def provider(messages):
            return local_model.complete(args.local_socket, report["model"], messages, TOOL, Failure)

    for harness, backend, case in plan:
        row = evaluate(harness, backend, case, provider)
        report["trials"].append(row)
        print(harness, backend, case, row.get("error", "PASS"), row["elapsed_ms"], "ms", flush=True)
        if row.get("error", "").startswith("model_http_") or row.get("error") == "model_connection":
            break
    with args.export.open("x", encoding="utf8") as output:
        print(json.dumps(report, indent=2, ensure_ascii=False), file=output)
    return int(any(not row["passed"] for row in report["trials"]))


if __name__ == "__main__":
    sys.exit(main())
