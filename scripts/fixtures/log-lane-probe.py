#!/usr/bin/env python3
"""验证日志链路：产生领域事件 -> 采集器 -> Loki -> 查出来。

    python3 scripts/fixtures/log-lane-probe.py
"""

import json
import sys
import time
import urllib.parse
import urllib.request

LOKI = "http://localhost:3100/loki/api/v1/query_range"
PLATFORM = "http://localhost:8080"


def query_loki(logql: str, limit: int = 20) -> list[dict]:
    params = urllib.parse.urlencode({"query": logql, "limit": limit, "direction": "backward"})
    with urllib.request.urlopen(f"{LOKI}?{params}", timeout=20) as response:
        payload = json.loads(response.read().decode())
    lines: list[dict] = []
    for stream in payload.get("data", {}).get("result", []):
        for _, raw in stream.get("values", []):
            try:
                lines.append(json.loads(raw))
            except ValueError:
                lines.append({"msg": raw})
    return lines


def submit_run(message: str = "用一句话介绍你自己") -> str:
    body = json.dumps({"message": message}).encode()
    request = urllib.request.Request(
        f"{PLATFORM}/platform/v1/agents/channel-agent/runs",
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Platform-Tenant": "acme",
            "X-Platform-User": "alice",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode())["run_id"]


def main() -> int:
    print("== 1) 提交一个 run ==")
    run_id = submit_run()
    print("   run:", run_id)

    print("== 2) 等它跑完 ==")
    for _ in range(30):
        time.sleep(2)
        lines = query_loki('{event="run.succeeded"}')
        if any(line.get("run") == run_id for line in lines):
            break
    else:
        print("   超时")
        return 2

    print("== 3) Loki 里的领域事件 ==")
    for line in query_loki('{service="platform-control-plane"} |= "run."')[:8]:
        print(
            f"   {str(line.get('event') or '-'):<16} {str(line.get('msg'))[:40]:<42}"
            f" run={str(line.get('run'))[:8]} trace={str(line.get('trace_id'))[:8]} tenant={line.get('tenant')}"
        )

    print("== 4) 平台的日志接口 ==")
    request = urllib.request.Request(
        f"{PLATFORM}/platform/v1/logs?event=run.succeeded&limit=5",
        headers={"X-Platform-Tenant": "acme", "X-Platform-User": "alice"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        entries = json.loads(response.read().decode())
    print(f"   返回 {len(entries)} 条")
    for entry in entries[:4]:
        print(
            f"   [{entry.get('level')}] {str(entry.get('message'))[:44]:<46}"
            f" event={entry.get('event')} trace={str(entry.get('trace_id'))[:8]}"
        )

    print("== 5) 追踪那一侧仍然独立 ==")
    request = urllib.request.Request(
        f"{PLATFORM}/platform/v1/traces?kind=run&limit=3",
        headers={"X-Platform-Tenant": "acme", "X-Platform-User": "alice"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        traces = json.loads(response.read().decode())
    print(f"   traces 接口返回 {len(traces.get('traces', []))} 条链路（日志库挂掉也不影响它）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
