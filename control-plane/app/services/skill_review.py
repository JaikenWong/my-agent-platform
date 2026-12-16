"""Skill review state and gray release (R-2.9).

A skill row moves through ``draft -> pending -> approved | rejected``. Only an
approved skill may be enabled in the deployment or projected onto an agent;
every other state is refused with a message that says who stopped it and why.

Gray release is deliberately one simple, explainable dimension: the tenant.
An approved skill is rolled out either to ``all`` tenants or to its owning
tenant plus an explicit list of tenant slugs. Visibility is always computed
from the rows in the database, so every replica gives the same answer.

The pure functions here (``build_policy`` and friends) decide; the async ones
change state, write the audit record and leave the delivery to DeerFlow to
the caller.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AuditLog, SkillCatalogEntry, Tenant, User

STATE_DRAFT = "draft"
STATE_PENDING = "pending"
STATE_APPROVED = "approved"
STATE_REJECTED = "rejected"
STATES = (STATE_DRAFT, STATE_PENDING, STATE_APPROVED, STATE_REJECTED)

ROLLOUT_ALL = "all"
ROLLOUT_TENANTS = "tenants"
ROLLOUT_MODES = (ROLLOUT_ALL, ROLLOUT_TENANTS)

AUDIT_RESOURCE = "skill"


class SkillReviewError(Exception):
    """A review action was refused. ``status_code`` is what the API answers."""

    def __init__(self, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class SkillPolicy:
    """What one tenant may do with the platform-managed skills.

    ``enabled``  - skills usable by the tenant, with their deployment switch.
    ``blocked``  - skills the tenant may not use, with the readable reason.
    ``usable``   - names that passed review and rollout for the tenant.
    ``narrow_inherit`` - an enabled skill is hidden from this tenant by the
        rollout. An agent that inherits the deployment default would then
        see it, so the projection must write an explicit whitelist instead.
    """

    enabled: dict[str, bool] = field(default_factory=dict)
    blocked: dict[str, str] = field(default_factory=dict)
    usable: frozenset[str] = frozenset()
    narrow_inherit: bool = False


def describe_rollout(mode: str, tenants: list[str] | None) -> str:
    if mode == ROLLOUT_ALL:
        return "all tenants"
    listed = ", ".join(sorted(tenants or []))
    return f"the owning tenant + {listed}" if listed else "the owning tenant only"


def covers_tenant(row: Any, tenant_id: uuid.UUID | None, tenant_slug: str) -> bool:
    """Whether the rollout of an approved row reaches the tenant."""
    if row.rollout_mode == ROLLOUT_ALL:
        return True
    if row.tenant_id is not None and row.tenant_id == tenant_id:
        return True
    return tenant_slug in (row.rollout_tenants or [])


def block_reason(row: Any) -> str:
    """The readable reason a row that is not approved cannot be used."""
    name = row.name
    if row.review_state == STATE_PENDING:
        who = row.submitted_by or "someone"
        return f"skill {name!r} is waiting for review (submitted by {who}); an owner has to approve it first"
    if row.review_state == STATE_REJECTED:
        who = row.reviewed_by or "a reviewer"
        why = row.review_reason or "no reason recorded"
        return f"skill {name!r} was rejected by {who}: {why}"
    return f"skill {name!r} is a draft and has not been submitted for review; submit it in the Skill center"


def row_verdict(row: Any, tenant_id: uuid.UUID | None, tenant_slug: str) -> tuple[str, str | None]:
    """Return ``(code, reason)``; code is ``ok``, ``state`` or ``rollout``."""
    if row.review_state != STATE_APPROVED:
        return "state", block_reason(row)
    if not covers_tenant(row, tenant_id, tenant_slug):
        scope = describe_rollout(row.rollout_mode, row.rollout_tenants)
        return (
            "rollout",
            f"skill {row.name!r} is approved but not rolled out to tenant {tenant_slug!r} (rollout: {scope})",
        )
    return "ok", None


def build_policy(rows: list[Any], tenant_id: uuid.UUID | None, tenant_slug: str) -> SkillPolicy:
    """Fold the catalog rows into one tenant's view.

    Rows of one name can exist for several tenants (the deployment is shared).
    A name is usable when any of its rows passes review and rollout for the
    tenant; otherwise the tenant's own row explains the refusal first.
    """
    groups: dict[str, list[Any]] = {}
    for row in rows:
        groups.setdefault(row.name, []).append(row)

    enabled: dict[str, bool] = {}
    blocked: dict[str, str] = {}
    usable: set[str] = set()
    narrow = False
    for name, group in groups.items():
        verdicts = [(row, *row_verdict(row, tenant_id, tenant_slug)) for row in group]
        passing = [row for row, code, _ in verdicts if code == "ok"]
        if passing:
            usable.add(name)
            enabled[name] = any(bool(row.enabled) for row in passing)
            continue
        enabled[name] = False
        own_first = sorted(verdicts, key=lambda item: (item[0].tenant_id != tenant_id, item[1] != "rollout"))
        blocked[name] = own_first[0][2] or ""
        if any(code == "rollout" and row.enabled for row, code, _ in verdicts):
            narrow = True
    return SkillPolicy(enabled=enabled, blocked=blocked, usable=frozenset(usable), narrow_inherit=narrow)


def deployment_enabled(rows: list[Any]) -> dict[str, bool]:
    """The switch DeerFlow should hold per skill name.

    The deployment is shared by every tenant, so a skill is switched on as
    soon as any approved row of that name is enabled; who may then see it is
    the rollout's job (the agent whitelist), not the switch's.
    """
    states: dict[str, bool] = {}
    for row in rows:
        live = bool(row.enabled) and row.review_state == STATE_APPROVED
        states[row.name] = states.get(row.name, False) or live
    return states


def review_dict(row: Any) -> dict[str, Any]:
    """The review block the API and the console show for one row."""
    return {
        "state": row.review_state,
        "submitted_by": row.submitted_by,
        "submitted_at": row.submitted_at.isoformat() if row.submitted_at else None,
        "reviewed_by": row.reviewed_by,
        "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None,
        "reason": row.review_reason,
        "rollout": {"mode": row.rollout_mode, "tenants": list(row.rollout_tenants or [])},
        "legacy": row.review_state == STATE_APPROVED and row.reviewed_by is None,
    }


# --- state changes ---------------------------------------------------------


async def load_policy(session: AsyncSession, tenant_id: uuid.UUID) -> SkillPolicy:
    from app.services.tenants import resolve_tenant_slug

    rows = list(await session.scalars(select(SkillCatalogEntry)))
    slug = await resolve_tenant_slug(session, tenant_id)
    return build_policy(rows, tenant_id, slug)


async def find_row(session: AsyncSession, tenant_id: uuid.UUID, name: str) -> SkillCatalogEntry | None:
    return await session.scalar(
        select(SkillCatalogEntry).where(SkillCatalogEntry.tenant_id == tenant_id, SkillCatalogEntry.name == name)
    )


async def _require_row(session: AsyncSession, tenant_id: uuid.UUID, name: str) -> SkillCatalogEntry:
    row = await find_row(session, tenant_id, name)
    if row is None:
        raise SkillReviewError(
            f"skill {name!r} has no review record for this tenant; submit it for review first",
            status_code=404,
        )
    return row


async def _audit(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    actor: str,
    action: str,
    name: str,
    detail: dict[str, Any],
) -> None:
    actor_id = await session.scalar(
        select(User.id).where(User.tenant_id == tenant_id, User.external_subject == actor)
    )
    session.add(
        AuditLog(
            tenant_id=tenant_id,
            actor_id=actor_id,
            action=action,
            resource_type=AUDIT_RESOURCE,
            resource_id=name,
            detail={"actor": actor, **detail},
        )
    )


async def normalise_rollout(session: AsyncSession, mode: str, tenants: list[str]) -> tuple[str, list[str]]:
    """Validate a rollout request; ``all`` carries no list."""
    if mode not in ROLLOUT_MODES:
        raise SkillReviewError(f"rollout mode {mode!r} is not one of {', '.join(ROLLOUT_MODES)}", status_code=422)
    if mode == ROLLOUT_ALL:
        return ROLLOUT_ALL, []
    wanted = sorted({item.strip() for item in tenants if item and item.strip()})
    if wanted:
        known = set(await session.scalars(select(Tenant.slug).where(Tenant.slug.in_(wanted))))
        unknown = [slug for slug in wanted if slug not in known]
        if unknown:
            raise SkillReviewError(f"rollout names tenants that do not exist: {', '.join(unknown)}")
    return ROLLOUT_TENANTS, wanted


async def submit(
    session: AsyncSession, *, tenant_id: uuid.UUID, name: str, actor: str, note: str | None = None
) -> SkillCatalogEntry:
    """draft | rejected -> pending. A skill without a record starts as a draft."""
    row = await find_row(session, tenant_id, name)
    previous = STATE_DRAFT
    if row is None:
        row = SkillCatalogEntry(tenant_id=tenant_id, name=name, enabled=False, review_state=STATE_DRAFT)
        row.rollout_mode, row.rollout_tenants = ROLLOUT_TENANTS, []
        session.add(row)
    else:
        previous = row.review_state
    if previous == STATE_PENDING:
        raise SkillReviewError(f"skill {name!r} is already waiting for review (submitted by {row.submitted_by})")
    if previous == STATE_APPROVED:
        raise SkillReviewError(
            f"skill {name!r} is already approved; reject it first if it has to go through review again"
        )
    row.review_state = STATE_PENDING
    row.submitted_by = actor
    row.submitted_at = datetime.now(UTC)
    row.reviewed_by = None
    row.reviewed_at = None
    row.review_reason = None
    await _audit(
        session,
        tenant_id=tenant_id,
        actor=actor,
        action="skill.submit",
        name=name,
        detail={"from_state": previous, "note": note},
    )
    await session.commit()
    return row


async def approve(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    name: str,
    actor: str,
    allow_self_approval: bool,
    rollout_mode: str | None = None,
    rollout_tenants: list[str] | None = None,
    note: str | None = None,
) -> SkillCatalogEntry:
    """pending -> approved, optionally setting the gray release at the same time."""
    row = await _require_row(session, tenant_id, name)
    if row.review_state != STATE_PENDING:
        raise SkillReviewError(
            f"skill {name!r} is {row.review_state}; only a pending skill can be approved"
            + (" (submit it first)" if row.review_state in (STATE_DRAFT, STATE_REJECTED) else "")
        )
    if not allow_self_approval and row.submitted_by == actor:
        raise SkillReviewError(
            f"{actor!r} submitted skill {name!r} and cannot approve it; another owner has to review it",
            status_code=403,
        )
    if rollout_mode is not None:
        row.rollout_mode, row.rollout_tenants = await normalise_rollout(session, rollout_mode, rollout_tenants or [])
    row.review_state = STATE_APPROVED
    row.reviewed_by = actor
    row.reviewed_at = datetime.now(UTC)
    row.review_reason = note
    await _audit(
        session,
        tenant_id=tenant_id,
        actor=actor,
        action="skill.approve",
        name=name,
        detail={
            "submitted_by": row.submitted_by,
            "note": note,
            "rollout": {"mode": row.rollout_mode, "tenants": list(row.rollout_tenants or [])},
        },
    )
    await session.commit()
    return row


async def reject(
    session: AsyncSession, *, tenant_id: uuid.UUID, name: str, actor: str, reason: str
) -> SkillCatalogEntry:
    """pending | approved -> rejected. Rejecting an approved skill revokes it."""
    reason = (reason or "").strip()
    if not reason:
        raise SkillReviewError("a rejection needs a reason the submitter can read", status_code=422)
    row = await _require_row(session, tenant_id, name)
    if row.review_state not in (STATE_PENDING, STATE_APPROVED):
        raise SkillReviewError(
            f"skill {name!r} is {row.review_state}; only a pending or approved skill can be rejected"
        )
    previous = row.review_state
    row.review_state = STATE_REJECTED
    row.reviewed_by = actor
    row.reviewed_at = datetime.now(UTC)
    row.review_reason = reason
    await _audit(
        session,
        tenant_id=tenant_id,
        actor=actor,
        action="skill.reject",
        name=name,
        detail={"from_state": previous, "reason": reason, "submitted_by": row.submitted_by},
    )
    await session.commit()
    return row


async def set_rollout(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    name: str,
    actor: str,
    mode: str,
    tenants: list[str],
) -> SkillCatalogEntry:
    """Change the gray release of an approved skill."""
    row = await _require_row(session, tenant_id, name)
    if row.review_state != STATE_APPROVED:
        raise SkillReviewError(f"skill {name!r} is {row.review_state}; a rollout can only be set on an approved skill")
    before = {"mode": row.rollout_mode, "tenants": list(row.rollout_tenants or [])}
    row.rollout_mode, row.rollout_tenants = await normalise_rollout(session, mode, tenants)
    await _audit(
        session,
        tenant_id=tenant_id,
        actor=actor,
        action="skill.rollout",
        name=name,
        detail={"before": before, "after": {"mode": row.rollout_mode, "tenants": list(row.rollout_tenants)}},
    )
    await session.commit()
    return row


async def set_enabled(
    session: AsyncSession, *, tenant_id: uuid.UUID, name: str, actor: str, enabled: bool
) -> SkillCatalogEntry:
    """Flip the deployment switch. Only an approved skill can be switched on."""
    row = await find_row(session, tenant_id, name)
    if enabled and (row is None or row.review_state != STATE_APPROVED):
        reason = (
            block_reason(row)
            if row is not None
            else f"skill {name!r} has no review record; submit it for review and get it approved first"
        )
        raise SkillReviewError(f"cannot enable: {reason}")
    if row is None:
        row = SkillCatalogEntry(tenant_id=tenant_id, name=name, enabled=False, review_state=STATE_DRAFT)
        row.rollout_mode, row.rollout_tenants = ROLLOUT_TENANTS, []
        session.add(row)
    previous = bool(row.enabled)
    row.enabled = enabled
    await _audit(
        session,
        tenant_id=tenant_id,
        actor=actor,
        action="skill.enable" if enabled else "skill.disable",
        name=name,
        detail={"previous": previous},
    )
    await session.commit()
    return row


async def history(
    session: AsyncSession, *, tenant_id: uuid.UUID, name: str, limit: int = 50
) -> list[dict[str, Any]]:
    """The audit trail of one skill, newest first."""
    rows = await session.scalars(
        select(AuditLog)
        .where(
            AuditLog.tenant_id == tenant_id,
            AuditLog.resource_type == AUDIT_RESOURCE,
            AuditLog.resource_id == name,
        )
        .order_by(AuditLog.created_at.desc())
        .limit(limit)
    )
    return [
        {
            "action": row.action,
            "actor": (row.detail or {}).get("actor"),
            "detail": row.detail or {},
            "at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]
