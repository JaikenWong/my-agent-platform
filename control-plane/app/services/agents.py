"""Agent lifecycle orchestration.

The platform keeps its own agent table; DeerFlow keeps the projected copy.
This service owns the two-phase write (platform first, then DeerFlow) and the
audit trail that records who changed what.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.deerflow.client import DeerFlowClient, DeerFlowError
from app.models import (
    Agent,
    AgentVersion,
    AuditLog,
    KnowledgeBaseEntry,
    McpServerEntry,
)
from app.schemas import AgentDefinition
from app.services.knowledge import KnowledgeError, resolve_scope
from app.services.projection import ProjectionError, project_to_deerflow
from app.services.skill_review import load_policy


class AgentServiceError(RuntimeError):
    """An agent operation failed."""


class BindingError(AgentServiceError):
    """The agent's bindings cannot take effect.

    Kept apart from a generic service error because the cause is the
    request, not the deployment: a 409 tells the caller that the
    definition has to change, while a 502 would blame DeerFlow.
    """


async def _audit(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID | None,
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
    native_owner: str | None = None,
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
        deerflow_owner_user_id=native_owner,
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
        tenant_id=tenant_id,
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
    revision: bool = False,
) -> Agent:
    """Project the draft onto DeerFlow and mark it published."""
    definition = AgentDefinition.model_validate(agent.definition)

    problems = await validate_bindings(session, agent.tenant_id, definition)
    if problems:
        raise BindingError("the bindings cannot take effect: " + "; ".join(problems))

    try:
        knowledge_scope = await resolve_scope(session, agent.tenant_id, definition.knowledge)
    except KnowledgeError as exc:
        raise BindingError(f"the bindings cannot take effect: {exc}") from exc

    skill_policy = await load_policy(session, agent.tenant_id)
    try:
        config, soul = project_to_deerflow(
            definition, knowledge_scope=knowledge_scope, skill_policy=skill_policy
        )
    except ProjectionError as exc:
        raise BindingError(f"the bindings cannot take effect: {exc}") from exc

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
        if revision:
            raise AgentServiceError(f"DeerFlow 拒绝发布，平台未保存此次修改。{exc}") from exc
        agent.status = "failed"
        await _audit(
            session,
            tenant_id=agent.tenant_id,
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
    # DeerFlow scopes an agent definition by the user it belongs to, so the
    # platform records which bucket holds the published copy. A channel
    # conversation has to run in the same bucket.
    agent.deerflow_owner_user_id = client.owner_user_id
    agent.published_at = datetime.now(UTC)
    agent.visibility = definition.visibility

    await _audit(
        session,
        tenant_id=agent.tenant_id,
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
        tenant_id=agent.tenant_id,
        actor_id=actor_id,
        action="agent.archive",
        resource_type="agent",
        resource_id=str(agent.id),
        detail={"name": agent.name},
    )
    await session.commit()
    await session.refresh(agent)
    return agent


def check_bindings(
    definition: AgentDefinition,
    skill_states: dict[str, bool],
    mcp_states: dict[str, bool],
    mcp_owned: set[str] | None = None,
    knowledge_states: dict[str, bool] | None = None,
    knowledge_owned: set[str] | None = None,
    skill_blocked: dict[str, str] | None = None,
) -> list[str]:
    """Return the bindings that cannot take effect, given the catalog state.

    A binding is effective only when it survives DeerFlow's two layers: the
    agent whitelist (visibility) and the deployment state (enabled). A skill
    that the agent lists but the deployment has disabled is silently
    unavailable, so the publish refuses it instead of shipping an agent that
    cannot use what the user picked.
    """
    problems: list[str] = []

    for name in (definition.skills.enabled if definition.skills else None) or []:
        if skill_blocked and name in skill_blocked:
            problems.append(skill_blocked[name])
        elif name not in skill_states:
            problems.append(f"skill {name!r} is not in the Skill center")
        elif not skill_states[name]:
            problems.append(f"skill {name!r} is disabled in the Skill center; enable it first")

    for installation_id in (definition.mcp.installations if definition.mcp else None) or []:
        if installation_id not in mcp_states:
            problems.append(f"MCP server {installation_id!r} is not in the MCP center")
            continue
        if mcp_owned is not None and installation_id not in mcp_owned:
            problems.append(f"MCP server {installation_id!r} belongs to another tenant")
            continue
        if not mcp_states[installation_id]:
            problems.append(
                f"MCP server {installation_id!r} is disabled in the MCP center; enable it first"
            )

    # Knowledge bases are tenant resources. The deployment hosts the datasets
    # of every tenant, so an agent may only name the ones its own tenant
    # owns, and only the enabled ones.
    for name in (definition.knowledge.bases if definition.knowledge else None) or []:
        if knowledge_states is None:
            continue
        if name not in knowledge_states:
            problems.append(f"knowledge base {name!r} is not in the knowledge center")
            continue
        if knowledge_owned is not None and name not in knowledge_owned:
            problems.append(f"knowledge base {name!r} belongs to another tenant")
            continue
        if not knowledge_states[name]:
            problems.append(
                f"knowledge base {name!r} is disabled in the knowledge center; enable it first"
            )

    return problems


async def validate_bindings(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    definition: AgentDefinition,
) -> list[str]:
    """Report the MCP and skill bindings that cannot take effect.

    A binding is effective only when it survives DeerFlow's two layers: the
    agent whitelist (visibility) and the deployment state (enabled). A skill
    that the agent lists but the deployment has disabled is silently
    unavailable, so the publish refuses it instead of shipping an agent that
    cannot use what the user picked.
    """
    # Skill enablement is a deployment level setting: one extensions document
    # holds every skill. The agent whitelist is what narrows it per agent.
    # Review state and rollout come first: a skill the tenant may not use is
    # refused with the reviewer's reason before the enabled switch is looked at.
    skill_policy = await load_policy(session, tenant_id)
    skill_states = skill_policy.enabled

    # MCP servers are owned by a tenant. The deployment hosts all of them and
    # the agent whitelist narrows them, so an agent may only name servers its
    # own tenant owns.
    owned_rows = await session.scalars(
        select(McpServerEntry).where(
            or_(McpServerEntry.tenant_id == tenant_id, McpServerEntry.tenant_id.is_(None))
        )
    )
    mcp_owned = {row.installation_id for row in owned_rows}

    all_rows = await session.scalars(select(McpServerEntry))
    mcp_states = {row.installation_id: bool(row.enabled) for row in all_rows}

    # Knowledge bases are owned by a tenant as well. The provider hosts every
    # tenant's datasets, and the agent whitelist narrows them.
    knowledge_rows = await session.scalars(select(KnowledgeBaseEntry))
    knowledge_states = {row.name: bool(row.enabled) for row in knowledge_rows}
    owned_knowledge = await session.scalars(
        select(KnowledgeBaseEntry).where(
            or_(KnowledgeBaseEntry.tenant_id == tenant_id, KnowledgeBaseEntry.tenant_id.is_(None))
        )
    )
    knowledge_owned = {row.name for row in owned_knowledge}

    return check_bindings(
        definition,
        skill_states,
        mcp_states,
        mcp_owned,
        knowledge_states,
        knowledge_owned,
        skill_policy.blocked,
    )
