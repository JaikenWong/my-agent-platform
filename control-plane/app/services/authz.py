"""Runtime tool / Skill / MCP authorization (Auth Hook).

The gateway ``PlatformAuthMiddleware`` asks this service before every tool
call. The policy lives on the agent definition (``authz``, never projected
to DeerFlow) and is read from Postgres on every check so every replica sees
the same answer. Skill rollout is re-checked here so a gray-release narrow
takes effect on the next call (ADR-0011 gap).

Pipeline with confirmation: **authz first**, then confirmation. A deny never
creates a pending confirmation or a Feishu card.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.logs import event
from app.models import Agent, AgentVersion, AuditLog, PlatformRun, SkillCatalogEntry, Tenant
from app.schemas import (
    AgentDefinition,
    AuthzCheckResponse,
    AuthzConfig,
    AuthzPolicy,
    AuthzRule,
)
from app.services.skill_review import row_verdict

logger = logging.getLogger(__name__)

DEFAULT_EFFECT = "deny"


def args_digest(args: Any) -> str:
    try:
        payload = json.dumps(args, sort_keys=True, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        payload = repr(args)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _parse_policy(definition: dict[str, Any] | AgentDefinition | None) -> AuthzPolicy | None:
    if definition is None:
        return None
    if isinstance(definition, AgentDefinition):
        return definition.authz
    raw = definition.get("authz") if isinstance(definition, dict) else None
    if not raw:
        return None
    try:
        return AuthzPolicy.model_validate(raw)
    except Exception:  # noqa: BLE001 - a bad policy must not crash a run; fail closed
        logger.warning("agent authz policy is invalid; denying", exc_info=True)
        return AuthzPolicy(default_effect="deny", rules=[])


@dataclass(frozen=True)
class _Subject:
    kind: str
    subject_id: str
    platform_role: str | None = None


@dataclass(frozen=True)
class _Verdict:
    effect: str
    rule_id: str | None = None
    default_applied: bool = False
    message: str | None = None
    skill_ids_checked: tuple[str, ...] = ()


def _subject_from_run(run: PlatformRun | None, *, is_subagent: bool) -> _Subject:
    if is_subagent:
        context = (run.channel_context if run is not None else None) or {}
        external = str(context.get("user_id") or "")
        return _Subject(kind="subagent", subject_id=external or "subagent")
    if run is not None and run.channel_context:
        external = str((run.channel_context or {}).get("user_id") or "")
        return _Subject(kind="channel_user", subject_id=external or "unknown")
    return _Subject(kind="platform_user", subject_id="platform")


def _subject_matches(rule: AuthzRule, subject: _Subject) -> bool:
    subjects = rule.subjects
    if subjects is None:
        return True
    kinds = list(subjects.subject_kinds or [])
    users = list(subjects.channel_user_ids or [])
    roles = list(subjects.platform_roles or [])
    if not kinds and not users and not roles:
        return True
    if kinds and subject.kind not in kinds:
        return False
    if users and subject.kind == "channel_user" and subject.subject_id not in users:
        return False
    if roles and subject.kind == "platform_user":
        if not subject.platform_role or subject.platform_role not in roles:
            return False
    return True


def _action_matches(rule: AuthzRule, tool: str, related_skills: set[str]) -> tuple[bool, str]:
    """Return (matched, specificity) where specificity is exact|skill|prefix."""
    actions = list(rule.actions or [])
    if tool in actions:
        return True, "exact"
    skill_action = f"skill:{tool}"
    if skill_action in actions:
        return True, "skill"
    for action in actions:
        if action.startswith("skill:") and action[6:] in related_skills:
            return True, "skill"
        if action.startswith("mcp:") and (tool == action[4:] or tool.startswith(action[4:] + ".")):
            return True, "exact"
    for skill in rule.skills or []:
        if skill in related_skills or skill == tool:
            return True, "skill"
    for prefix in rule.action_prefixes or []:
        if prefix and tool.startswith(prefix):
            return True, "prefix"
    return False, ""


def _related_skills(tool: str, agent_skills: list[str], rule_skills: list[str]) -> set[str]:
    """Map a tool name onto skill ids we should re-check at call time."""
    related: set[str] = set()
    candidates = set(agent_skills) | set(rule_skills)
    for skill in candidates:
        if not skill:
            continue
        if tool == skill or tool.startswith(f"{skill}_") or tool.startswith(f"{skill}."):
            related.add(skill)
        if tool == f"skill:{skill}":
            related.add(skill)
    if tool.startswith("skill:") and len(tool) > 6:
        related.add(tool[6:])
    return related


def evaluate_policy(
    policy: AuthzPolicy | None,
    *,
    tool: str,
    subject: _Subject,
    agent_skills: list[str] | None = None,
) -> _Verdict:
    """Pure policy evaluation (no DB). Invalid/missing policy handled by caller."""
    if policy is None:
        return _Verdict(effect="allow", default_applied=True, message=None)

    enabled_skills = list(agent_skills or [])
    all_rule_skills = [skill for rule in policy.rules for skill in (rule.skills or [])]
    related = _related_skills(tool, enabled_skills, all_rule_skills)

    # (priority, deny_rank, specificity, -index, rule, how)
    hits: list[tuple[int, int, int, int, AuthzRule, str]] = []
    for index, rule in enumerate(policy.rules):
        if not _subject_matches(rule, subject):
            continue
        matched, how = _action_matches(rule, tool, related)
        if not matched:
            continue
        # Higher priority first; within the same priority, deny beats allow;
        # within that, exact > skill > prefix; then earlier rule wins.
        specificity = {"exact": 2, "skill": 1, "prefix": 0}.get(how, 0)
        deny_rank = 1 if rule.effect == "deny" else 0
        hits.append((rule.priority, deny_rank, specificity, -index, rule, how))

    if not hits:
        effect = policy.default_effect or DEFAULT_EFFECT
        return _Verdict(
            effect=effect,
            default_applied=True,
            rule_id=None,
            message=(
                f"authz denied tool {tool!r} for {subject.kind} {subject.subject_id!r} "
                f"by default_effect={effect!r} (no matching rule)"
                if effect == "deny"
                else None
            ),
        )

    hits.sort(key=lambda item: (item[0], item[1], item[2], item[3]), reverse=True)
    best = hits[0][4]
    rule_id = best.id or f"rule-{policy.rules.index(best)}"
    if best.effect == "deny":
        return _Verdict(
            effect="deny",
            rule_id=rule_id,
            message=(
                f"authz denied tool {tool!r} for {subject.kind} {subject.subject_id!r} "
                f"by rule {rule_id!r}"
            ),
            skill_ids_checked=tuple(sorted(related)),
        )
    return _Verdict(
        effect="allow",
        rule_id=rule_id,
        skill_ids_checked=tuple(sorted(related)),
    )


async def _skill_runtime_gate(
    session: AsyncSession,
    *,
    tenant_id: Any,
    tenant_slug: str,
    skill_ids: set[str],
    tool: str,
    subject: _Subject,
    agent_name: str,
) -> _Verdict | None:
    """Re-check Skill review + rollout at call time. None means pass."""
    if not skill_ids:
        return None
    rows = list(
        await session.scalars(select(SkillCatalogEntry).where(SkillCatalogEntry.name.in_(sorted(skill_ids))))
    )
    by_name: dict[str, list[Any]] = {}
    for row in rows:
        by_name.setdefault(row.name, []).append(row)

    for skill in sorted(skill_ids):
        group = by_name.get(skill) or []
        if not group:
            return _Verdict(
                effect="deny",
                rule_id="skill-runtime-gate",
                message=(
                    f"authz denied tool {tool!r} for {subject.kind} {subject.subject_id!r} "
                    f"by skill runtime gate: skill {skill!r} has no catalog row "
                    f"(agent {agent_name!r})"
                ),
                skill_ids_checked=tuple(sorted(skill_ids)),
            )
        ok = False
        reasons: list[str] = []
        for row in group:
            code, reason = row_verdict(row, tenant_id, tenant_slug)
            if code == "ok":
                ok = True
                break
            if reason:
                reasons.append(reason)
        if not ok:
            why = reasons[0] if reasons else f"skill {skill!r} is not usable for this tenant"
            return _Verdict(
                effect="deny",
                rule_id="skill-runtime-gate",
                message=(
                    f"authz denied tool {tool!r} for {subject.kind} {subject.subject_id!r} "
                    f"by skill runtime gate ({why}; agent {agent_name!r})"
                ),
                skill_ids_checked=tuple(sorted(skill_ids)),
            )
    return None


async def _resolve_run(
    session: AsyncSession,
    *,
    user_id: str,
    trace_id: str | None,
    thread_id: str | None,
) -> PlatformRun | None:
    if trace_id:
        row = await session.scalar(
            select(PlatformRun)
            .where(PlatformRun.trace_id == trace_id)
            .order_by(PlatformRun.created_at.desc())
            .limit(1)
        )
        if row is not None:
            return row

    query = select(PlatformRun).where(
        PlatformRun.deerflow_user_id == user_id,
        PlatformRun.status.in_(("running", "paused")),
    )
    if thread_id:
        query = query.where(PlatformRun.thread_id == thread_id)
    return await session.scalar(query.order_by(PlatformRun.created_at.desc()).limit(1))


async def check_tool_call(
    session: AsyncSession,
    *,
    user_id: str,
    tool: str,
    args: dict[str, Any],
    trace_id: str | None = None,
    thread_id: str | None = None,
    tool_call_id: str | None = None,
    is_subagent: bool = False,
) -> AuthzCheckResponse:
    """Decide allow / deny for one tool call from the gateway."""
    started = time.perf_counter()
    digest = args_digest(args)

    run = await _resolve_run(session, user_id=user_id, trace_id=trace_id, thread_id=thread_id)
    if run is None:
        # Outside a platform-managed run we have no agent policy to enforce.
        return AuthzCheckResponse(action="allow", args_digest=digest, default_applied=True)

    agent = await session.get(Agent, run.agent_id)
    if agent is None:
        return AuthzCheckResponse(
            action="deny",
            args_digest=digest,
            message=(
                f"authz denied tool {tool!r}: platform run {run.id} points at a missing agent"
            ),
        )

    definition = agent.definition if isinstance(agent.definition, dict) else {}
    policy = _parse_policy(definition)
    # Invalid JSON that failed validation becomes deny+empty rules via _parse_policy.
    subject = _subject_from_run(run, is_subagent=is_subagent)

    agent_skills: list[str] = []
    skills_block = definition.get("skills") if isinstance(definition, dict) else None
    if isinstance(skills_block, dict):
        enabled = skills_block.get("enabled") or []
        if isinstance(enabled, list):
            agent_skills = [str(item) for item in enabled if item]

    verdict = evaluate_policy(policy, tool=tool, subject=subject, agent_skills=agent_skills)

    tenant = await session.get(Tenant, run.tenant_id)
    tenant_slug = tenant.slug if tenant is not None else str(run.tenant_id)

    related = set(verdict.skill_ids_checked)
    related |= _related_skills(
        tool,
        agent_skills,
        [skill for rule in (policy.rules if policy else []) for skill in (rule.skills or [])],
    )

    if verdict.effect == "allow" and related:
        gate = await _skill_runtime_gate(
            session,
            tenant_id=run.tenant_id,
            tenant_slug=tenant_slug,
            skill_ids=related,
            tool=tool,
            subject=subject,
            agent_name=agent.name,
        )
        if gate is not None:
            verdict = gate

    # Even a deny from default_effect still gets a readable agent name.
    message = verdict.message
    if verdict.effect == "deny" and message and f"agent {agent.name!r}" not in message:
        message = f"{message} (agent {agent.name!r})."
    elif verdict.effect == "deny" and not message:
        message = (
            f"authz denied tool {tool!r} for {subject.kind} {subject.subject_id!r} "
            f"(agent {agent.name!r})."
        )

    latency_ms = int((time.perf_counter() - started) * 1000)
    await _audit_decision(
        session,
        tenant_id=run.tenant_id,
        agent=agent,
        run=run,
        tool=tool,
        digest=digest,
        subject=subject,
        verdict=verdict,
        message=message,
        latency_ms=latency_ms,
        tool_call_id=tool_call_id,
    )

    return AuthzCheckResponse(
        action="allow" if verdict.effect == "allow" else "deny",
        rule_id=verdict.rule_id,
        message=message if verdict.effect == "deny" else None,
        args_digest=digest,
        default_applied=verdict.default_applied,
    )


async def _audit_decision(
    session: AsyncSession,
    *,
    tenant_id: Any,
    agent: Agent,
    run: PlatformRun,
    tool: str,
    digest: str,
    subject: _Subject,
    verdict: _Verdict,
    message: str | None,
    latency_ms: int,
    tool_call_id: str | None,
) -> None:
    detail = {
        "agent": agent.name,
        "run_id": str(run.id),
        "trace_id": run.trace_id,
        "thread_id": run.thread_id,
        "tool_name": tool,
        "args_digest": digest,
        "effect": verdict.effect,
        "rule_id": verdict.rule_id,
        "default_applied": verdict.default_applied,
        "subject_kind": subject.kind,
        "subject_id": subject.subject_id,
        "skill_ids_checked": list(verdict.skill_ids_checked),
        "latency_ms": latency_ms,
        "tool_call_id": tool_call_id,
        "message": message,
    }
    session.add(
        AuditLog(
            tenant_id=tenant_id,
            actor_id=None,
            action="authz.decision",
            resource_type="agent",
            resource_id=str(agent.id),
            detail=detail,
        )
    )
    try:
        await session.commit()
    except Exception:  # noqa: BLE001 - audit must not break the hot path
        logger.warning("authz decision audit failed", exc_info=True)
        await session.rollback()
    event(
        logger,
        "authz.decision",
        agent=agent.name,
        tool=tool,
        effect=verdict.effect,
        rule=verdict.rule_id,
        subject=subject.subject_id,
    )


def read_config(agent: Agent) -> AuthzConfig:
    policy = _parse_policy(agent.definition if isinstance(agent.definition, dict) else None)
    # Distinguishing "invalid → deny empty" from "explicit deny empty" is not
    # needed for the console: both show as an enabled deny+allowlist policy.
    raw = (agent.definition or {}).get("authz") if isinstance(agent.definition, dict) else None
    if not raw:
        policy = None
    return AuthzConfig(
        agent=agent.name,
        version=agent.version or 1,
        authz=policy,
        default_effect=DEFAULT_EFFECT,
    )


async def update_policy(
    session: AsyncSession,
    *,
    agent: Agent,
    policy: AuthzPolicy | None,
    actor_id: str | None = None,
) -> Agent:
    """Store a new authz policy on the agent (``None`` switches it off).

    Platform-owned and never projected; the check endpoint reads the DB on
    every call, so no DeerFlow republish is required.
    """
    definition = dict(agent.definition or {})
    if policy is None:
        definition.pop("authz", None)
    else:
        definition["authz"] = policy.model_dump(mode="json", exclude_none=True)
    AgentDefinition.model_validate(definition)

    agent.definition = definition
    agent.version = (agent.version or 1) + 1
    session.add(
        AgentVersion(agent_id=agent.id, version=agent.version, definition=definition, created_by=None)
    )
    session.add(
        AuditLog(
            tenant_id=str(agent.tenant_id),
            actor_id=actor_id,
            action="agent.authz_updated",
            resource_type="agent",
            resource_id=str(agent.id),
            detail={
                "name": agent.name,
                "version": agent.version,
                "enabled": policy is not None,
                "default_effect": policy.default_effect if policy else None,
                "rules": len(policy.rules) if policy else 0,
            },
        )
    )
    await session.commit()
    await session.refresh(agent)
    return agent
