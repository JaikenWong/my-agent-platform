"""Admission and accounting for opt-in, private DSH and Pi runs.

Only the dedicated tenant worker can claim these queue states. The control
plane has no model credential, Docker socket or executable supplied by a user.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import func, or_, select

from app.auth.roles import can
from app.models import Agent, AuditLog, NativeRunner, PlatformRun, Tenant
from app.schemas import AgentDefinition
from app.services import budget, runs, usage

LEASE = timedelta(seconds=45)
WAIT = timedelta(seconds=120)


def selected(agent):
    definition = getattr(agent, "definition", None) or {}
    return (definition.get("runtime") or {}).get("harness", "deerflow") != "deerflow"


def visible(agent, principal):
    return not selected(agent) or agent.deerflow_owner_user_id == principal.deerflow_user_id


def check_writer(principal):
    if not can(principal.role, "runtime:write"):
        raise HTTPException(403, "当前角色没有 runtime:write 权限，无法配置或运行独立执行框架。")


async def slot(session, tenant_id, *, lock=False):
    stmt = select(NativeRunner).where(NativeRunner.tenant_id == tenant_id, NativeRunner.expires_at > func.now())
    return await session.scalar(stmt.with_for_update() if lock else stmt)


def supported(definition, worker):
    runtime = definition.runtime
    return bool(
        worker
        and runtime.harness in worker.targets["harnesses"]
        and runtime.sandbox in worker.targets["sandboxes"]
        and definition.model.ref == worker.targets["model"]
    )


async def require_target(session, tenant, definition, principal):
    check_writer(principal)
    worker = await slot(session, tenant)
    if not worker:
        raise HTTPException(503, "该租户的对话执行进程未连接，请联系管理员。")
    if not supported(definition, worker):
        raise HTTPException(409, "所选框架、工具环境或模型未获当前执行进程授权。")
    return worker


async def publish(session, agent, principal, *, archive=False):
    check_writer(principal)
    if not archive:
        definition = AgentDefinition.model_validate(agent.definition)
        await require_target(session, agent.tenant_id, definition, principal)
        agent.published_at = datetime.now(UTC)
    agent.status = "archived" if archive else "published"
    session.add(
        AuditLog(
            tenant_id=agent.tenant_id,
            resource_type="agent",
            resource_id=str(agent.id),
            action="agent.archive" if archive else "agent.publish",
            detail={"actor": principal.user_id, "version": agent.version, "runtime": agent.definition["runtime"]},
        )
    )
    await session.commit()
    await session.refresh(agent)
    return agent


async def submit(session, agent, principal, body, trace_id):
    # Serialise conversation admission against version changes and other turns.
    await session.refresh(agent, with_for_update=True)
    if not visible(agent, principal) or agent.status != "published":
        raise HTTPException(409, "该 Agent 未发布或已归档。")
    definition = AgentDefinition.model_validate(agent.definition)
    worker = await require_target(session, agent.tenant_id, definition, principal)
    runtime = definition.runtime
    if len(body.message) > 16000:
        raise HTTPException(422, "单条消息不能超过 16000 字。")
    target = {
        "harness": runtime.harness,
        "sandbox": runtime.sandbox,
        "version": agent.version,
        "model": definition.model.ref,
        "billing": worker.targets.get("billing"),
        "build": worker.targets["harnesses"][runtime.harness],
        "sandbox_image": worker.targets.get("sandbox_image") if runtime.sandbox == "docker" else None,
    }
    thread = body.thread_id or "native-" + uuid.uuid4().hex
    if body.thread_id:
        previous = await session.scalar(
            select(PlatformRun)
            .where(
                PlatformRun.tenant_id == agent.tenant_id,
                PlatformRun.agent_id == agent.id,
                PlatformRun.deerflow_user_id == principal.deerflow_user_id,
                PlatformRun.thread_id == thread,
            )
            .order_by(PlatformRun.created_at.desc())
            .limit(1)
        )
        if not previous or not previous.native_target:
            raise HTTPException(404, "会话不存在或无权访问。")
        if any(previous.native_target.get(k) != value for k, value in target.items()):
            raise HTTPException(409, "Agent 版本或执行环境已改变，请开始新会话。")
        if previous.status not in runs.TERMINAL:
            raise HTTPException(409, "上一轮尚未结束，请稍后再试。")
    return await runs.submit(
        session,
        agent=agent,
        tenant_id=agent.tenant_id,
        deerflow_user_id=principal.deerflow_user_id,
        thread_id=thread,
        message=body.message,
        native_target=target,
        trace_id=trace_id or uuid.uuid4().hex,
    )


class LeaseLost(Exception):
    pass


async def register(session, tenant, token, targets):
    await session.scalar(select(Tenant.id).where(Tenant.id == tenant).with_for_update())
    if await slot(session, tenant, lock=True):
        raise LeaseLost("该租户已有在线运行时")
    now = await session.scalar(select(func.now()))
    await session.merge(NativeRunner(tenant_id=tenant, token=token, targets=targets, expires_at=now + LEASE))


async def renew(session, tenant, token, run_id=None):
    worker = await slot(session, tenant, lock=True)
    if not worker or worker.token != token:
        raise LeaseLost("对话进程租约已失效")
    now = await session.scalar(select(func.now()))
    worker.expires_at = now + LEASE
    if run_id is None:
        return worker
    row = await session.scalar(
        select(PlatformRun)
        .where(
            PlatformRun.id == run_id,
            PlatformRun.tenant_id == tenant,
            PlatformRun.status == runs.NATIVE_RUNNING,
            PlatformRun.lease_owner == str(token),
            PlatformRun.lease_expires_at > func.now(),
        )
        .with_for_update()
    )
    if not row:
        raise LeaseLost("任务租约已失效")
    row.lease_expires_at = worker.expires_at
    return row


async def claim(session, tenant, token):
    worker = await renew(session, tenant, token)
    run = await session.scalar(
        select(PlatformRun)
        .where(PlatformRun.tenant_id == tenant, PlatformRun.status == runs.NATIVE_QUEUED)
        .order_by(PlatformRun.created_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if not run:
        await session.commit()
        return None
    agent = await session.get(Agent, run.agent_id)
    target = run.native_target
    key = budget.run_key(run.id)
    definition = AgentDefinition.model_validate(agent.definition)
    now = await session.scalar(select(func.now()))
    if (
        agent.status != "published"
        or agent.tenant_id != tenant
        or agent.deerflow_owner_user_id != run.deerflow_user_id
        or agent.version != target["version"]
        or run.created_at + WAIT <= now
        or worker.targets.get("billing") != target.get("billing")
        or not supported(definition, worker)
        or (target["sandbox"] == "docker" and worker.targets.get("sandbox_image") != target.get("sandbox_image"))
        or worker.targets["harnesses"].get(target["harness"]) != target["build"]
    ):
        await budget.release(session, tenant_id=tenant, key=key)
        await runs.mark_failed(session, run, error="等待超时或已发布配置发生变化，未调用模型。")
        return None
    previous = list(
        await session.scalars(
            select(PlatformRun)
            .where(
                PlatformRun.tenant_id == tenant,
                PlatformRun.agent_id == run.agent_id,
                PlatformRun.deerflow_user_id == run.deerflow_user_id,
                PlatformRun.thread_id == run.thread_id,
                PlatformRun.status == runs.SUCCEEDED,
            )
            .order_by(PlatformRun.created_at.desc())
            .limit(8)
        )
    )
    messages = [{"role": "system", "content": definition.system_prompt}]
    for old in reversed(previous):
        messages.extend([{"role": "user", "content": old.message}, {"role": "assistant", "content": old.reply}])
    messages.append({"role": "user", "content": run.message})
    reservation = await budget.begin_dispatch(session, tenant_id=tenant, key=key, thread_id=run.thread_id)
    if budget.enabled() and (not reservation or reservation.state != budget.RESERVED):
        await runs.mark_failed(session, run, error="预算预留无效，未调用模型。")
        return None
    run.status = runs.NATIVE_RUNNING
    run.lease_owner = str(token)
    run.lease_expires_at = worker.expires_at
    await runs.append_event(session, run, runs.EVENT_STARTED, execution=target)
    return run.id, target, messages


async def finish(session, tenant, token, run_id, result):
    run = await renew(session, tenant, token, run_id)
    key = budget.run_key(run_id)
    run.native_target = {
        **run.native_target,
        "model_calls": result["calls"],
        "tool_calls": result["tools"],
        "steps": result.get("steps", []),
        "duration_ms": result.get("duration_ms"),
        "usage": result["usage"],
    }
    if result["usage"] is not None:
        inputs, outputs = result["usage"]
        await usage.record_thread_usage(
            session,
            tenant_id=tenant,
            agent_id=run.agent_id,
            thread_id=str(run_id),
            input_tokens=inputs,
            output_tokens=outputs,
            model=run.native_target["model"],
            cost=0.0 if run.native_target.get("billing") == "local" else None,
            commit=False,
        )
        await budget.settle_actual(
            session,
            tenant_id=tenant,
            key=key,
            actual_tokens=inputs + outputs,
            outcome=budget.OUTCOME_FAILED if result.get("error") else budget.OUTCOME_COMPLETED,
        )
    else:
        await budget.settle_unknown(
            session,
            tenant_id=tenant,
            key=key,
            outcome=budget.OUTCOME_USAGE_INCOMPLETE,
            reason="native usage unavailable",
        )
    if result.get("error"):
        await runs.mark_failed(session, run, error=result["error"])
    else:
        await runs.mark_succeeded(session, run, thread_id=run.thread_id, reply=result["reply"])


async def sweep(session):
    # append_event commits, so take a fresh lock for each interrupted run.
    now = await session.scalar(select(func.now()))
    for _ in range(10):
        run = await session.scalar(
            select(PlatformRun)
            .where(
                or_(
                    (PlatformRun.status == runs.NATIVE_RUNNING) & (PlatformRun.lease_expires_at <= now),
                    (PlatformRun.status == runs.NATIVE_QUEUED) & (PlatformRun.created_at <= now - WAIT),
                )
            )
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if not run:
            return
        reason = "执行进程离线或排队超时，任务不会自动重放。"
        await budget.settle_unknown(
            session,
            tenant_id=run.tenant_id,
            key=budget.run_key(run.id),
            outcome=budget.OUTCOME_INTERRUPTED,
            reason=reason,
        )
        await runs.mark_interrupted(session, run, reason=reason)
