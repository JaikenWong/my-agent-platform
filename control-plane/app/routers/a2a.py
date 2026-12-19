"""Authenticated, text-only A2A HTTP binding over the existing DeerFlow queue."""

import asyncio
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.session import SESSION_COOKIE
from app.config import settings
from app.db import get_session
from app.models import Agent, AuditLog, PlatformRun
from app.security import PlatformPrincipal, require_permission
from app.services import budget, native, runs
from app.services.tenants import resolve_tenant_id

PREFIX = "/platform/v1/agents/{name}/a2a"
Reader = Annotated[PlatformPrincipal, Depends(require_permission("a2a:read"))]
Writer = Annotated[PlatformPrincipal, Depends(require_permission("a2a:write"))]
DB = Annotated[AsyncSession, Depends(get_session)]
STATES = {
    runs.QUEUED: "SUBMITTED",
    runs.RUNNING: "WORKING",
    runs.PAUSED: "INPUT_REQUIRED",
    runs.SUCCEEDED: "COMPLETED",
    runs.FAILED: "FAILED",
    runs.INTERRUPTED: "FAILED",
    runs.CANCELED: "CANCELED",
}


def _check_request(request: Request):
    if request.headers.get("A2A-Version", "1.0") != "1.0":
        raise HTTPException(400, "当前接口只支持 A2A 1.0。")
    origin = request.headers.get("origin")
    if origin and origin != (settings.public_url or str(request.base_url)).rstrip("/"):
        raise HTTPException(403, "A2A 仅允许从平台自身的浏览器来源访问。")


router = APIRouter(prefix=PREFIX, tags=["a2a"], dependencies=[Depends(_check_request)])


class TextPart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=16000, pattern=r"\S")


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")

    messageId: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9._:-]+$")
    role: Literal["ROLE_USER"]
    parts: list[TextPart] = Field(min_length=1, max_length=1)


class Configuration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    returnImmediately: bool = False
    acceptedOutputModes: list[str] = Field(default_factory=list)


class Send(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: Message
    configuration: Configuration = Field(default_factory=Configuration)


async def _published(db, user, name, *, lock=False):
    tenant = await resolve_tenant_id(db, user.tenant_slug)
    query = select(Agent).where(
        Agent.tenant_id == tenant,
        Agent.name == name,
        Agent.status == "published",
        Agent.deerflow_owner_user_id == user.deerflow_user_id,
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    agent = await db.scalar(query)
    if not agent or not agent.deerflow_agent_name or native.selected(agent):
        raise HTTPException(404, "仅支持当前用户已发布的 DeerFlow Agent。")
    return agent


@router.get("/.well-known/agent-card.json")
async def card(name: str, request: Request, principal: Reader, session: DB):
    agent = await _published(session, principal, name)
    title = (agent.definition.get("display_name") or "").strip() or name
    if not settings.public_url and settings.identity_provider != "dev":
        raise HTTPException(503, "请先配置 PLATFORM_PUBLIC_URL，供 A2A 客户端访问。")
    base = (settings.public_url or str(request.base_url)).rstrip("/")
    description = agent.definition.get("description") or f"向{title}提交单轮文本任务"
    data = {
        "name": title,
        "description": description,
        "version": str(agent.version),
        "supportedInterfaces": [
            {"url": base + PREFIX.format(name=name), "protocolBinding": "HTTP+JSON", "protocolVersion": "1.0"}
        ],
        "capabilities": {"streaming": False, "pushNotifications": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [{"id": name, "name": title, "description": description, "tags": ["deerflow"]}],
    }
    if settings.identity_provider != "dev":
        data["securitySchemes"] = {"session": {"apiKeySecurityScheme": {"location": "cookie", "name": SESSION_COOKIE}}}
        data["securityRequirements"] = [{"schemes": {"session": {"list": []}}}]
    return JSONResponse(data, headers={"Cache-Control": "private, no-store"})


def _audit_retry(db, agent, key):
    db.add(
        AuditLog(
            tenant_id=agent.tenant_id,
            resource_type="a2a_task",
            resource_id=str(key),
            action="a2a.deduplicated",
            detail={"actor": agent.deerflow_owner_user_id, "version": agent.version},
        )
    )


def _task(row):
    key = str(row.id)
    task = {"id": key, "contextId": key, "status": {"state": "TASK_STATE_" + STATES[row.status]}}
    if row.status == runs.SUCCEEDED and row.reply:
        task["artifacts"] = [{"artifactId": key, "parts": [{"text": row.reply}]}]
    if row.status in (runs.INTERRUPTED, runs.FAILED):
        reason = (
            "执行中断，请先核对副作用，再决定是否重试。"
            if row.status == runs.INTERRUPTED
            else "运行失败，请在平台查询运行详情。"
        )
        task["status"]["message"] = {"role": "ROLE_AGENT", "messageId": key, "parts": [{"text": reason}]}
    return task


def _response(data):
    return JSONResponse(data, media_type="application/a2a+json", headers={"Cache-Control": "no-store"})


async def _lookup(db, user, name, task_id, *, lock=False):
    tenant = await resolve_tenant_id(db, user.tenant_slug)
    query = (
        select(PlatformRun)
        .where(
            PlatformRun.tenant_id == tenant,
            PlatformRun.agent_name == name,
            PlatformRun.id == task_id,
            PlatformRun.deerflow_user_id == user.deerflow_user_id,
            PlatformRun.a2a_message_id.is_not(None),
        )
        .execution_options(populate_existing=True)
    )
    row = await db.scalar(query.with_for_update() if lock else query)
    if not row:
        raise HTTPException(404, "当前用户没有该 A2A 任务。")
    return row


@router.post("/message:send")
async def send(name: str, body: Send, request: Request, principal: Writer, session: DB):
    modes = body.configuration.acceptedOutputModes
    if modes and not set(modes).intersection({"text/plain", "text/*", "*/*"}):
        raise HTTPException(400, "该 Agent 仅返回 text/plain 文本。")
    key, text = body.message.messageId, body.message.parts[0].text
    # Lock the publication before deduplication and reservation across replicas.
    agent = await _published(session, principal, name, lock=True)
    row = await session.scalar(
        select(PlatformRun).where(
            PlatformRun.tenant_id == agent.tenant_id,
            PlatformRun.agent_id == agent.id,
            PlatformRun.deerflow_user_id == principal.deerflow_user_id,
            PlatformRun.a2a_message_id == key,
        )
    )
    if row:
        if row.message != text:
            raise HTTPException(409, "该 messageId 已用于另一条消息。请为新任务使用新的 ID。")
        _audit_retry(session, agent, row.id)
        await session.commit()
    else:
        row = await runs.submit(
            session,
            tenant_id=agent.tenant_id,
            agent=agent,
            deerflow_user_id=principal.deerflow_user_id,
            message=text,
            a2a_message_id=key,
            trace_id=getattr(request.state, "trace_id", None),
        )
    if not body.configuration.returnImmediately:
        for _ in range(120):
            if row.status in runs.TERMINAL or row.status == runs.PAUSED:
                break
            await asyncio.sleep(0.5)
            row = await _lookup(session, principal, name, row.id)
            await session.commit()
        if row.status not in runs.TERMINAL and row.status != runs.PAUSED:
            raise HTTPException(504, f"任务 {row.id} 仍在执行，请查询任务状态或用原 messageId 重试。")
    return _response({"task": _task(row)})


@router.get("/tasks/{task_id}")
async def get_task(name: str, task_id: UUID, principal: Reader, session: DB):
    return _response(_task(await _lookup(session, principal, name, task_id)))


@router.post("/tasks/{task_id}:cancel")
async def cancel(name: str, task_id: UUID, principal: Writer, session: DB):
    row = await _lookup(session, principal, name, task_id, lock=True)
    if row.status == runs.CANCELED:
        return _response(_task(row))
    if row.status != runs.QUEUED:
        raise HTTPException(409, "任务已被领取或结束，平台无法保证停止已开始的操作。")
    await budget.release(
        session, tenant_id=row.tenant_id, key=budget.run_key(row.id), reason="A2A canceled before dispatch"
    )
    row.status = runs.CANCELED
    session.add(
        AuditLog(
            tenant_id=row.tenant_id,
            resource_type="a2a_task",
            resource_id=str(row.id),
            action="a2a.cancel",
            detail={"actor": principal.deerflow_user_id},
        )
    )
    await runs.append_event(session, row, "run.canceled")
    return _response(_task(row))
