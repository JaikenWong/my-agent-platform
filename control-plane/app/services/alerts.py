"""Alert rules and the dashboard (R-5.6).

Everything here is derived from rows that are already persisted -- runs,
confirmation requests, the budget ledger -- so every replica evaluates the
same thing and a restart loses nothing. No rule keeps state in the process:
"firing" means "the data says so right now", and the thresholds come from
the settings (``PLATFORM_ALERT_*``, defaults in docs/alerts.md).

The rules are a pure function over :class:`Facts`. Collecting the facts is
the only part that touches the database, which keeps the rules testable
without one.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import PendingConfirmation, PlatformRun
from app.services import budget
from app.services import confirmations as confirmations_service
from app.services import runs as runs_service

OK = "ok"
WARNING = "warning"
CRITICAL = "critical"
# Not enough data to judge (sample below the minimum), or the feature is off.
NO_DATA = "no_data"
DISABLED = "disabled"

LEVELS = {OK: 0, NO_DATA: 0, DISABLED: 0, WARNING: 1, CRITICAL: 2}

RULE_BUDGET = "budget_usage"
RULE_RUN_FAILURE = "run_failure_rate"
RULE_RUN_INTERRUPTED = "run_interrupted"
RULE_CONFIRMATION_TIMEOUT = "confirmation_timeout_rate"
RULE_CARD_SEND_FAILED = "confirmation_card_send_failed"

RULES = (
    RULE_BUDGET,
    RULE_RUN_FAILURE,
    RULE_RUN_INTERRUPTED,
    RULE_CONFIRMATION_TIMEOUT,
    RULE_CARD_SEND_FAILED,
)

TIMELINE_BUCKETS = 12
TIMELINE_ROW_LIMIT = 20000
EXAMPLE_LIMIT = 3
_ERROR_PREVIEW = 200


@dataclass(frozen=True, slots=True)
class Thresholds:
    window_seconds: int
    budget_warn: float
    budget_critical: float
    failure_warn: float
    failure_critical: float
    failure_min_runs: int
    interrupted_warn: int
    interrupted_critical: int
    timeout_warn: float
    timeout_critical: float
    timeout_min_requests: int
    send_failed_warn: int
    send_failed_critical: int

    @classmethod
    def from_settings(cls) -> Thresholds:
        return cls(
            window_seconds=settings.alert_window_seconds,
            budget_warn=settings.alert_budget_warn_ratio,
            budget_critical=settings.alert_budget_critical_ratio,
            failure_warn=settings.alert_run_failure_warn_ratio,
            failure_critical=settings.alert_run_failure_critical_ratio,
            failure_min_runs=settings.alert_run_failure_min_runs,
            interrupted_warn=settings.alert_run_interrupted_warn,
            interrupted_critical=settings.alert_run_interrupted_critical,
            timeout_warn=settings.alert_confirmation_timeout_warn_ratio,
            timeout_critical=settings.alert_confirmation_timeout_critical_ratio,
            timeout_min_requests=settings.alert_confirmation_min_requests,
            send_failed_warn=settings.alert_card_send_failed_warn,
            send_failed_critical=settings.alert_card_send_failed_critical,
        )


@dataclass(slots=True)
class Facts:
    """What the database says about one tenant over the window."""

    window_seconds: int
    budget: budget.BudgetSnapshot | None = None
    run_counts: dict[str, int] = field(default_factory=dict)
    in_flight: dict[str, int] = field(default_factory=dict)
    stale_leases: int = 0
    agent_runs: dict[str, dict[str, int]] = field(default_factory=dict)
    confirmation_counts: dict[str, int] = field(default_factory=dict)
    confirmation_overdue: int = 0
    examples: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    @property
    def failed(self) -> int:
        return self.run_counts.get(runs_service.FAILED, 0)

    @property
    def interrupted(self) -> int:
        return self.run_counts.get(runs_service.INTERRUPTED, 0)

    @property
    def finished(self) -> int:
        return sum(self.run_counts.get(s, 0) for s in runs_service.EXECUTED)

    @property
    def confirmation_total(self) -> int:
        return sum(self.confirmation_counts.values())

    @property
    def confirmation_timed_out(self) -> int:
        """Cards that expired, including the ones nobody has swept yet.

        A pending row past its deadline is a timeout whether or not a request
        has flipped it to ``expired`` yet, so the number does not depend on
        who happened to look first.
        """
        return self.confirmation_counts.get(confirmations_service.STATUS_EXPIRED, 0) + self.confirmation_overdue

    @property
    def card_send_failed(self) -> int:
        return self.confirmation_counts.get(confirmations_service.STATUS_SEND_FAILED, 0)


@dataclass(slots=True)
class RuleResult:
    rule: str
    title: str
    state: str
    unit: str
    value: float | None
    samples: int
    warn: float
    critical: float
    message: str
    examples: list[dict[str, Any]] = field(default_factory=list)

    @property
    def firing(self) -> bool:
        return self.state in (WARNING, CRITICAL)

    @property
    def level(self) -> int:
        return LEVELS[self.state]

    def as_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "title": self.title,
            "state": self.state,
            "firing": self.firing,
            "unit": self.unit,
            "value": self.value,
            "samples": self.samples,
            "thresholds": {"warning": self.warn, "critical": self.critical},
            "message": self.message,
            "examples": self.examples,
        }


def classify(value: float, warn: float, critical: float) -> str:
    """The highest level whose threshold the value reaches."""
    if value >= critical:
        return CRITICAL
    if value >= warn:
        return WARNING
    return OK


def _pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def _window_text(seconds: int) -> str:
    if seconds % 3600 == 0:
        return f"{seconds // 3600} 小时"
    return f"{seconds // 60} 分钟"


def _budget_rule(facts: Facts, th: Thresholds) -> RuleResult:
    title = "预算接近 / 耗尽"
    snap = facts.budget
    base = {
        "rule": RULE_BUDGET,
        "title": title,
        "unit": "ratio",
        "warn": th.budget_warn,
        "critical": th.budget_critical,
    }
    if snap is None or snap.limit <= 0:
        return RuleResult(
            **base,
            state=DISABLED,
            value=None,
            samples=0,
            message="预算账本已关闭（PLATFORM_DAILY_TOKEN_QUOTA=0），不评估。",
        )
    committed = snap.charged + snap.reserved
    ratio = committed / snap.limit
    state = classify(ratio, th.budget_warn, th.budget_critical)
    detail = (
        f"最近 {snap.window_hours} 小时已结算 {snap.charged}、在途预留 {snap.reserved}，"
        f"额度 {snap.limit}，剩余可预留 {snap.available}"
    )
    if state == OK:
        message = f"预算占用 {_pct(ratio)}，低于 {_pct(th.budget_warn)}。{detail}。"
    elif state == WARNING:
        message = f"预算占用 {_pct(ratio)}，已达 {_pct(th.budget_warn)} 的预警线。{detail}。"
    else:
        message = (
            f"预算占用 {_pct(ratio)}：{detail}。新 run 会被 429 拒绝，直到窗口滚动或额度调高"
            "（先看 /usage/reservations 里每笔的 outcome，再决定是否调 PLATFORM_DAILY_TOKEN_QUOTA）。"
        )
    return RuleResult(**base, state=state, value=round(ratio, 4), samples=committed, message=message)


def _failure_rule(facts: Facts, th: Thresholds) -> RuleResult:
    base = {
        "rule": RULE_RUN_FAILURE,
        "title": "run 失败率",
        "unit": "ratio",
        "warn": th.failure_warn,
        "critical": th.failure_critical,
    }
    window = _window_text(th.window_seconds)
    finished = facts.finished
    if finished < th.failure_min_runs:
        return RuleResult(
            **base,
            state=NO_DATA,
            value=None,
            samples=finished,
            message=f"最近 {window}只有 {finished} 个 run 结束，少于最小样本 {th.failure_min_runs}，不评估失败率。",
        )
    ratio = facts.failed / finished
    state = classify(ratio, th.failure_warn, th.failure_critical)
    message = f"最近 {window}结束 {finished} 个 run，失败 {facts.failed} 个（{_pct(ratio)}）。"
    if state != OK:
        message += f"阈值：警告 {_pct(th.failure_warn)} / 严重 {_pct(th.failure_critical)}；失败原因见 examples。"
    return RuleResult(
        **base,
        state=state,
        value=round(ratio, 4),
        samples=finished,
        message=message,
        examples=facts.examples.get(RULE_RUN_FAILURE, []),
    )


def _interrupted_rule(facts: Facts, th: Thresholds) -> RuleResult:
    base = {
        "rule": RULE_RUN_INTERRUPTED,
        "title": "租约过期 interrupted",
        "unit": "count",
        "warn": th.interrupted_warn,
        "critical": th.interrupted_critical,
    }
    window = _window_text(th.window_seconds)
    count = facts.interrupted + facts.stale_leases
    state = classify(count, th.interrupted_warn, th.interrupted_critical)
    message = f"最近 {window}有 {facts.interrupted} 个 run 因租约过期被标记 interrupted"
    if facts.stale_leases:
        message += f"，另有 {facts.stale_leases} 个 running 的租约已过期、等待回收"
    message += "。"
    if state != OK:
        message += "这类 run 不会自动重放（副作用可能已发生），需要人确认后手动重跑。"
    return RuleResult(
        **base,
        state=state,
        value=float(count),
        samples=count,
        message=message,
        examples=facts.examples.get(RULE_RUN_INTERRUPTED, []),
    )


def _timeout_rule(facts: Facts, th: Thresholds) -> RuleResult:
    base = {
        "rule": RULE_CONFIRMATION_TIMEOUT,
        "title": "飞书确认超时率",
        "unit": "ratio",
        "warn": th.timeout_warn,
        "critical": th.timeout_critical,
    }
    window = _window_text(th.window_seconds)
    total = facts.confirmation_total
    if total < th.timeout_min_requests:
        return RuleResult(
            **base,
            state=NO_DATA,
            value=None,
            samples=total,
            message=f"最近 {window}只有 {total} 条确认请求，少于最小样本 {th.timeout_min_requests}，不评估超时率。",
        )
    ratio = facts.confirmation_timed_out / total
    state = classify(ratio, th.timeout_warn, th.timeout_critical)
    message = f"最近 {window}共 {total} 条确认请求，{facts.confirmation_timed_out} 条超时未答复（{_pct(ratio)}）。"
    if state != OK:
        message += "超时的工具调用已按拒绝处理；检查卡片是否被看到、原发言人是否在线。"
    return RuleResult(
        **base,
        state=state,
        value=round(ratio, 4),
        samples=total,
        message=message,
        examples=facts.examples.get(RULE_CONFIRMATION_TIMEOUT, []),
    )


def _send_failed_rule(facts: Facts, th: Thresholds) -> RuleResult:
    base = {
        "rule": RULE_CARD_SEND_FAILED,
        "title": "飞书确认卡片发送失败",
        "unit": "count",
        "warn": th.send_failed_warn,
        "critical": th.send_failed_critical,
    }
    window = _window_text(th.window_seconds)
    count = facts.card_send_failed
    state = classify(count, th.send_failed_warn, th.send_failed_critical)
    message = f"最近 {window}有 {count} 张确认卡片没能送达。"
    if state != OK:
        message += "对应的工具调用已被直接拒绝；原因见 examples（渠道未配置 / 飞书拒绝 / 超过卡片超时上限）。"
    return RuleResult(
        **base,
        state=state,
        value=float(count),
        samples=count,
        message=message,
        examples=facts.examples.get(RULE_CARD_SEND_FAILED, []),
    )


def evaluate(facts: Facts, th: Thresholds) -> list[RuleResult]:
    """Run every rule over the facts. The order is the order of the board."""
    return [
        _budget_rule(facts, th),
        _failure_rule(facts, th),
        _interrupted_rule(facts, th),
        _timeout_rule(facts, th),
        _send_failed_rule(facts, th),
    ]


def overall_state(results: list[RuleResult]) -> str:
    worst = max((result.level for result in results), default=0)
    return {0: OK, 1: WARNING, 2: CRITICAL}[worst]


def _aware(stamp: datetime | None) -> datetime | None:
    if stamp is None:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def _preview(text: str | None) -> str:
    text = (text or "").strip()
    return text if len(text) <= _ERROR_PREVIEW else text[:_ERROR_PREVIEW] + "…"


async def _count_by(session: AsyncSession, column, *conditions) -> dict[str, int]:
    rows = await session.execute(select(column, func.count()).where(*conditions).group_by(column))
    return {str(key): int(count) for key, count in rows.all()}


async def _recent_runs(session: AsyncSession, tenant_id, status: str, since: datetime) -> list[dict[str, Any]]:
    rows = await session.scalars(
        select(PlatformRun)
        .where(PlatformRun.tenant_id == tenant_id, PlatformRun.status == status, PlatformRun.updated_at >= since)
        .order_by(PlatformRun.updated_at.desc())
        .limit(EXAMPLE_LIMIT)
    )
    return [
        {
            "run_id": str(row.id),
            "agent": row.agent_name,
            "at": _aware(row.updated_at).isoformat() if row.updated_at else None,
            "reason": _preview(row.error) or "（没有记录原因）",
        }
        for row in rows
    ]


def _confirmation_reason(row: PendingConfirmation) -> str:
    if row.card_error:
        return _preview(row.card_error)
    if row.status in (confirmations_service.STATUS_PENDING, confirmations_service.STATUS_EXPIRED):
        seconds = int((_aware(row.expires_at) - _aware(row.created_at)).total_seconds())
        return f"超过 {seconds} 秒无人答复"
    return row.status


async def _recent_confirmations(session: AsyncSession, tenant_id, since: datetime, *conditions) -> list[dict[str, Any]]:
    rows = await session.scalars(
        select(PendingConfirmation)
        .where(PendingConfirmation.tenant_id == tenant_id, PendingConfirmation.created_at >= since, *conditions)
        .order_by(PendingConfirmation.created_at.desc())
        .limit(EXAMPLE_LIMIT)
    )
    return [
        {
            "id": str(row.id),
            "agent": row.agent_name,
            "tool": row.tool_name,
            "at": _aware(row.created_at).isoformat() if row.created_at else None,
            "reason": _confirmation_reason(row),
        }
        for row in rows
    ]


async def collect_facts(
    session: AsyncSession,
    tenant_id,
    *,
    th: Thresholds | None = None,
    now: datetime | None = None,
) -> Facts:
    """Read what the rules need. Reads only: nothing is flipped or written."""
    th = th or Thresholds.from_settings()
    moment = now or datetime.now(UTC)
    since = moment - timedelta(seconds=th.window_seconds)
    facts = Facts(window_seconds=th.window_seconds)

    if budget.enabled():
        facts.budget = await budget.snapshot(session, tenant_id)

    facts.run_counts = await _count_by(
        session,
        PlatformRun.status,
        PlatformRun.tenant_id == tenant_id,
        PlatformRun.status.in_(tuple(runs_service.EXECUTED)),
        PlatformRun.updated_at >= since,
    )
    facts.in_flight = await _count_by(
        session,
        PlatformRun.status,
        PlatformRun.tenant_id == tenant_id,
        PlatformRun.status.in_((runs_service.QUEUED, runs_service.RUNNING, *runs_service.NATIVE_STATES)),
    )
    for internal, public in runs_service.NATIVE_STATES.items():
        if internal in facts.in_flight:
            facts.in_flight[public] = facts.in_flight.get(public, 0) + facts.in_flight.pop(internal)
    facts.stale_leases = int(
        await session.scalar(
            select(func.count()).where(
                PlatformRun.tenant_id == tenant_id,
                PlatformRun.status.in_((runs_service.RUNNING, runs_service.NATIVE_RUNNING)),
                PlatformRun.lease_expires_at.is_not(None),
                PlatformRun.lease_expires_at < moment,
            )
        )
        or 0
    )

    per_agent = await session.execute(
        select(PlatformRun.agent_name, PlatformRun.status, func.count())
        .where(
            PlatformRun.tenant_id == tenant_id,
            PlatformRun.status.in_(tuple(runs_service.EXECUTED)),
            PlatformRun.updated_at >= since,
        )
        .group_by(PlatformRun.agent_name, PlatformRun.status)
    )
    for agent, status, count in per_agent.all():
        facts.agent_runs.setdefault(agent, {})[status] = int(count)

    facts.confirmation_counts = await _count_by(
        session,
        PendingConfirmation.status,
        PendingConfirmation.tenant_id == tenant_id,
        PendingConfirmation.created_at >= since,
    )
    facts.confirmation_overdue = int(
        await session.scalar(
            select(func.count()).where(
                PendingConfirmation.tenant_id == tenant_id,
                PendingConfirmation.created_at >= since,
                PendingConfirmation.status == confirmations_service.STATUS_PENDING,
                PendingConfirmation.expires_at <= moment,
            )
        )
        or 0
    )

    if facts.failed:
        facts.examples[RULE_RUN_FAILURE] = await _recent_runs(session, tenant_id, runs_service.FAILED, since)
    if facts.interrupted:
        facts.examples[RULE_RUN_INTERRUPTED] = await _recent_runs(session, tenant_id, runs_service.INTERRUPTED, since)
    if facts.card_send_failed:
        facts.examples[RULE_CARD_SEND_FAILED] = await _recent_confirmations(
            session, tenant_id, since, PendingConfirmation.status == confirmations_service.STATUS_SEND_FAILED
        )
    if facts.confirmation_timed_out:
        facts.examples[RULE_CONFIRMATION_TIMEOUT] = await _recent_confirmations(
            session,
            tenant_id,
            since,
            (PendingConfirmation.status == confirmations_service.STATUS_EXPIRED)
            | (
                (PendingConfirmation.status == confirmations_service.STATUS_PENDING)
                & (PendingConfirmation.expires_at <= moment)
            ),
        )
    return facts


async def evaluate_tenant(
    session: AsyncSession, tenant_id, *, now: datetime | None = None
) -> tuple[Facts, Thresholds, list[RuleResult]]:
    th = Thresholds.from_settings()
    facts = await collect_facts(session, tenant_id, th=th, now=now)
    return facts, th, evaluate(facts, th)


def _timeline(rows: list[tuple[str, datetime]], *, now: datetime, window_seconds: int) -> list[dict[str, Any]]:
    """Finished runs per time slice, oldest first."""
    width = window_seconds / TIMELINE_BUCKETS
    start = now - timedelta(seconds=window_seconds)
    buckets = [
        {
            "start": (start + timedelta(seconds=width * index)).isoformat(),
            runs_service.SUCCEEDED: 0,
            runs_service.FAILED: 0,
            runs_service.INTERRUPTED: 0,
        }
        for index in range(TIMELINE_BUCKETS)
    ]
    for status, stamp in rows:
        moment = _aware(stamp)
        if moment is None or moment < start:
            continue
        index = min(int((moment - start).total_seconds() // width), TIMELINE_BUCKETS - 1)
        if status in buckets[index]:
            buckets[index][status] += 1
    return buckets


def _top_failing_agents(agent_runs: dict[str, dict[str, int]]) -> list[dict[str, Any]]:
    board = []
    for agent, counts in agent_runs.items():
        total = sum(counts.values())
        bad = counts.get(runs_service.FAILED, 0) + counts.get(runs_service.INTERRUPTED, 0)
        if bad:
            board.append(
                {
                    "agent": agent,
                    "total": total,
                    "failed": counts.get(runs_service.FAILED, 0),
                    "interrupted": counts.get(runs_service.INTERRUPTED, 0),
                    "failure_rate": round(counts.get(runs_service.FAILED, 0) / total, 4),
                }
            )
    board.sort(key=lambda item: (item["failed"] + item["interrupted"], item["failure_rate"]), reverse=True)
    return board[:5]


async def dashboard(session: AsyncSession, tenant_id, *, now: datetime | None = None) -> dict[str, Any]:
    """The board: the alert states next to the numbers they are made of."""
    moment = now or datetime.now(UTC)
    facts, th, results = await evaluate_tenant(session, tenant_id, now=moment)
    since = moment - timedelta(seconds=th.window_seconds)

    rows = (
        await session.execute(
            select(PlatformRun.status, PlatformRun.updated_at)
            .where(
                PlatformRun.tenant_id == tenant_id,
                PlatformRun.status.in_(tuple(runs_service.EXECUTED)),
                PlatformRun.updated_at >= since,
            )
            .order_by(PlatformRun.updated_at.desc())
            .limit(TIMELINE_ROW_LIMIT)
        )
    ).all()

    snap = facts.budget
    budget_view: dict[str, Any] = {"enabled": snap is not None and snap.limit > 0}
    if snap is not None and snap.limit > 0:
        budget_view |= {
            "limit": snap.limit,
            "charged": snap.charged,
            "reserved": snap.reserved,
            "available": snap.available,
            "ratio": round((snap.charged + snap.reserved) / snap.limit, 4),
            "window_hours": snap.window_hours,
        }

    return {
        "generated_at": moment.isoformat(),
        "window_seconds": th.window_seconds,
        "state": overall_state(results),
        "alerts": [result.as_dict() for result in results],
        "budget": budget_view,
        "runs": {
            "finished": facts.finished,
            "by_status": {
                status: facts.run_counts.get(status, 0)
                for status in (runs_service.SUCCEEDED, runs_service.FAILED, runs_service.INTERRUPTED)
            },
            "in_flight": {
                status: facts.in_flight.get(status, 0) for status in (runs_service.QUEUED, runs_service.RUNNING)
            },
            "failure_rate": round(facts.failed / facts.finished, 4) if facts.finished else None,
            "timeline": _timeline(
                [(status, stamp) for status, stamp in rows], now=moment, window_seconds=th.window_seconds
            ),
            "timeline_truncated": len(rows) >= TIMELINE_ROW_LIMIT,
            "top_failing_agents": _top_failing_agents(facts.agent_runs),
        },
        "confirmations": {
            "total": facts.confirmation_total,
            "by_status": dict(sorted(facts.confirmation_counts.items())),
            "timed_out": facts.confirmation_timed_out,
            "send_failed": facts.card_send_failed,
            "timeout_rate": (
                round(facts.confirmation_timed_out / facts.confirmation_total, 4) if facts.confirmation_total else None
            ),
        },
    }
