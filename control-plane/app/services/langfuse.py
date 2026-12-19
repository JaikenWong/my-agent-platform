"""Read selected fields from Langfuse's events-only observations API."""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import datetime

import httpx
from fastapi import HTTPException


@asynccontextmanager
async def client():
    base, public, secret = (os.getenv("PLATFORM_LANGFUSE_" + key) for key in ("BASE_URL", "PUBLIC_KEY", "SECRET_KEY"))
    if not (base and public and secret):
        raise HTTPException(503, "控制面未配置 Langfuse 地址或项目凭据，请联系管理员。")
    async with httpx.AsyncClient(
        base_url=base.rstrip("/") + "/api/public/", auth=(public, secret), trust_env=False, timeout=6
    ) as http:
        try:
            async with asyncio.timeout(14):
                yield http
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            if code in (401, 403):
                raise HTTPException(502, "Langfuse 拒绝项目凭据，请核对项目密钥。") from None
            raise HTTPException(502, f"Langfuse v2 观测接口返回 HTTP {code}，请检查服务版本和限流。") from None
        except (httpx.HTTPError, TimeoutError):
            raise HTTPException(503, "控制面暂时无法连接 Langfuse，请检查网络或稍后刷新。") from None
        except (KeyError, ValueError, TypeError, AttributeError):
            raise HTTPException(502, "Langfuse 返回的观测数据格式异常。") from None


async def observations(http, **filters):
    fields = "core,basic,metadata,model,usage"
    response = await http.get("v2/observations", params={"fields": fields, "limit": 100, **filters})
    response.raise_for_status()
    data = response.json()["data"]
    if not isinstance(data, list):
        raise ValueError
    return data[:100]


def belongs(row, record, owner):
    return bool(
        record.thread_id
        and record.trace_id
        and owner
        and row.get("id")
        and row.get("traceId")
        and row.get("isRootObservation") is True
        and not row.get("parentObservationId")
        and row.get("sessionId") == record.thread_id
        and row.get("userId") == owner
        and (row.get("metadata") or {}).get("deerflow_trace_id") == record.trace_id
    )


def span(row, depth):
    start, end = row.get("startTime"), row.get("endTime")
    ms = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() * 1000 if start and end else None
    # Langfuse's flattened counters already include cache reads and reasoning.
    usage = row.get("usageDetails") or {}

    def count(name):
        value = row.get(name + "Usage")
        return int(value if value is not None else usage.get(name) or 0)

    return {
        "name": str(row.get("name") or row["type"])[:120],
        "kind": row["type"],
        "depth": depth,
        "model": str(row.get("model") or "")[:120],
        "error": row.get("level") == "ERROR",
        "started_at": start,
        "duration_ms": max(0, round(ms)) if ms is not None else None,
        "input": count("input"),
        "output": count("output"),
        "tokens": count("total") or count("input") + count("output"),
    }


async def tree(http, root, record, owner):
    rows = await observations(http, traceId=root["traceId"])
    children = {}
    for row in rows:
        if (
            row.get("traceId") == root["traceId"]
            and (row.get("metadata") or {}).get("deerflow_trace_id") == record.trace_id
            and row.get("userId") in (None, "", owner)
            and row.get("sessionId") in (None, "", record.thread_id)
            and row.get("parentObservationId")
            and not row.get("isRootObservation")
        ):
            children.setdefault(row["parentObservationId"], []).append(row)
    # Refuse orphaned subtrees even if Langfuse returns a matching trace ID.
    result, seen = [], set()

    def visit(row, depth):
        if row["id"] in seen:
            return
        seen.add(row["id"])
        result.append(span(row, depth))
        for child in sorted(children.get(row["id"], []), key=lambda item: item.get("startTime") or ""):
            visit(child, depth + 1)

    visit(root, 0)
    return {"trace_id": root["traceId"], "spans": result, "partial": len(rows) >= 100 or len(seen) != len(rows)}
