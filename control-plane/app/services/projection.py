"""Projection from the platform AgentDefinition onto DeerFlow's AgentConfig.

DeerFlow stores an agent as two things:
  * AgentConfig  -- a JSON document (agents.config column in the agents table)
  * SOUL.md      -- the system prompt, a separate column

The platform definition is a product-facing model; this module is the single
place that knows how to translate it. Keeping it in one function makes the
mapping auditable and testable.
"""

from __future__ import annotations

from typing import Any

from app.schemas import AgentDefinition
from app.services.knowledge import KnowledgeError, validate_scope
from app.services.skill_review import SkillPolicy


class ProjectionError(ValueError):
    """The definition cannot be projected onto DeerFlow."""


def project_to_deerflow(
    definition: AgentDefinition,
    *,
    knowledge_scope: dict[str, Any] | None = None,
    skill_policy: SkillPolicy | None = None,
) -> tuple[dict[str, Any], str]:
    """Return (agent_config_document, soul_markdown).

    The returned config only contains keys the platform actually manages, so
    DeerFlow's own preserve_non_managed_fields logic keeps operator-authored
    fields (currently "github") intact on update.
    """
    config: dict[str, Any] = {"name": definition.name}

    if definition.display_name:
        config["display_name"] = definition.display_name
    if definition.description:
        config["description"] = definition.description

    if definition.tools is not None and definition.tools.groups is not None:
        config["tool_groups"] = list(definition.tools.groups)

    if definition.mcp is not None and definition.mcp.installations is not None:
        config["mcp_plugins"] = list(definition.mcp.installations)

    skills = _project_skills(definition, skill_policy)
    if skills is not None:
        config["skills"] = skills

    if definition.subagents is not None and definition.subagents.allowed is not None:
        config["allowed_subagents"] = list(definition.subagents.allowed)

    # The knowledge scope is either resolved from the tenant catalog (the
    # caller passes it) or handed over raw. Either way it is validated
    # against DeerFlow's own contract here, so an invalid scope never
    # reaches the gateway as a 422.
    if knowledge_scope is not None:
        config["knowledge_scope"] = knowledge_scope
    elif definition.knowledge is not None and definition.knowledge.scope is not None:
        try:
            config["knowledge_scope"] = validate_scope(definition.knowledge.scope)
        except KnowledgeError as exc:
            raise ProjectionError(f"the knowledge scope is invalid: {exc}") from exc

    if definition.runtime is not None and not definition.runtime.memory_enabled:
        config["memory_enabled"] = False

    if definition.model is not None:
        if definition.model.ref:
            config["model"] = definition.model.ref
        if definition.model.overrides is not None:
            overrides = definition.model.overrides.model_dump(exclude_none=True)
            if overrides:
                config["model_settings"] = overrides
        if definition.model.thinking_enabled is not None:
            config["thinking_enabled"] = definition.model.thinking_enabled
        if definition.model.reasoning_effort is not None:
            config["reasoning_effort"] = definition.model.reasoning_effort

    soul = definition.system_prompt
    if not soul.strip():
        raise ProjectionError("system_prompt must not be empty")

    return config, soul


def _project_skills(definition: AgentDefinition, policy: SkillPolicy | None) -> list[str] | None:
    """The skill whitelist DeerFlow receives, or None to inherit the deployment.

    This is the last gate before the runtime (R-2.9): a skill that is not
    approved, or not rolled out to the tenant, never leaves here. An agent that
    inherits the deployment default is narrowed to an explicit list when the
    rollout hides an enabled skill from its tenant, because the deployment
    switch is shared by every tenant and would otherwise expose it.
    """
    requested = definition.skills.enabled if definition.skills is not None else None
    if requested is None:
        if policy is not None and policy.narrow_inherit:
            return sorted(policy.usable)
        return None
    if policy is not None:
        refused = [policy.blocked[name] for name in requested if name in policy.blocked]
        if refused:
            raise ProjectionError("; ".join(refused))
    return list(requested)


def prompt_overlay_document(definition: AgentDefinition) -> dict[str, str]:
    """Build the lead_prompt_overlay block for the DeerFlow config.yaml.

    Overlays are operator-level and live in config.yaml, not in AgentConfig,
    so they are returned separately and applied by the config renderer.
    """
    if definition.prompt_overlays is None:
        return {}
    overlay: dict[str, str] = {}
    if definition.prompt_overlays.prepend:
        overlay["prepend"] = definition.prompt_overlays.prepend
    if definition.prompt_overlays.append:
        overlay["append"] = definition.prompt_overlays.append
    return overlay
