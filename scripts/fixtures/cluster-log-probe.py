#!/usr/bin/env python3
"""查集群里的日志库（Loki），看采集器有没有把日志送进去。

    python3 scripts/fixtures/cluster-log-probe.py
"""

import json
import sys
import urllib.parse
import urllib.request

LOKI = "http://127.0.0.1:3101/loki/api/v1/query_range"


def query(logql: str, limit: int = 5) -> list[dict]:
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


def main() -> int:
    for label, logql in (
        ("全部", '{service="platform-control-plane"}'),
        ("领域事件", '{service="platform-control-plane"} |= "run."'),
    ):
        lines = query(logql)
        print(f"== {label}（{logql}）：{len(lines)} 行 ==")
        for line in lines[:5]:
            print(
                f"   {str(line.get('event') or '-'):<16} {str(line.get('msg'))[:46]:<48}"
                f" level={line.get('level')} trace={str(line.get('trace_id'))[:8]}"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
