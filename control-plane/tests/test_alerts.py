"""Alert rules and the dashboard (R-5.6).

The rules are a pure function over the facts read from the database, so most
of the tests build facts by hand. A second group writes real rows (SQLite via
the ``ledger_db`` fixture) to prove the facts really come from the tables:
windowing, tenant isolation, and that evaluating never changes a row.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.auth.roles import PERMISSIONS
from app.config import Settings, settings
from app.models import Agent, PendingConfirmation, PlatformRun, Tenant
from app.routers import alerts as alerts_router
from app.security import PlatformPrincipal
from app.services import alerts, budget
from app.services import confirmations as confirmations_service
from app.services import runs as run_service
from app.services.observability import render_metrics

ROOT = Path(__file__).resolve().parents[2]
TH = alerts.Thresholds.from_settings()


def _by_rule(results: list[alerts.RuleResult]) -> dict[str, alerts.RuleResult]:
    return {result.rule: result for result in results}


def _facts(**kwargs) -> alerts.Facts:
    return alerts.Facts(window_seconds=TH.window_seconds, **kwargs)


# --- the rules, over hand-made facts -----------------------------------------


def test_defaults_are_the_documented_ones() -> None:
    assert TH.window_seconds == 3600
    assert (TH.budget_warn, TH.budget_critical) == (0.8, 1.0)
    assert (TH.failure_warn, TH.failure_critical, TH.failure_min_runs) == (0.2, 0.5, 5)
    assert (TH.interrupted_warn, TH.interrupted_critical) == (1, 3)
    assert (TH.timeout_warn, TH.timeout_critical, TH.timeout_min_requests) == (0.3, 0.6, 3)
    assert (TH.send_failed_warn, TH.send_failed_critical) == (1, 5)


def test_a_quiet_tenant_has_nothing_firing() -> None:
    results = alerts.evaluate(_facts(), TH)

    assert [r.rule for r in results] == list(alerts.RULES)
    assert alerts.overall_state(results) == alerts.OK
    states = {r.rule: r.state for r in results}
    assert states[alerts.RULE_BUDGET] == alerts.DISABLED
    assert states[alerts.RULE_RUN_FAILURE] == alerts.NO_DATA
    assert states[alerts.RULE_CONFIRMATION_TIMEOUT] == alerts.NO_DATA


@pytest.mark.parametrize(
    ("charged", "reserved", "state"),
    [
        (0, 0, alerts.OK),
        (700, 99, alerts.OK),
        (800, 0, alerts.WARNING),
        (500, 350, alerts.WARNING),
        (900, 100, alerts.CRITICAL),
    ],
)
def test_the_budget_rule_counts_reservations_like_admission_does(charged: int, reserved: int, state: str) -> None:
    snap = budget.BudgetSnapshot(limit=1000, charged=charged, reserved=reserved)

    result = _by_rule(alerts.evaluate(_facts(budget=snap), TH))[alerts.RULE_BUDGET]

    assert result.state == state
    assert result.value == pytest.approx((charged + reserved) / 1000)


def test_an_exhausted_budget_says_what_happens_next() -> None:
    snap = budget.BudgetSnapshot(limit=1000, charged=1000, reserved=0)

    result = _by_rule(alerts.evaluate(_facts(budget=snap), TH))[alerts.RULE_BUDGET]

    assert result.state == alerts.CRITICAL
    assert "429" in result.message and "/usage/reservations" in result.message


def test_the_failure_rate_needs_a_minimum_sample() -> None:
    few = _facts(run_counts={"failed": 2, "succeeded": 2})
    enough = _facts(run_counts={"failed": 2, "succeeded": 3})

    assert _by_rule(alerts.evaluate(few, TH))[alerts.RULE_RUN_FAILURE].state == alerts.NO_DATA
    assert _by_rule(alerts.evaluate(enough, TH))[alerts.RULE_RUN_FAILURE].state == alerts.WARNING


def test_the_failure_rate_levels_and_denominator() -> None:
    # interrupted runs are in the denominator but are not "failed" here:
    # they have their own rule.
    ok = _facts(run_counts={"failed": 1, "succeeded": 7, "interrupted": 2})
    warn = _facts(run_counts={"failed": 2, "succeeded": 8})
    crit = _facts(run_counts={"failed": 5, "succeeded": 5})

    assert _by_rule(alerts.evaluate(ok, TH))[alerts.RULE_RUN_FAILURE].state == alerts.OK
    assert _by_rule(alerts.evaluate(warn, TH))[alerts.RULE_RUN_FAILURE].state == alerts.WARNING
    result = _by_rule(alerts.evaluate(crit, TH))[alerts.RULE_RUN_FAILURE]
    assert (result.state, result.value) == (alerts.CRITICAL, 0.5)


@pytest.mark.parametrize(
    ("count", "state"), [(0, alerts.OK), (1, alerts.WARNING), (2, alerts.WARNING), (3, alerts.CRITICAL)]
)
def test_interrupted_runs_fire_on_the_first_one(count: int, state: str) -> None:
    result = _by_rule(alerts.evaluate(_facts(run_counts={"interrupted": count}), TH))[alerts.RULE_RUN_INTERRUPTED]

    assert result.state == state


def test_a_stale_lease_counts_before_the_reaper_gets_to_it() -> None:
    result = _by_rule(alerts.evaluate(_facts(stale_leases=1), TH))[alerts.RULE_RUN_INTERRUPTED]

    assert result.state == alerts.WARNING
    assert "等待回收" in result.message


def test_a_firing_interrupted_rule_explains_why_there_is_no_replay() -> None:
    result = _by_rule(alerts.evaluate(_facts(run_counts={"interrupted": 1}), TH))[alerts.RULE_RUN_INTERRUPTED]

    assert "不会自动重放" in result.message


def test_overdue_pending_cards_are_timeouts_even_if_nobody_swept_them() -> None:
    facts = _facts(confirmation_counts={"pending": 3, "approved": 1}, confirmation_overdue=3)

    result = _by_rule(alerts.evaluate(facts, TH))[alerts.RULE_CONFIRMATION_TIMEOUT]

    assert (result.state, result.value) == (alerts.CRITICAL, 0.75)


def test_the_timeout_rate_needs_a_minimum_sample() -> None:
    facts = _facts(confirmation_counts={"expired": 2})

    assert _by_rule(alerts.evaluate(facts, TH))[alerts.RULE_CONFIRMATION_TIMEOUT].state == alerts.NO_DATA


def test_card_send_failures_fire_on_the_first_one_and_name_the_consequence() -> None:
    result = _by_rule(alerts.evaluate(_facts(confirmation_counts={"send_failed": 1}), TH))[alerts.RULE_CARD_SEND_FAILED]

    assert result.state == alerts.WARNING
    assert "被直接拒绝" in result.message
    five = _by_rule(alerts.evaluate(_facts(confirmation_counts={"send_failed": 5}), TH))[alerts.RULE_CARD_SEND_FAILED]
    assert five.state == alerts.CRITICAL


def test_the_overall_state_is_the_worst_rule() -> None:
    facts = _facts(run_counts={"interrupted": 1}, confirmation_counts={"send_failed": 5})

    assert alerts.overall_state(alerts.evaluate(facts, TH)) == alerts.CRITICAL


def test_thresholds_follow_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "alert_run_failure_warn_ratio", 0.1)
    monkeypatch.setattr(settings, "alert_run_failure_min_runs", 2)
    th = alerts.Thresholds.from_settings()

    result = _by_rule(alerts.evaluate(_facts(run_counts={"failed": 1, "succeeded": 9}), th))[alerts.RULE_RUN_FAILURE]

    assert result.state == alerts.WARNING
    assert result.as_dict()["thresholds"]["warning"] == 0.1


def test_a_warning_above_the_critical_threshold_is_refused_at_startup() -> None:
    with pytest.raises(ValidationError, match="must not exceed"):
        Settings(alert_run_failure_warn_ratio=0.6, alert_run_failure_critical_ratio=0.5)


def test_the_alert_permission_is_in_every_role() -> None:
    assert all("alerts:read" in perms for perms in PERMISSIONS.values())


# --- the facts, from real rows -------------------------------------------------


async def _tenant(factory, slug: str = "acme") -> uuid.UUID:
    async with factory() as session:
        tenant = Tenant(slug=slug, name=slug)
        session.add(tenant)
        await session.commit()
        return tenant.id


async def _agent(factory, tenant: uuid.UUID, name: str = "a") -> Agent:
    async with factory() as session:
        agent = Agent(tenant_id=tenant, name=name, definition={}, deerflow_agent_name=name, status="published")
        session.add(agent)
        await session.commit()
        return agent


async def _run(
    factory, tenant, agent, status: str, *, at: datetime | None = None, error: str | None = None, **kw
) -> uuid.UUID:
    async with factory() as session:
        row = PlatformRun(
            tenant_id=tenant,
            agent_id=agent.id,
            agent_name=agent.name,
            deerflow_user_id="u",
            status=status,
            message="hi",
            error=error,
            **kw,
        )
        session.add(row)
        await session.flush()
        if at is not None:
            row.updated_at = at
        await session.commit()
        return row.id


async def _card(
    factory, tenant, agent, status: str, *, at: datetime | None = None, expires_in: int = 30, error: str | None = None
):
    created = at or datetime.now(UTC)
    async with factory() as session:
        session.add(
            PendingConfirmation(
                tenant_id=tenant,
                agent_id=agent.id,
                agent_name=agent.name,
                deerflow_user_id="u",
                external_user_id="ou_1",
                tool_name="bash",
                args_digest="d",
                action_token="t",
                status=status,
                card_error=error,
                created_at=created,
                expires_at=created + timedelta(seconds=expires_in),
            )
        )
        await session.commit()


async def _evaluate(factory, tenant, now: datetime | None = None):
    async with factory() as session:
        return await alerts.evaluate_tenant(session, tenant, now=now)


async def test_failed_runs_fire_with_the_recorded_reason(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    agent = await _agent(ledger_db, tenant)
    for _ in range(3):
        await _run(ledger_db, tenant, agent, run_service.SUCCEEDED)
    for _ in range(2):
        await _run(ledger_db, tenant, agent, run_service.FAILED, error="gateway returned 502: upstream model timed out")

    _, _, results = await _evaluate(ledger_db, tenant)

    result = _by_rule(results)[alerts.RULE_RUN_FAILURE]
    assert (result.state, result.samples, result.value) == (alerts.WARNING, 5, 0.4)
    assert len(result.examples) == 2
    assert result.examples[0]["agent"] == "a"
    assert "upstream model timed out" in result.examples[0]["reason"]


async def test_runs_outside_the_window_do_not_count(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    agent = await _agent(ledger_db, tenant)
    now = datetime.now(UTC)
    old = now - timedelta(seconds=TH.window_seconds + 60)
    for _ in range(6):
        await _run(ledger_db, tenant, agent, run_service.FAILED, at=old, error="old")
    await _run(ledger_db, tenant, agent, run_service.INTERRUPTED, at=old)

    _, _, results = await _evaluate(ledger_db, tenant, now=now)

    by_rule = _by_rule(results)
    assert by_rule[alerts.RULE_RUN_FAILURE].state == alerts.NO_DATA
    assert by_rule[alerts.RULE_RUN_INTERRUPTED].state == alerts.OK


async def test_another_tenants_rows_are_invisible(ledger_db) -> None:
    mine = await _tenant(ledger_db, "acme")
    other = await _tenant(ledger_db, "globex")
    agent = await _agent(ledger_db, other)
    for _ in range(6):
        await _run(ledger_db, other, agent, run_service.FAILED, error="boom")
    await _card(ledger_db, other, agent, "send_failed", error="feishu refused")

    _, _, results = await _evaluate(ledger_db, mine)

    assert alerts.overall_state(results) == alerts.OK


async def test_interrupted_and_stale_lease_runs_are_both_seen(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    agent = await _agent(ledger_db, tenant)
    now = datetime.now(UTC)
    await _run(
        ledger_db, tenant, agent, run_service.INTERRUPTED, error="the worker lease expired; the run is not replayed"
    )
    await _run(ledger_db, tenant, agent, run_service.RUNNING, lease_expires_at=now - timedelta(seconds=30))
    await _run(ledger_db, tenant, agent, run_service.RUNNING, lease_expires_at=now + timedelta(seconds=300))

    facts, _, results = await _evaluate(ledger_db, tenant, now=now)

    assert (facts.interrupted, facts.stale_leases) == (1, 1)
    result = _by_rule(results)[alerts.RULE_RUN_INTERRUPTED]
    assert (result.state, result.value) == (alerts.WARNING, 2.0)
    assert "lease expired" in result.examples[0]["reason"]


async def test_the_reaper_end_to_end_makes_the_rule_fire(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    agent = await _agent(ledger_db, tenant)
    await _run(ledger_db, tenant, agent, run_service.RUNNING, lease_expires_at=datetime.now(UTC) - timedelta(seconds=5))

    async with ledger_db() as session:
        assert await run_service.reap_expired(session) == 1
        await session.commit()
    facts, _, results = await _evaluate(ledger_db, tenant)

    result = _by_rule(results)[alerts.RULE_RUN_INTERRUPTED]
    assert (facts.interrupted, facts.stale_leases) == (1, 0)
    assert result.state == alerts.WARNING
    assert "lease expired" in result.examples[0]["reason"]


async def test_unswept_pending_cards_count_as_timeouts_and_are_not_flipped(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    agent = await _agent(ledger_db, tenant)
    now = datetime.now(UTC)
    for _ in range(3):
        await _card(ledger_db, tenant, agent, "pending", at=now - timedelta(minutes=5), expires_in=30)
    await _card(ledger_db, tenant, agent, "approved", at=now - timedelta(minutes=5))

    _, _, results = await _evaluate(ledger_db, tenant, now=now)

    result = _by_rule(results)[alerts.RULE_CONFIRMATION_TIMEOUT]
    assert (result.state, result.value) == (alerts.CRITICAL, 0.75)
    assert result.examples[0]["reason"] == "超过 30 秒无人答复"
    async with ledger_db() as session:
        from sqlalchemy import select

        rows = list(await session.scalars(select(PendingConfirmation.status)))
    assert sorted(rows) == ["approved", "pending", "pending", "pending"]


async def test_a_card_still_within_its_deadline_is_not_a_timeout(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    agent = await _agent(ledger_db, tenant)
    for _ in range(3):
        await _card(ledger_db, tenant, agent, "pending", expires_in=300)

    facts, _, _ = await _evaluate(ledger_db, tenant)

    assert facts.confirmation_timed_out == 0


async def test_send_failures_carry_the_channel_error(ledger_db) -> None:
    tenant = await _tenant(ledger_db)
    agent = await _agent(ledger_db, tenant)
    await _card(
        ledger_db, tenant, agent, confirmations_service.STATUS_SEND_FAILED, error="feishu: 99991663 app not installed"
    )

    _, _, results = await _evaluate(ledger_db, tenant)

    result = _by_rule(results)[alerts.RULE_CARD_SEND_FAILED]
    assert result.state == alerts.WARNING
    assert result.examples == [
        {
            "id": result.examples[0]["id"],
            "agent": "a",
            "tool": "bash",
            "at": result.examples[0]["at"],
            "reason": "feishu: 99991663 app not installed",
        }
    ]


async def test_the_budget_rule_reads_the_ledger(ledger_db, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "daily_token_quota", 1000)
    monkeypatch.setattr(settings, "run_token_reserve", 850)
    tenant = await _tenant(ledger_db)
    async with ledger_db() as session:
        await budget.reserve(session, tenant_id=tenant, key="run:1")
        await session.commit()

    _, _, results = await _evaluate(ledger_db, tenant)

    result = _by_rule(results)[alerts.RULE_BUDGET]
    assert (result.state, result.value) == (alerts.WARNING, 0.85)


# --- the API --------------------------------------------------------------------


def _principal(slug: str = "acme", role: str = "member") -> PlatformPrincipal:
    return PlatformPrincipal(tenant_slug=slug, user_id="alice", role=role, deerflow_user_id="df-alice")


async def test_the_alerts_endpoint_reports_state_and_thresholds(ledger_db, monkeypatch: pytest.MonkeyPatch) -> None:
    tenant = await _tenant(ledger_db)
    agent = await _agent(ledger_db, tenant)
    await _run(ledger_db, tenant, agent, run_service.INTERRUPTED, error="lease")

    async def _resolve(session, slug):  # noqa: ARG001
        return tenant

    monkeypatch.setattr(alerts_router, "resolve_tenant_id", _resolve)
    async with ledger_db() as session:
        body = await alerts_router.list_alerts(principal=_principal(), session=session)

    assert body["tenant"] == "acme"
    assert body["state"] == "warning" and body["firing"] == 1
    interrupted = next(item for item in body["alerts"] if item["rule"] == alerts.RULE_RUN_INTERRUPTED)
    assert interrupted["firing"] is True
    assert interrupted["thresholds"] == {"warning": 1, "critical": 3}


async def test_the_dashboard_puts_the_numbers_next_to_the_alerts(ledger_db, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "daily_token_quota", 1000)
    tenant = await _tenant(ledger_db)
    good = await _agent(ledger_db, tenant, "good")
    bad = await _agent(ledger_db, tenant, "bad")
    now = datetime.now(UTC)
    for _ in range(4):
        await _run(ledger_db, tenant, good, run_service.SUCCEEDED, at=now - timedelta(minutes=50))
    for _ in range(2):
        await _run(ledger_db, tenant, bad, run_service.FAILED, at=now - timedelta(minutes=3), error="boom")
    await _run(ledger_db, tenant, bad, run_service.NATIVE_QUEUED)
    await _run(ledger_db, tenant, bad, run_service.NATIVE_RUNNING, lease_expires_at=now + timedelta(minutes=5))
    await _run(ledger_db, tenant, bad, run_service.QUEUED)
    await _run(ledger_db, tenant, bad, run_service.RUNNING, lease_expires_at=now + timedelta(minutes=5))
    await _card(ledger_db, tenant, bad, "approved")

    async def _resolve(session, slug):  # noqa: ARG001
        return tenant

    monkeypatch.setattr(alerts_router, "resolve_tenant_id", _resolve)
    async with ledger_db() as session:
        board = await alerts_router.get_dashboard(principal=_principal(), session=session)

    runs = board["runs"]
    assert runs["by_status"] == {"succeeded": 4, "failed": 2, "interrupted": 0}
    assert runs["in_flight"] == {"queued": 2, "running": 2}
    assert runs["failure_rate"] == pytest.approx(2 / 6, abs=1e-4)
    assert runs["top_failing_agents"][0]["agent"] == "bad"
    timeline = runs["timeline"]
    assert len(timeline) == alerts.TIMELINE_BUCKETS
    assert sum(b["succeeded"] for b in timeline) == 4 and sum(b["failed"] for b in timeline) == 2
    assert timeline[-1]["failed"] == 2 and timeline[0]["succeeded"] == 0
    assert board["budget"]["enabled"] is True and board["budget"]["limit"] == 1000
    assert board["confirmations"]["by_status"] == {"approved": 1}
    assert board["state"] == "warning"
    assert board["tenant"] == "acme"
    assert {item["rule"] for item in board["alerts"]} == set(alerts.RULES)


async def test_the_dashboard_of_an_empty_tenant_is_calm(ledger_db, monkeypatch: pytest.MonkeyPatch) -> None:
    tenant = await _tenant(ledger_db)

    async def _resolve(session, slug):  # noqa: ARG001
        return tenant

    monkeypatch.setattr(alerts_router, "resolve_tenant_id", _resolve)
    async with ledger_db() as session:
        board = await alerts_router.get_dashboard(principal=_principal(), session=session)

    assert board["state"] == "ok"
    assert board["runs"]["failure_rate"] is None
    assert board["budget"] == {"enabled": False}
    assert board["confirmations"]["timeout_rate"] is None


def test_the_alert_routes_demand_the_permission() -> None:
    routes = {r.path: r for r in alerts_router.router.routes}
    assert set(routes) == {"/platform/v1/alerts", "/platform/v1/alerts/dashboard"}
    for route in routes.values():
        guards = [
            [cell.cell_contents for cell in (d.call.__closure__ or ())]
            for d in route.dependant.dependencies
            if d.call.__qualname__.startswith("require_permission")
        ]
        assert guards and all("alerts:read" in cells for cells in guards)


# --- Prometheus -------------------------------------------------------------------


def _metrics_with(results: list[alerts.RuleResult]) -> str:
    overview = {"traces": 0, "spans": 0, "runs": 0, "errors": 0, "kinds": {}, "tokens": {}, "duration_ms": {}}
    return render_metrics({"overview": overview, "alerts": [r.as_dict() for r in results]})


def test_the_metrics_carry_the_alert_levels_values_and_thresholds() -> None:
    facts = _facts(run_counts={"failed": 5, "succeeded": 5, "interrupted": 0}, confirmation_counts={"send_failed": 1})

    text = _metrics_with(alerts.evaluate(facts, TH))

    assert 'platform_alert_level{rule="run_failure_rate"} 2' in text
    assert 'platform_alert_level{rule="confirmation_card_send_failed"} 1' in text
    assert 'platform_alert_level{rule="budget_usage"} 0' in text
    assert 'platform_alert_value{rule="run_failure_rate"} 0.5' in text
    assert 'platform_alert_threshold{rule="run_failure_rate",level="warning"} 0.2' in text
    # No sample, no value: absent rather than a misleading zero.
    assert 'platform_alert_value{rule="budget_usage"}' not in text


def test_the_metrics_without_alerts_are_unchanged() -> None:
    overview = {"traces": 0, "spans": 0, "runs": 0, "errors": 0, "kinds": {}, "tokens": {}, "duration_ms": {}}

    assert "platform_alert" not in render_metrics({"overview": overview})


# --- the deployable files --------------------------------------------------------


def test_the_rule_file_only_uses_metrics_the_platform_emits_and_known_rules() -> None:
    text = (ROOT / "deploy/prometheus/platform-alerts.rules.yaml").read_text()
    emitted = _metrics_with(alerts.evaluate(_facts(budget=budget.BudgetSnapshot(1000, 1, 0)), TH))
    names = set(re.findall(r"^# TYPE (\w+) ", emitted, re.M))

    used = set(re.findall(r"\b(platform_[a-z_]+)\b", "\n".join(re.findall(r"expr:.*", text))))
    rules = set(re.findall(r'rule="(\w+)"', text))

    assert used and used <= names
    assert rules == set(alerts.RULES)
    for rule in alerts.RULES:
        for level in ("1", "2"):
            assert f'platform_alert_level{{rule="{rule}"}} == {level}' in text


def test_the_console_may_call_the_alert_paths_through_the_mesh() -> None:
    text = (ROOT / "deploy/istio/20-authorization-policy.yaml").read_text()
    console_rule = text.split("sa/platform-console")[1].split("sa/deerflow-gateway")[0]

    assert '"/platform/v1/alerts*"' in console_rule


def test_no_secret_value_is_committed_with_the_alert_files() -> None:
    manager = (ROOT / "deploy/prometheus/alertmanager.example.yaml").read_text()

    assert "url_file:" in manager
    assert not re.search(r"^\s*url:\s*https?://", manager, re.M)
