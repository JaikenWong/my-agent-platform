"""Platform agent management API."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import get_session
from app.deerflow.client import DeerFlowClient, DeerFlowError
from app.models import Agent
from app.schemas import AgentDefinition, AgentRecord
from app.security import PlatformPrincipal, get_principal
from app.services.agents import AgentServiceError, archive, create_draft, publish

router = APIRouter(prefix="/platform/v1", tags=["agents"])


def _client(principal: PlatformPrincipal) -> DeerFlowClient:
    import os

    token = os.environ.get("DEER_FLOW_INTERNAL_AUTH_TOKEN", "")
    if not token:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="DEER_FLOW_INTERNAL_AUTH_TOKEN is not configured on the control plane",
        )
    return DeerFlowClient.for_owner(
        settings.deerflow_base_url,
        internal_token=token,
        owner_user_id=principal.deerflow_user_id,
        timeout=settings.deerflow_timeout_seconds,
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


@router.post("/agents", response_model=AgentRecord, status_code=status.HTTP_201_CREATED)
async def create_agent(
    definition: AgentDefinition,
    principal: PlatformPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> AgentRecord:
    """Create a draft agent. Publishing is a separate, explicit step."""
    try:
        agent = await create_draft(
            session,
            tenant_id=principal.tenant_slug,
            actor_id=None,
            definition=definition,
        )
    except AgentServiceError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return _to_record(agent)


@router.get("/agents", response_model=list[AgentRecord])
async def list_agents(
    principal: PlatformPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> list[AgentRecord]:
    result = await session.scalars(
        select(Agent).where(Agent.tenant_id == principal.tenant_slug).order_by(Agent.name)
    )
    return [_to_record(a) for a in result]


@router.get("/agents/{name}", response_model=AgentRecord)
async def get_agent(
    name: str,
    principal: PlatformPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> AgentRecord:
    agent = await session.scalar(
        select(Agent).where(Agent.tenant_id == principal.tenant_slug, Agent.name == name)
    )
    if agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"agent {name!r} not found")
    return _to_record(agent)


@router.post("/agents/{name}/publish", response_model=AgentRecord)
async def publish_agent(
    name: str,
    principal: PlatformPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> AgentRecord:
    agent = await session.scalar(
        select(Agent).where(Agent.tenant_id == principal.tenant_slug, Agent.name == name)
    )
    if agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"agent {name!r} not found")

    client = _client(principal)
    try:
        agent = await publish(session, agent=agent, client=client, actor_id=None)
    except AgentServiceError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    finally:
        await client.aclose()
    return _to_record(agent)


@router.delete("/agents/{name}", response_model=AgentRecord)
async def archive_agent(
    name: str,
    principal: PlatformPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> AgentRecord:
    agent = await session.scalar(
        select(Agent).where(Agent.tenant_id == principal.tenant_slug, Agent.name == name)
    )
    if agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"agent {name!r} not found")

    client = _client(principal)
    try:
        agent = await archive(session, agent=agent, client=client, actor_id=None)
    except AgentServiceError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    finally:
        await client.aclose()
    return _to_record(agent)


@router.get("/catalog/tool-groups")
async def list_tool_groups(
    principal: PlatformPrincipal = Depends(get_principal),
) -> dict[str, Any]:
    """Proxy the DeerFlow tool-group catalog so the console has one source."""
    client = _client(principal)
    try:
        groups = await client.list_tool_groups()
    except DeerFlowError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    finally:
        await client.aclose()
    return {"tool_groups": groups}


@router.get("/catalog/models")
async def list_models(
    principal: PlatformPrincipal = Depends(get_principal),
) -> dict[str, Any]:
    client = _client(principal)
    try:
        models = await client.list_models()
    except DeerFlowError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    finally:
        await client.aclose()
    return {"models": models}


@router.get("/agents/{name}/versions")
async def list_versions(
    name: str,
    principal: PlatformPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    agent = await session.scalar(
        select(Agent).where(Agent.tenant_id == principal.tenant_slug, Agent.name == name)
    )
    if agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"agent {name!r} not found")
    return {"agent_id": str(agent.id), "current_version": agent.version, "versions": [v.version for v in agent.versions]}
