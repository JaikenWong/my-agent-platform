"""Break down the same cumulative snapshots that feed the tenant quota."""

from collections import defaultdict

from sqlalchemy import String, and_, cast, func, select

from app.models import Agent, PlatformRun, UsageRecord
from app.services import budget


def _empty():
    return dict(records=0, input_tokens=0, output_tokens=0, unknown_costs=0, known_cost=0.0)


async def breakdown(session, tenant_id, viewer):
    # A native snapshot is keyed by run UUID. DeerFlow snapshots are keyed
    # by thread, so never join on thread_id (one row per turn would overcount).
    run_key = UsageRecord.run_id
    if session.get_bind().dialect.name == "sqlite":
        run_key = func.replace(run_key, "-", "")
    usage = (
        select(
            Agent.name,
            Agent.definition["display_name"].as_string().label("title"),
            Agent.visibility,
            Agent.deerflow_owner_user_id.label("owner"),
            PlatformRun.native_target["harness"].as_string().label("harness"),
            PlatformRun.native_target["billing"].as_string().label("billing"),
            UsageRecord.model,
            UsageRecord.input_tokens,
            UsageRecord.output_tokens,
            UsageRecord.cost,
        )
        .select_from(UsageRecord)
        .outerjoin(Agent, and_(Agent.id == UsageRecord.agent_id, Agent.tenant_id == tenant_id))
        .outerjoin(
            PlatformRun,
            and_(
                PlatformRun.tenant_id == tenant_id,
                PlatformRun.agent_id == UsageRecord.agent_id,
                PlatformRun.native_target.is_not(None),
                cast(PlatformRun.id, String) == run_key,
            ),
        )
        .where(UsageRecord.tenant_id == tenant_id, UsageRecord.occurred_at >= budget.window_start())
        .subquery()
    )
    c = usage.c
    keys = [c.name, c.title, c.visibility, c.owner, c.harness, c.billing, c.model]
    rows = await session.execute(
        select(
            *keys,
            func.count().label("records"),
            func.sum(c.input_tokens).label("input_tokens"),
            func.sum(c.output_tokens).label("output_tokens"),
            (func.count() - func.count(c.cost)).label("unknown_costs"),
            func.sum(c.cost).label("known_cost"),
        ).group_by(*keys)
    )

    total = _empty()
    groups = {axis: defaultdict(_empty) for axis in ("agent", "model", "harness")}
    for row in rows:
        hidden = (row.visibility == "private" or row.harness) and row.owner != viewer
        name = None if hidden else row.name
        label = "其他私有 Agent" if hidden else (row.title or name or "未绑定 Agent")
        targets = [total]
        for axis, key, title in (
            ("agent", name, label),
            ("model", row.model, row.model or "未区分模型"),
            ("harness", row.harness or "deerflow", row.harness or "DeerFlow"),
        ):
            entry = groups[axis][key, title]
            entry.update(key=key, label=title)
            targets.append(entry)
        for item in targets:
            item["records"] += row.records
            item["input_tokens"] += row.input_tokens
            item["output_tokens"] += row.output_tokens
            item["unknown_costs"] += 0 if row.billing == "local" else row.unknown_costs
            item["known_cost"] += row.known_cost or 0.0

    def finalize(item):
        if item["records"] == item["unknown_costs"]:
            item["known_cost"] = None
        item["tokens"] = item["input_tokens"] + item["output_tokens"]
        return item

    def order(item):
        return -item["tokens"], item["label"], item["key"] or ""

    return {
        "window_hours": budget.WINDOW_HOURS,
        "total": finalize(total),
        "groups": {axis: sorted(map(finalize, values.values()), key=order) for axis, values in groups.items()},
    }
