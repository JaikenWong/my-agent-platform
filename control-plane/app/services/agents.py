"""Agent lifecycle orchestration.

The platform keeps its own agent table; DeerFlow keeps the projected copy.
This service owns the two-phase write (platform first, then DeerFlow) and the
audit trail that records who changed what.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.deerflow.client import DeerFlowClient, DeerFlowError
from app.models import Agent, AgentVersion, AuditLog
from app.schemas import AgentDefinition
from app.services.projection import project_to_deerflow


class AgentServiceError(RuntimeError):
    """An agent operation failed."""


async def _audit(
    session: AsyncSession,
    *,
    tenant_id: str | None,
    actor_id: str | None,
    action: str,
    resource_type: str,
    resource_id: str | None,
    detail: dict[str, Any] | None = None,
) -> None:
    session.add(
        AuditLog(
            tenant_id=tenant_id,
            actor_id=actor_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            detail=detail or {},
        )
    )


async def create_draft(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    actor_id: str | None,
    definition: AgentDefinition,
) -> Agent:
    """Store a new draft. Nothing is projected to DeerFlow yet."""
    existing = await session.scalar(
        select(Agent).where(Agent.tenant_id == tenant_id, Agent.name == definition.name)
    )
    if existing is not None:
        raise AgentServiceError(f"agent {definition.name!r} already exists in this tenant")

    agent = Agent(
        tenant_id=tenant_id,
        name=definition.name,
        version=1,
        status="draft",
        visibility=definition.visibility,
        definition=definition.model_dump(mode="json"),
    )
    session.add(agent)
    await session.flush()

    session.add(
        AgentVersion(
            agent_id=agent.id,
            version=1,
            definition=definition.model_dump(mode="json"),
            created_by=actor_id,
        )
    )
    await _audit(
        session,
        tenant_id=str(tenant_id),
        actor_id=actor_id,
        action="agent.create_draft",
        resource_type="agent",
        resource_id=str(agent.id),
        detail={"name": definition.name},
    )
    await session.commit()
    await session.refresh(agent)
    return agent


async def publish(
    session: AsyncSession,
    *,
    agent: Agent,
    client: DeerFlowClient,
    actor_id: str | None,
) -> Agent:
    """Project the draft onto DeerFlow and mark it published."""
    definition = AgentDefinition.model_validate(agent.definition)
    config, soul = project_to_deerflow(definition)

    payload: dict[str, Any] = {
        "name": definition.name,
        "description": definition.description,
        "soul": soul,
    }
    for key in (
        "display_name",
        "tool_groups",
        "mcp_plugins",
        "skills",
        "allowed_subagents",
        "knowledge_scope",
        "memory_enabled",
        "model",
        "model_settings",
        "thinking_enabled",
        "reasoning_effort",
    ):
        if key in config:
            payload[key] = config[key]

    try:
        if agent.deerflow_agent_name:
            await client.update_agent(agent.deerflow_agent_name, payload)
        else:
            await client.create_agent(payload)
    except DeerFlowError as exc:
        agent.status = "failed"
        await _audit(
            session,
            tenant_id=str(agent.tenant_id),
            actor_id=actor_id,
            action="agent.publish_failed",
            resource_type="agent",
            resource_id=str(agent.id),
            detail={"error": str(exc)},
        )
        await session.commit()
        raise AgentServiceError(f"failed to publish agent to DeerFlow: {exc}") from exc

    agent.status = "published"
    agent.deerflow_agent_name = definition.name
    agent.published_at = datetime.now(UTC)
    agent.visibility = definition.visibility

    await _audit(
        session,
        tenant_id=str(agent.tenant_id),
        actor_id=actor_id,
        action="agent.publish",
        resource_type="agent",
        resource_id=str(agent.id),
        detail={"name": definition.name, "version": agent.version},
    )
    await session.commit()
    await session.refresh(agent)
    return agent


async def archive(session: AsyncSession, *, agent: Agent, client: DeerFlowClient, actor_id: str | None) -> Agent:
    """Stop accepting new sessions for this agent."""
    if agent.deerflow_agent_name:
        try:
            await client.delete_agent(agent.deerflow_agent_name)
        except DeerFlowError as exc:
            raise AgentServiceError(f"failed to remove agent from DeerFlow: {exc}") from exc

    agent.status = "archived"
    await _audit(
        session,
        tenant_id=str(agent.tenant_id),
        actor_id=actor_id,
        action="agent.archive",
        resource_type="agent",
        resource_id=str(agent.id),
        detail={"name": agent.name},
    )
    await session.commit()
    await session.refresh(agent)
    return agent
