"""Call chain aggregation and the Prometheus exposition."""

from __future__ import annotations

from app.services.observability import overview, render_metrics, summarise_traces


def _span(**kwargs) -> dict:
    payload = {
        "trace_id": "t1",
        "kind": "api",
        "title": "POST /platform/v1/agents",
        "status": "ok",
        "duration_ms": 12,
        "agent_name": None,
        "started_at": "2026-12-06T02:00:00+00:00",
        "detail": {},
    }
    payload.update(kwargs)
    return payload


def test_spans_of_one_trace_are_grouped() -> None:
    traces = summarise_traces([_span(), _span(kind="run", status="completed")])
    assert len(traces) == 1
    assert traces[0]["span_count"] == 2
    assert traces[0]["kinds"] == {"api": 1, "run": 1}
    assert traces[0]["run_status"] == "completed"


def test_the_agent_name_and_the_run_status_are_picked_up() -> None:
    traces = summarise_traces(
        [
            _span(agent_name="greeter"),
            _span(kind="run", status="completed", agent_name="greeter"),
        ]
    )
    assert traces[0]["agent_name"] == "greeter"
    assert traces[0]["run_status"] == "completed"


def test_failed_spans_are_counted() -> None:
    traces = summarise_traces([_span(status="error"), _span(status="ok")])
    assert traces[0]["error_count"] == 1


def test_the_tokens_come_from_the_run_span() -> None:
    traces = summarise_traces(
        [
            _span(kind="run", status="completed",
                  detail={"total_tokens": 300, "total_input_tokens": 200, "total_output_tokens": 100}),
        ]
    )
    assert traces[0]["tokens"] == {"input": 200, "output": 100, "total": 300}


def test_the_traces_are_newest_first() -> None:
    traces = summarise_traces(
        [
            _span(trace_id="old", started_at="2026-12-06T01:00:00+00:00"),
            _span(trace_id="new", started_at="2026-12-06T03:00:00+00:00"),
        ]
    )
    assert [trace["trace_id"] for trace in traces] == ["new", "old"]


def test_the_overview_totals_everything() -> None:
    traces = summarise_traces(
        [
            _span(kind="run", status="completed", duration_ms=100,
                  detail={"total_tokens": 50, "total_input_tokens": 30, "total_output_tokens": 20}),
            _span(trace_id="t2", kind="run", status="error", duration_ms=300),
        ]
    )
    data = overview(traces)
    assert data["traces"] == 2
    assert data["runs"] == 2
    assert data["spans"] == 2
    assert data["errors"] == 1
    assert data["tokens"]["total"] == 50
    assert data["kinds"] == {"run": 2}
    assert data["duration_ms"]["count"] == 2
    assert data["duration_ms"]["sum"] == 400
    assert data["duration_ms"]["p50"] == 200


def test_the_overview_of_an_empty_chain_is_zero() -> None:
    data = overview([])
    assert data["traces"] == 0
    assert data["duration_ms"]["p95"] == 0


def test_the_metrics_are_rendered_in_the_prometheus_format() -> None:
    traces = summarise_traces(
        [_span(kind="run", status="completed", duration_ms=1500,
               detail={"total_tokens": 42, "total_input_tokens": 30, "total_output_tokens": 12})]
    )
    body = render_metrics(
        {
            "overview": overview(traces),
            "usage": {"records": 1, "input_tokens": 30, "output_tokens": 12, "cost": 0.01},
            "run_statuses": {"completed": 1},
        }
    )
    assert "# HELP platform_traces_total" in body
    assert "# TYPE platform_spans_total counter" in body
    assert 'platform_spans_total{kind="run"} 1' in body
    assert "platform_traces_total 1" in body
    assert 'platform_run_duration_seconds{quantile="0.95"} 1.500' in body
    assert 'platform_tokens_total{direction="total"} 42' in body
    assert "platform_usage_records_total 1" in body
    assert body.endswith("\n")
