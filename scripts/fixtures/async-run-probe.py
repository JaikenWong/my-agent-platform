#!/usr/bin/env python3
"""验证异步运行面：提交 -> worker 领取 -> 完成 -> 渠道回包。

用法：python3 scripts/fixtures/async-run-probe.py [base_url]
"""

import json
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8080"
HEADERS = {"Content-Type": "application/json", "X-Platform-Tenant": "acme", "X-Platform-User": "alice"}


def call(method, path, body=None):
    request = urllib.request.Request(
        BASE + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers=HEADERS,
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            text = response.read().decode()
            return response.status, (json.loads(text) if text else None)
    except urllib.error.HTTPError as exc:
        text = exc.read().decode()
        return exc.code, text


def main() -> int:
    status, run = call("POST", "/platform/v1/agents/channel-agent/runs", {"message": "用一句话介绍你自己"})
    print(f"提交 -> {status} {run}")
    if status != 202:
        return 1

    run_id = run["run_id"]
    for _ in range(60):
        time.sleep(2)
        status, state = call("GET", f"/platform/v1/agents/channel-agent/runs/{run_id}")
        if status != 200:
            print(f"查询失败 -> {status} {state}")
            return 1
        print(f"  {state['status']}")
        if state["status"] in ("succeeded", "failed", "interrupted"):
            print(f"最终 -> {json.dumps(state, ensure_ascii=False)}")
            return 0 if state["status"] == "succeeded" else 2
    print("超时")
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
