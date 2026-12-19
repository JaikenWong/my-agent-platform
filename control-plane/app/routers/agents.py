"""Platform agent management API."""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import get_session
from app.deerflow.client import DeerFlowClient, DeerFlowError
from app.models import Agent, AgentVersion, AuditLog
from app.auth.roles import can
from app.schemas import (
    AgentDefinition,
    AgentRecord,
    AuthzConfig,
    AuthzUpdate,
    ChatRequest,
    ChatResponse,
    ConfirmationConfig,
    ConfirmationUpdate,
)
from app.security import PlatformPrincipal, get_principal, require_permission
from app.services import authz as authz_service
from app.services import budget, native, runs
from app.services import confirmations as confirm_service
from app.services.agents import AgentServiceError, BindingError, archive, create_draft, publish
from app.services.conversation import ConversationError, run_conversation
from app.services.tenants import resolve_tenant_id

router = APIRouter(prefix="/platform/v1", tags=["agents"])


def _client(principal: PlatformPrincipal, owner_user_id: str | None = None) -> DeerFlowClient:
    token = os.environ.get("DEER_FLOW_INTERNAL_AUTH_TOKEN", "")
    if not token:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="DEER_FLOW_INTERNAL_AUTH_TOKEN is not configured on the control plane",
        )
    return DeerFlowClient.for_owner(
        settings.deerflow_base_url,
        internal_token=token,
        owner_user_id=owner_user_id or principal.deerflow_user_id,
        timeout=settings.deerflow_timeout_seconds,
        run_timeout=settings.deerflow_run_timeout_seconds,
        service_email=settings.deerflow_service_email,
        service_password=settings.deerflow_service_password,
    )


def _to_record(agent: Agent) -> AgentRecord:
    return AgentRecord(
        id=str(agent.id),
        tenant_id=str(agent.tenant_id),
        name=agent.name,
        version=agent.version,
        status=agent.status,  # type: ignore[arg-type]
        visibility=agent.visibility,  # type: ignore[arg-type]
        definition=AgentDefinition.model_validate(agent.definition),
        deerflow_agent_name=agent.deerflow_agent_name,
        published_at=agent.published_at.isoformat() if agent.published_at else None,
        created_at=agent.created_at.isoformat(),
        updated_at=agent.updated_at.isoformat(),
    )


async def _find_agent(session: AsyncSession, principal: PlatformPrincipal, name: str, *, lock=False) -> Agent:
    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    query = select(Agent).where(Agent.tenant_id == tenant_id, Agent.name == name)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    agent = await session.scalar(query)
    if agent is None or not native.visible(agent, principal):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"agent {name!r} not found")
    return agent


def _require_confirmation_write(principal: PlatformPrincipal) -> None:
    """Changing which tools need a human click is a governance act, not an edit."""
    if not can(principal.role, "confirmations:write"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"the role {principal.role!r} is not allowed to confirmations:write, "
                "so it cannot change an agent's tool confirmation policy"
            ),
        )


def _require_authz_write(principal: PlatformPrincipal) -> None:
    """Changing which tools a channel user may call is a governance act."""
    if not can(principal.role, "authz:write"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"the role {principal.role!r} is not allowed to authz:write, "
                "so it cannot change an agent's runtime authorization policy"
            ),
        )


@router.post("/agents", response_model=AgentRecord, status_code=status.HTTP_201_CREATED)
async def create_agent(
    definition: AgentDefinition,
    principal: PlatformPrincipal = Depends(require_permission("agents:write")),
    session: AsyncSession = Depends(get_session),
) -> AgentRecord:
    """Create a draft agent. Publishing is a separate, explicit step."""
    if definition.confirmation is not None:
        _require_confirmation_write(principal)
    if definition.authz is not None:
        _require_authz_write(principal)
    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    native_owner = None
    if definition.runtime and definition.runtime.harness != "deerflow":
        await native.require_target(session, tenant_id, definition, principal)
        native_owner = principal.deerflow_user_id
    try:
        agent = await create_draft(
            session,
            native_owner=native_owner,
            tenant_id=tenant_id,
            actor_id=None,
            definition=definition,
        )
    except AgentServiceError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return _to_record(agent)


@router.get("/agents", response_model=list[AgentRecord])
async def list_agents(
    principal: PlatformPrincipal = Depends(require_permission("agents:read")),
    session: AsyncSession = Depends(get_session),
) -> list[AgentRecord]:
    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    result = await session.scalars(
        select(Agent).where(Agent.tenant_id == tenant_id).order_by(Agent.name)
    )
    return [_to_record(a) for a in result if native.visible(a, principal)]


@router.get("/agents/{name}", response_model=AgentRecord)
async def get_agent(
    name: str,
    principal: PlatformPrincipal = Depends(require_permission("agents:read")),
    session: AsyncSession = Depends(get_session),
) -> AgentRecord:
    return _to_record(await _find_agent(session, principal, name))


@router.put("/agents/{name}", response_model=AgentRecord)
async def update_agent(
    name: str,
    definition: AgentDefinition,
    principal: PlatformPrincipal = Depends(require_permission("agents:write")),
    session: AsyncSession = Depends(get_session),
    expected_version: int | None = None,
) -> AgentRecord:
    """Update an agent definition and re-publish it to DeerFlow.

    The name is the stable identifier and cannot change. Every other field,
    including the MCP and skill bindings, can. The updated definition is
    validated against the catalogs before it is published, so a binding that
    cannot take effect is reported instead of silently ignored.
    """
    agent = await _find_agent(session, principal, name, lock=True)
    return await _apply_revision(session, agent, definition, principal, expected_version)


def _check_version(agent: Agent, expected_version: int | None) -> None:
    if expected_version is not None and expected_version != agent.version:
        raise HTTPException(409, "当前版本已改变，请刷新后重新核对差异。")


async def _apply_revision(session, agent, definition, principal, expected_version, restored_from=None):
    _check_version(agent, expected_version)
    if agent.status == "archived":
        raise HTTPException(409, "已归档的 Agent 不可修改。")

    if definition.name != agent.name:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="the agent name cannot be changed",
        )

    original = AgentDefinition.model_validate(agent.definition)
    old_framework = original.runtime.harness if original.runtime else "deerflow"
    new_framework = definition.runtime.harness if definition.runtime else "deerflow"
    if new_framework != old_framework:
        raise HTTPException(409, "请创建新 Agent 切换框架，已有会话不会跨框架迁移。")
    if native.selected(agent):
        native.check_writer(principal)

    if definition.confirmation != confirm_service.read_config(agent).confirmation:
        _require_confirmation_write(principal)
    if definition.authz != authz_service.read_config(agent).authz:
        _require_authz_write(principal)

    payload = definition.model_dump(mode="json")
    agent.definition = payload
    agent.version = (agent.version or 1) + 1
    agent.visibility = definition.visibility
    session.add(
        AgentVersion(
            agent_id=agent.id,
            version=agent.version,
            definition=payload,
            created_by=None,
        )
    )
    session.add(AuditLog(
        tenant_id=agent.tenant_id, resource_type="agent", resource_id=str(agent.id),
        action="agent.restore" if restored_from else "agent.revise",
        detail={"actor": principal.user_id, "version": agent.version, "restored_from": restored_from},
    ))
    if native.selected(agent):
        return _to_record(await native.publish(session, agent, principal))

    # Publish in the same transaction as the new snapshot. A rejected revision
    # must never leave the directory claiming a version the gateway did not apply.
    owner = getattr(agent, "deerflow_owner_user_id", None)
    client = _client(principal, owner) if owner else _client(principal)
    try:
        agent = await publish(session, agent=agent, client=client, actor_id=None, revision=True)
    except AgentServiceError as exc:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    finally:
        await client.aclose()
    return _to_record(agent)

@router.post("/agents/{name}/publish", response_model=AgentRecord)
async def publish_agent(
    name: str,
    request: Request,
    principal: PlatformPrincipal = Depends(require_permission("agents:publish")),
    session: AsyncSession = Depends(get_session),
) -> AgentRecord:
    agent = await _find_agent(session, principal, name)

    if native.selected(agent):
        await session.refresh(agent, with_for_update=True)
        if agent.status == "archived":
            raise HTTPException(409, "已归档的 Agent 不可发布。")
        return _to_record(await native.publish(session, agent, principal))
    client = _client(principal)
    client.trace_id = getattr(request.state, "trace_id", None)
    try:
        agent = await publish(session, agent=agent, client=client, actor_id=None)
    except BindingError as exc:
        # The definition points at something that cannot take effect. The
        # caller has to fix the definition, so this is not a gateway error.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except AgentServiceError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    finally:
        await client.aclose()
    return _to_record(agent)



async def _collect_trace(
    session: AsyncSession,
    client: DeerFlowClient,
    request: Request,
    principal: PlatformPrincipal,
    agent: Agent,
    thread_id: str,
) -> None:
    """Record the DeerFlow side of the run under the request trace id."""
    from app.services.tracing import collect_run_trace

    trace_id = getattr(request.state, "trace_id", None)
    if not trace_id:
        return
    try:
        tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
        await collect_run_trace(
            session,
            client,
            trace_id=trace_id,
            tenant_id=tenant_id,
            agent_id=agent.id,
            agent_name=agent.name,
            thread_id=thread_id,
        )
        await session.commit()
    except Exception:  # noqa: BLE001 - observability must not break a chat
        await session.rollback()
@router.post("/agents/{name}/chat", response_model=ChatResponse)
async def chat_with_agent(
    name: str,
    body: ChatRequest,
    request: Request,
    principal: PlatformPrincipal = Depends(require_permission("agents:read")),
    session: AsyncSession = Depends(get_session),
) -> ChatResponse:
    """Run a real conversation with a published agent.

    The agent definition lives in the platform; the execution happens in the
    DeerFlow Gateway, which selects the agent through its assistant_id.
    """
    agent = await _find_agent(session, principal, name)
    if native.selected(agent):
        row = await native.submit(session, agent, principal, body, getattr(request.state, "trace_id", None))
        # Keep the synchronous API compatible. The run remains durable on disconnect.
        for _ in range(150):
            await asyncio.sleep(0.5)
            await session.refresh(row)
            await session.commit()
            if row.status in runs.TERMINAL:
                if row.status != runs.SUCCEEDED:
                    raise HTTPException(502, row.error or "独立运行时执行失败")
                return ChatResponse(status=row.status, thread_id=row.thread_id, reply=row.reply)
        raise HTTPException(504, f"任务 {row.id} 仍在后台执行，请查询任务状态，不要重复提交。")
    if agent.status != "published" or not agent.deerflow_agent_name:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"agent {name!r} is not published; publish it before starting a conversation",
        )

    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    # The synchronous chat spends budget like a queued run does, so it
    # reserves first. No run row backs it: the key is its own, and a
    # reservation whose process dies is settled by the reaper after its expiry.
    budget_key = f"chat:{uuid.uuid4()}"
    await budget.reserve(session, tenant_id=tenant_id, key=budget_key, thread_id=body.thread_id)
    await session.commit()

    # Published agents live in the publisher's DeerFlow bucket. Console chat
    # has to use that owner id, the same way a queued run does, otherwise the
    # gateway answers 422 Agent not found for a teammate's login.
    client = _client(principal, agent.deerflow_owner_user_id)
    # Pass our trace id down so the run, its runtime events and the audit spans
    # all land on the same chain as this request.
    client.trace_id = getattr(request.state, "trace_id", None)
    try:
        await budget.begin_dispatch(session, tenant_id=tenant_id, key=budget_key, thread_id=body.thread_id)
        await session.commit()
        outcome = await run_conversation(
            client,
            agent_name=agent.deerflow_agent_name,
            message=body.message,
            thread_id=body.thread_id,
        )
        await budget.settle_conversation(
            session,
            client=client,
            tenant_id=tenant_id,
            agent_id=agent.id,
            key=budget_key,
            thread_id=outcome["thread_id"],
        )
        await session.commit()
        await _collect_trace(session, client, request, principal, agent, outcome["thread_id"])
    except ConversationError as exc:
        # A failed run still has runtime events worth keeping, so the trace is
        # collected before the error is reported.
        await budget.settle_conversation(
            session,
            client=client,
            tenant_id=tenant_id,
            agent_id=agent.id,
            key=budget_key,
            thread_id=exc.thread_id or body.thread_id,
            dispatched=exc.dispatched,
            failed=True,
            reason=str(exc)[:500],
        )
        await session.commit()
        if exc.thread_id:
            await _collect_trace(session, client, request, principal, agent, exc.thread_id)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    finally:
        await client.aclose()

    return ChatResponse(
        thread_id=outcome["thread_id"],
        status=outcome["status"],
        reply=outcome["reply"],
        error=outcome["error"],
    )


@router.delete("/agents/{name}", response_model=AgentRecord)
async def archive_agent(
    name: str,
    principal: PlatformPrincipal = Depends(require_permission("agents:write")),
    session: AsyncSession = Depends(get_session),
) -> AgentRecord:
    agent = await _find_agent(session, principal, name)

    if native.selected(agent):
        await session.refresh(agent, with_for_update=True)
        return _to_record(await native.publish(session, agent, principal, archive=True))
    client = _client(principal)
    try:
        agent = await archive(session, agent=agent, client=client, actor_id=None)
    except AgentServiceError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    finally:
        await client.aclose()
    return _to_record(agent)


@router.get("/runtime/targets")
async def runtime_targets(
    principal: PlatformPrincipal = Depends(require_permission("runtime:read")),
    session: AsyncSession = Depends(get_session),
):
    """Only expose the current tenant's opt-in native profiles."""
    tenant = await resolve_tenant_id(session, principal.tenant_slug)
    worker = await native.slot(session, tenant)
    return {"can_write": can(principal.role, "runtime:write"), "native": worker.targets if worker else None}


@router.get("/runtime/tool-groups")
async def list_tool_groups(
    principal: PlatformPrincipal = Depends(require_permission("catalog:read")),
) -> dict[str, Any]:
    """Proxy the DeerFlow tool-group catalog so the console has one source.

    This is the live runtime view. The platform-managed catalog lives under
    /platform/v1/catalog and is what the platform pushes to DeerFlow.
    """
    client = _client(principal)
    try:
        groups = await client.list_tool_groups()
    except DeerFlowError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    finally:
        await client.aclose()
    return {"tool_groups": groups}


@router.get("/runtime/models")
async def list_models(
    principal: PlatformPrincipal = Depends(require_permission("catalog:read")),
) -> dict[str, Any]:
    client = _client(principal)
    try:
        models = await client.list_models()
    except DeerFlowError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    finally:
        await client.aclose()
    return {"models": models}


@router.get("/agents/{name}/confirmation", response_model=ConfirmationConfig)
async def get_confirmation(
    name: str,
    principal: PlatformPrincipal = Depends(require_permission("agents:read")),
    session: AsyncSession = Depends(get_session),
) -> ConfirmationConfig:
    """The tool-confirmation policy of one agent, with the platform defaults."""
    return confirm_service.read_config(await _find_agent(session, principal, name))


@router.put("/agents/{name}/confirmation", response_model=ConfirmationConfig)
async def put_confirmation(
    name: str,
    body: ConfirmationUpdate,
    principal: PlatformPrincipal = Depends(require_permission("confirmations:write")),
    session: AsyncSession = Depends(get_session),
    expected_version: int | None = None,
) -> ConfirmationConfig:
    """Replace the tool-confirmation policy (``confirmation: null`` switches it off).

    The policy is platform-owned and is read from the database by every
    check, so it takes effect without republishing the agent to DeerFlow.
    """
    agent = await _find_agent(session, principal, name, lock=True)
    _check_version(agent, expected_version)
    if agent.status == "archived":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"agent {name!r} is archived; its confirmation policy can no longer be changed",
        )
    if native.selected(agent):
        raise HTTPException(409, "该策略需要 DeerFlow 网关。")
    agent = await confirm_service.update_policy(
        session, agent=agent, policy=body.confirmation, actor_id=None
    )
    return confirm_service.read_config(agent)


@router.get("/agents/{name}/authz", response_model=AuthzConfig)
async def get_authz(
    name: str,
    principal: PlatformPrincipal = Depends(require_permission("agents:read")),
    session: AsyncSession = Depends(get_session),
) -> AuthzConfig:
    """The runtime authorization policy of one agent."""
    return authz_service.read_config(await _find_agent(session, principal, name))


@router.put("/agents/{name}/authz", response_model=AuthzConfig)
async def put_authz(
    name: str,
    body: AuthzUpdate,
    principal: PlatformPrincipal = Depends(require_permission("authz:write")),
    session: AsyncSession = Depends(get_session),
    expected_version: int | None = None,
) -> AuthzConfig:
    """Replace the runtime authz policy (``authz: null`` switches it off).

    Platform-owned and never projected; every check reads the database, so
    the change takes effect without republishing to DeerFlow.
    """
    agent = await _find_agent(session, principal, name, lock=True)
    _check_version(agent, expected_version)
    if agent.status == "archived":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"agent {name!r} is archived; its authz policy can no longer be changed",
        )
    if native.selected(agent):
        raise HTTPException(409, "该策略需要 DeerFlow 网关。")
    agent = await authz_service.update_policy(
        session, agent=agent, policy=body.authz, actor_id=None
    )
    return authz_service.read_config(agent)


@router.get("/agents/{name}/versions")
async def list_versions(
    name: str,
    principal: PlatformPrincipal = Depends(require_permission("agents:read")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    agent = await _find_agent(session, principal, name)
    return {
        "agent_id": str(agent.id),
        "current_version": agent.version,
        "versions": list(await session.scalars(
            select(AgentVersion.version).where(AgentVersion.agent_id == agent.id).order_by(AgentVersion.version.desc())
        )),
    }


async def _snapshot(session, agent, version):
    row = await session.scalar(select(AgentVersion).where(
        AgentVersion.agent_id == agent.id, AgentVersion.version == version
    ))
    if row is None:
        raise HTTPException(404, "该 Agent 没有这个历史版本。")
    return row


@router.get("/agents/{name}/versions/{version}")
async def get_version(
    name: str,
    version: int,
    principal: Annotated[PlatformPrincipal, Depends(require_permission("versions:read"))],
    session: Annotated[AsyncSession, Depends(get_session)],
):
    agent = await _find_agent(session, principal, name)
    snapshot = await _snapshot(session, agent, version)
    return {
        "version": snapshot.version, "created_at": snapshot.created_at,
        "definition": snapshot.definition, "current_version": agent.version,
    }


@router.post("/agents/{name}/versions/{version}/restore", response_model=AgentRecord)
async def restore_version(
    name: str,
    version: int,
    expected_version: int,
    principal: Annotated[PlatformPrincipal, Depends(require_permission("versions:write"))],
    session: Annotated[AsyncSession, Depends(get_session)],
):
    """Revalidate the immutable snapshot, then publish a new monotonically increasing revision."""
    agent = await _find_agent(session, principal, name, lock=True)
    if version >= agent.version:
        raise HTTPException(409, "请选择早于当前版本的快照。")
    snapshot = await _snapshot(session, agent, version)
    try:
        definition = AgentDefinition.model_validate(snapshot.definition)
    except ValidationError as exc:
        raise HTTPException(409, "历史版本与当前定义规范不兼容，请检查配置后重新发布。") from exc
    return await _apply_revision(session, agent, definition, principal, expected_version, restored_from=version)
