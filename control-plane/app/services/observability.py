"""Aggregates over the recorded call chain.

Everything here is derived from the persisted spans and the usage records,
so the numbers survive a restart and agree across replicas: no counter
lives in memory only. The aggregation itself is a pure function over the
spans, which keeps it testable without a database.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import PlatformRun, TraceRecord, UsageRecord

ERROR_STATUSES = ("error", "failed", "cancelled", "interrupted")


def _is_error(status: str | None) -> bool:
    return (status or "").lower() in ERROR_STATUSES


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = fraction * (len(ordered) - 1)
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    weight = position - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def summarise_traces(spans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group spans into traces and compute one aggregate per trace."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for span in spans:
        grouped.setdefault(span["trace_id"], []).append(span)

    traces: list[dict[str, Any]] = []
    for trace_id, group in grouped.items():
        group = sorted(group, key=lambda item: item.get("started_at") or "")
        kinds: dict[str, int] = {}
        errors = 0
        agent_name = None
        run_status = None
        duration_ms = None
        tokens = {"input": 0, "output": 0, "total": 0}
        started = None
        ended = None

        for span in group:
            kind = span.get("kind") or "api"
            kinds[kind] = kinds.get(kind, 0) + 1
            if _is_error(span.get("status")):
                errors += 1
            if span.get("agent_name") and not agent_name:
                agent_name = span["agent_name"]
            span_duration = span.get("duration_ms")
            if span_duration is not None:
                duration_ms = max(duration_ms or 0, int(span_duration))
            stamp = span.get("started_at")
            if stamp:
                started = min(started or stamp, stamp)
                ended = max(ended or stamp, stamp)
            if kind == "run":
                run_status = span.get("status")
                detail = span.get("detail") or {}
                tokens["input"] = int(detail.get("total_input_tokens") or 0)
                tokens["output"] = int(detail.get("total_output_tokens") or 0)
                tokens["total"] = int(detail.get("total_tokens") or 0)

        traces.append(
            {
                "trace_id": trace_id,
                "agent_name": agent_name,
                "span_count": len(group),
                "kinds": kinds,
                "error_count": errors,
                "run_status": run_status,
                "duration_ms": duration_ms,
                "started_at": started,
                "tokens": tokens,
                "spans": group,
            }
        )

    traces.sort(key=lambda item: item.get("started_at") or "", reverse=True)
    return traces


def overview(traces: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute the headline numbers of a tenant's call chain."""
    runs = [trace for trace in traces if trace.get("run_status")]
    durations = [float(trace["duration_ms"]) for trace in traces if trace.get("duration_ms")]
    tokens = {"input": 0, "output": 0, "total": 0}
    errors = 0
    kinds: dict[str, int] = {}

    for trace in traces:
        for kind, count in (trace.get("kinds") or {}).items():
            kinds[kind] = kinds.get(kind, 0) + count
        errors += trace.get("error_count", 0)
        for key in tokens:
            tokens[key] += int((trace.get("tokens") or {}).get(key) or 0)

    return {
        "traces": len(traces),
        "spans": sum(trace["span_count"] for trace in traces),
        "runs": len(runs),
        "errors": errors,
        "kinds": kinds,
        "tokens": tokens,
        "duration_ms": {
            "count": len(durations),
            "sum": int(sum(durations)),
            "avg": int(sum(durations) / len(durations)) if durations else 0,
            "p50": int(_percentile(durations, 0.5) or 0),
            "p95": int(_percentile(durations, 0.95) or 0),
        },
    }


def native_spans(row) -> list[dict[str, Any]]:
    """Project only non-content measurements. Keep private runs out of shared TraceRecord and Langfuse."""
    target = row.native_target
    elapsed = target.get("duration_ms")
    start = row.updated_at - timedelta(milliseconds=elapsed) if elapsed is not None else row.created_at
    common = {
        "trace_id": row.trace_id or row.id.hex,
        "agent_name": row.agent_name,
        "run_id": str(row.id),
        "thread_id": row.thread_id,
    }
    detail = {
        "harness": target["harness"],
        "sandbox": target["sandbox"],
        "model": target["model"],
        "version": target["version"],
        "llm_call_count": target.get("model_calls"),
        "tool_call_count": target.get("tool_calls"),
        "billing": target.get("billing"),
    }
    if target.get("usage") is not None:
        inputs, outputs = target["usage"]
        detail.update(total_input_tokens=inputs, total_output_tokens=outputs, total_tokens=inputs + outputs)
    spans = [
        dict(
            common,
            kind="run",
            title=row.agent_name,
            status=row.status,
            started_at=start.isoformat(),
            duration_ms=elapsed,
            detail=detail,
        )
    ]
    for step in target.get("steps", []):
        begin = start + timedelta(milliseconds=step["offset_ms"])
        spans.append(
            dict(
                common,
                kind=step["kind"],
                title=target["model"] if step["kind"] == "model" else "text_stats",
                status=step["status"],
                started_at=begin.isoformat(),
                duration_ms=step["duration_ms"],
                detail={k: step[k] for k in ("input", "output", "offset_ms") if k in step},
            )
        )
    return spans


async def load_spans(
    session: AsyncSession,
    tenant_id,
    *,
    limit: int | None = 2000,
    viewer: str | None = None,
    aggregate: bool = False,
    trace_id: str | None = None,
    kind: str | None = None,
    status: str | None = None,
    agent_name: str | None = None,
    since: datetime | None = None,
) -> list[dict[str, Any]]:
    """Load the spans of a tenant, newest first."""
    query = select(TraceRecord).where(TraceRecord.tenant_id == tenant_id)
    if trace_id is not None:
        query = query.where(TraceRecord.trace_id == trace_id)
    if kind:
        query = query.where(TraceRecord.kind == kind)
    if status:
        query = query.where(TraceRecord.status == status)
    if agent_name:
        query = query.where(TraceRecord.agent_name == agent_name)
    if since is not None:
        query = query.where(TraceRecord.started_at >= since)
    query = query.order_by(TraceRecord.started_at.desc()).limit(limit)

    rows = list(await session.scalars(query))
    spans = [
        {
            "trace_id": row.trace_id,
            "kind": row.kind,
            "title": row.title,
            "status": row.status,
            "duration_ms": row.duration_ms,
            "agent_name": row.agent_name,
            "thread_id": row.thread_id,
            "run_id": row.run_id,
            "started_at": row.started_at.isoformat() if row.started_at else None,
            "detail": row.detail or {},
        }
        for row in rows
    ]
    if not (viewer or aggregate) or kind not in (None, "run", "model", "tool"):
        return spans
    # Project columns explicitly: prompts, replies and errors must never enter this query.
    run = PlatformRun
    native = select(
        run.id,
        run.agent_name,
        run.thread_id,
        run.trace_id,
        run.created_at,
        run.updated_at,
        run.status,
        run.native_target,
    ).where(
        run.tenant_id == tenant_id,
        run.native_target.is_not(None),
        run.status.in_(["succeeded", "failed", "interrupted"]),
    )
    if not aggregate:
        native = native.where(run.deerflow_user_id == viewer)
    if trace_id is not None:
        native = native.where(run.trace_id == trace_id)
    if since is not None:
        native = native.where(run.updated_at >= since)
    if agent_name:
        native = native.where(run.agent_name == agent_name)
    for row in await session.execute(native.order_by(run.updated_at.desc()).limit(limit)):
        for span in native_spans(row):
            if (not kind or span["kind"] == kind) and (not status or span["status"] == status):
                if since is None or datetime.fromisoformat(span["started_at"]) >= since:
                    spans.append(span)
    spans.sort(key=lambda item: item["started_at"] or "", reverse=True)
    return spans[:limit]


async def usage_totals(session: AsyncSession, tenant_id) -> dict[str, Any]:
    """Sum the recorded token usage of a tenant."""
    rows = list(await session.scalars(select(UsageRecord).where(UsageRecord.tenant_id == tenant_id)))
    return {
        "records": len(rows),
        "input_tokens": sum(int(row.input_tokens or 0) for row in rows),
        "output_tokens": sum(int(row.output_tokens or 0) for row in rows),
        "cost": round(sum(float(row.cost or 0) for row in rows), 6),
    }


def render_metrics(data: dict[str, Any]) -> str:
    """Render the metrics in the Prometheus exposition format."""
    lines: list[str] = []

    def emit(name: str, kind: str, help_text: str, samples: list[str]) -> None:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {kind}")
        lines.extend(samples)

    overview_data = data["overview"]
    emit(
        "platform_traces_total",
        "gauge",
        "The number of call chains recorded for the tenant.",
        [f"platform_traces_total {overview_data['traces']}"],
    )
    emit(
        "platform_spans_total",
        "counter",
        "The number of spans recorded, by kind.",
        [
            f'platform_spans_total{{kind="{kind}"}} {count}'
            for kind, count in sorted((overview_data.get("kinds") or {}).items())
        ],
    )
    emit(
        "platform_errors_total",
        "counter",
        "The number of failed spans.",
        [f"platform_errors_total {overview_data['errors']}"],
    )
    emit(
        "platform_runs_total",
        "counter",
        "The number of agent runs, by status.",
        [
            f'platform_runs_total{{status="{status}"}} {count}'
            for status, count in sorted((data.get("run_statuses") or {}).items())
        ],
    )

    durations = overview_data.get("duration_ms") or {}
    emit(
        "platform_run_duration_seconds",
        "summary",
        "The duration of the recorded calls.",
        [
            f'platform_run_duration_seconds{{quantile="0.5"}} {durations.get("p50", 0) / 1000:.3f}',
            f'platform_run_duration_seconds{{quantile="0.95"}} {durations.get("p95", 0) / 1000:.3f}',
            f"platform_run_duration_seconds_sum {durations.get('sum', 0) / 1000:.3f}",
            f"platform_run_duration_seconds_count {durations.get('count', 0)}",
        ],
    )

    tokens = overview_data.get("tokens") or {}
    emit(
        "platform_tokens_total",
        "counter",
        "The tokens the tenant consumed, by direction.",
        [
            f'platform_tokens_total{{direction="input"}} {tokens.get("input", 0)}',
            f'platform_tokens_total{{direction="output"}} {tokens.get("output", 0)}',
            f'platform_tokens_total{{direction="total"}} {tokens.get("total", 0)}',
        ],
    )

    usage = data.get("usage") or {}
    emit(
        "platform_usage_records_total",
        "gauge",
        "The number of usage records kept for the tenant.",
        [f"platform_usage_records_total {usage.get('records', 0)}"],
    )
    emit(
        "platform_usage_cost_total",
        "counter",
        "The accumulated cost of the recorded usage.",
        [f"platform_usage_cost_total {usage.get('cost', 0)}"],
    )

    budget_data = data.get("budget")
    if budget_data:
        emit(
            "platform_budget_tokens",
            "gauge",
            "The tenant's token budget in the last window: charged (confirmed), "
            "reserved (set aside by runs in flight), available (what a new run may reserve), limit.",
            [
                f'platform_budget_tokens{{kind="{kind}"}} {budget_data.get(kind, 0)}'
                for kind in ("limit", "charged", "reserved", "available")
            ],
        )

    alerts = data.get("alerts")
    if alerts:
        levels = {"ok": 0, "no_data": 0, "disabled": 0, "warning": 1, "critical": 2}
        emit(
            "platform_alert_level",
            "gauge",
            "The state of an alert rule: 0 ok (or no data), 1 warning, 2 critical. "
            "Evaluated from persisted rows, so every replica reports the same.",
            [f'platform_alert_level{{rule="{item["rule"]}"}} {levels.get(item["state"], 0)}' for item in alerts],
        )
        emit(
            "platform_alert_value",
            "gauge",
            "The value an alert rule compares to its thresholds (a ratio or a count). "
            "Absent while the rule has too few samples or is disabled.",
            [
                f'platform_alert_value{{rule="{item["rule"]}"}} {item["value"]}'
                for item in alerts
                if item.get("value") is not None
            ],
        )
        emit(
            "platform_alert_threshold",
            "gauge",
            "The configured thresholds of an alert rule (PLATFORM_ALERT_*).",
            [
                f'platform_alert_threshold{{rule="{item["rule"]}",level="{level}"}} {value}'
                for item in alerts
                for level, value in item["thresholds"].items()
            ],
        )

    return "\n".join(lines) + "\n"


def utc_now() -> datetime:
    """The current time, used as the default window start."""
    return datetime.now(UTC)
