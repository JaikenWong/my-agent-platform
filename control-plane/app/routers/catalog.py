"""Platform catalog management and delivery to DeerFlow.

The platform is the source of truth for the catalog of its DeerFlow
deployment. Writes land in the platform tables and are then pushed through
DeerFlow's admin APIs, which apply the change at runtime.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import get_session
from app.deerflow.admin import DeerFlowAdminClient, DeerFlowAdminError
from app.models import Agent, KnowledgeBaseEntry, McpServerEntry, ModelCatalogEntry, SkillCatalogEntry
from app.schemas import (
    CatalogSyncResponse,
    KnowledgeBaseRequest,
    KnowledgeBaseStateRequest,
    McpCatalogRequest,
    ModelCatalogRequest,
    SkillApproveRequest,
    SkillRejectRequest,
    SkillRolloutRequest,
    SkillStateRequest,
    SkillSubmitRequest,
)
from app.security import PlatformPrincipal, get_principal, require_permission
from app.services import catalog, skill_review
from app.services.catalog import sync_all, sync_mcp_servers, sync_models, sync_skill, sync_skills, verify_all
from app.services.knowledge import list_bases
from app.services.skill_review import SkillReviewError, load_policy, review_dict
from app.services.tenants import resolve_tenant_id

router = APIRouter(prefix="/platform/v1/catalog", tags=["catalog"])


def _admin() -> DeerFlowAdminClient:
    return DeerFlowAdminClient(
        settings.deerflow_base_url,
        email=settings.deerflow_admin_email,
        password=settings.deerflow_admin_password,
        timeout=settings.deerflow_timeout_seconds,
    )


async def _tenant_id(session: AsyncSession, principal: PlatformPrincipal):
    return await resolve_tenant_id(session, principal.tenant_slug)


@router.get("/models")
async def list_models(
    principal: PlatformPrincipal = Depends(require_permission("catalog:read")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """List the platform model catalog and DeerFlow's managed models."""
    tenant_id = await _tenant_id(session, principal)
    rows = list(
        await session.scalars(
            select(ModelCatalogEntry).where(
                or_(ModelCatalogEntry.tenant_id == tenant_id, ModelCatalogEntry.tenant_id.is_(None))
            )
        )
    )
    platform_rows = [
        {
            "name": row.name,
            "provider": row.provider,
            "model": row.model,
            "base_url": row.base_url,
            "secret_ref": row.secret_ref,
            "enabled": row.enabled,
            "scope": "platform" if row.tenant_id is None else "tenant",
            "capabilities": row.capabilities or {},
        }
        for row in rows
    ]

    managed: list[dict[str, Any]] = []
    admin = _admin()
    try:
        managed = await admin.list_managed_models()
    except DeerFlowAdminError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    finally:
        await admin.aclose()

    return {"platform": platform_rows, "deerflow": managed}


@router.post("/models")
async def upsert_model(
    body: ModelCatalogRequest,
    principal: PlatformPrincipal = Depends(require_permission("catalog:write")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Create or update a platform model and push it to DeerFlow."""
    catalog.validate_secret_refs(body.secret_ref)
    tenant_id = await _tenant_id(session, principal)
    row = await session.scalar(
        select(ModelCatalogEntry).where(
            ModelCatalogEntry.tenant_id == tenant_id, ModelCatalogEntry.name == body.name
        )
    )
    if row is None:
        row = ModelCatalogEntry(tenant_id=tenant_id, name=body.name)
        session.add(row)
    row.provider = body.provider
    row.model = body.model
    row.base_url = body.base_url
    row.secret_ref = body.secret_ref
    row.enabled = body.enabled
    row.capabilities = body.capabilities
    await session.commit()

    admin = _admin()
    try:
        result = await sync_models(session, tenant_id, admin)
    except DeerFlowAdminError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    finally:
        await admin.aclose()
    return result


@router.delete("/models/{name}")
async def delete_model(
    name: str,
    principal: PlatformPrincipal = Depends(require_permission("catalog:write")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Remove a platform model and its DeerFlow counterpart."""
    tenant_id = await _tenant_id(session, principal)
    row = await session.scalar(
        select(ModelCatalogEntry).where(
            ModelCatalogEntry.tenant_id == tenant_id, ModelCatalogEntry.name == name
        )
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"model {name!r} not found")
    await session.delete(row)
    await session.commit()

    admin = _admin()
    try:
        await admin.delete_managed_model(name)
    except DeerFlowAdminError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    finally:
        await admin.aclose()
    return {"deleted": name}
@router.get("/mcp")
async def list_mcp(
    principal: PlatformPrincipal = Depends(require_permission("catalog:read")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """List the platform MCP catalog and DeerFlow's live server map."""
    tenant_id = await _tenant_id(session, principal)
    rows = list(
        await session.scalars(
            select(McpServerEntry).where(
                or_(McpServerEntry.tenant_id == tenant_id, McpServerEntry.tenant_id.is_(None))
            )
        )
    )
    platform_rows = [
        {
            "installation_id": row.installation_id,
            "transport": row.transport,
            "command": row.command,
            "args": list(row.args or []),
            "url": row.url,
            "enabled": row.enabled,
            "description": row.description,
            "scope": "platform" if row.tenant_id is None else "tenant",
        }
        for row in rows
    ]

    admin = _admin()
    try:
        live = await admin.get_mcp_config()
    except DeerFlowAdminError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    finally:
        await admin.aclose()

    return {"platform": platform_rows, "deerflow": live.get("mcp_servers", live)}


@router.post("/mcp")
async def upsert_mcp(
    body: McpCatalogRequest,
    principal: PlatformPrincipal = Depends(require_permission("catalog:write")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Create or update an MCP server and push the whole map to DeerFlow."""
    catalog.validate_secret_refs(*body.env_secret_refs.values(), *body.header_secret_refs.values())
    tenant_id = await _tenant_id(session, principal)
    row = await session.scalar(
        select(McpServerEntry).where(
            McpServerEntry.tenant_id == tenant_id,
            McpServerEntry.installation_id == body.installation_id,
        )
    )
    if row is None:
        row = McpServerEntry(tenant_id=tenant_id, installation_id=body.installation_id)
        session.add(row)
    row.transport = body.transport
    row.command = body.command
    row.args = list(body.args)
    row.url = body.url
    row.env_secret_refs = body.env_secret_refs
    row.header_secret_refs = body.header_secret_refs
    row.enabled = body.enabled
    row.description = body.description
    row.routing = body.routing
    await session.commit()

    admin = _admin()
    try:
        result = await sync_mcp_servers(session, tenant_id, admin)
    except DeerFlowAdminError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    finally:
        await admin.aclose()
    return result


@router.delete("/mcp/{installation_id}")
async def delete_mcp(
    installation_id: str,
    principal: PlatformPrincipal = Depends(require_permission("catalog:write")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Remove an MCP server from the platform and from DeerFlow."""
    tenant_id = await _tenant_id(session, principal)
    row = await session.scalar(
        select(McpServerEntry).where(
            McpServerEntry.tenant_id == tenant_id,
            McpServerEntry.installation_id == installation_id,
        )
    )
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"mcp server {installation_id!r} not found",
        )
    await session.delete(row)
    await session.commit()

    admin = _admin()
    try:
        result = await sync_mcp_servers(session, tenant_id, admin)
    except DeerFlowAdminError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    finally:
        await admin.aclose()
    return result
def _review_failure(exc: SkillReviewError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=str(exc))


async def _deliver_skill(session: AsyncSession, name: str) -> bool:
    """Push the deployment switch of one skill after its review state changed."""
    admin = _admin()
    try:
        return await sync_skill(session, name, admin)
    except DeerFlowAdminError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=(
                f"the review of skill {name!r} was saved, but delivering it to DeerFlow failed: {exc}; "
                "retry with POST /platform/v1/catalog/sync"
            ),
        ) from exc
    finally:
        await admin.aclose()


def _skill_response(row: SkillCatalogEntry, deployment_enabled: bool | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"name": row.name, "enabled": bool(row.enabled), "review": review_dict(row)}
    if deployment_enabled is not None:
        payload["deployment_enabled"] = deployment_enabled
    return payload


@router.get("/skills")
async def list_skills(
    principal: PlatformPrincipal = Depends(require_permission("catalog:read")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """List the skills the deployment knows about with live state and review state.

    ``usable`` is what the tenant's agents can really bind: enabled in the
    deployment and, for a platform managed skill, approved and rolled out to
    this tenant. ``blocked_reason`` says who stopped it and why.
    """
    tenant_id = await _tenant_id(session, principal)
    admin = _admin()
    try:
        live = await admin.list_skills()
    except DeerFlowAdminError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    finally:
        await admin.aclose()

    rows = list(
        await session.scalars(
            select(SkillCatalogEntry).where(
                or_(SkillCatalogEntry.tenant_id == tenant_id, SkillCatalogEntry.tenant_id.is_(None))
            )
        )
    )
    managed = {row.name: row.enabled for row in rows}
    own = {row.name: row for row in rows if row.tenant_id == tenant_id}
    policy = await load_policy(session, tenant_id)

    entries = live.get("skills", [])
    inventory = []
    for entry in entries:
        name = entry.get("name") if isinstance(entry, dict) else getattr(entry, "name", None)
        if not name:
            continue
        enabled = bool(entry.get("enabled", True)) if isinstance(entry, dict) else True
        is_managed = name in policy.enabled
        row = own.get(name)
        inventory.append(
            {
                "name": name,
                "description": (entry.get("description") if isinstance(entry, dict) else None),
                "enabled": enabled,
                "managed": managed.get(name),
                "review": review_dict(row) if row is not None else None,
                "usable": enabled and (name in policy.usable if is_managed else True),
                "blocked_reason": policy.blocked.get(name),
            }
        )

    return {"skills": inventory, "managed": managed}


@router.put("/skills/{name}")
async def set_skill(
    name: str,
    body: SkillStateRequest,
    principal: PlatformPrincipal = Depends(require_permission("catalog:write")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Switch a skill on or off in the deployment.

    Switching on needs an approved skill; switching off is always allowed.
    """
    tenant_id = await _tenant_id(session, principal)
    try:
        row = await skill_review.set_enabled(
            session, tenant_id=tenant_id, name=name, actor=principal.user_id, enabled=body.enabled
        )
    except SkillReviewError as exc:
        raise _review_failure(exc) from exc

    deployed = await _deliver_skill(session, name)
    return {**_skill_response(row, deployed), "enabled": body.enabled}


@router.post("/skills/{name}/submit")
async def submit_skill(
    name: str,
    body: SkillSubmitRequest | None = None,
    principal: PlatformPrincipal = Depends(require_permission("catalog:write")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Send a skill to review (draft or rejected -> pending).

    Until it is approved the skill is switched off in the deployment, even if
    it was running before it was registered.
    """
    tenant_id = await _tenant_id(session, principal)
    try:
        row = await skill_review.submit(
            session,
            tenant_id=tenant_id,
            name=name,
            actor=principal.user_id,
            note=body.note if body else None,
        )
    except SkillReviewError as exc:
        raise _review_failure(exc) from exc
    # A skill that was live before it was registered stays off until it is
    # approved, so the switch is pushed now rather than at the next sync.
    return _skill_response(row, await _deliver_skill(session, name))


@router.post("/skills/{name}/approve")
async def approve_skill(
    name: str,
    body: SkillApproveRequest | None = None,
    principal: PlatformPrincipal = Depends(require_permission("catalog:review")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Approve a pending skill, optionally choosing its gray release."""
    tenant_id = await _tenant_id(session, principal)
    rollout = body.rollout if body else None
    try:
        row = await skill_review.approve(
            session,
            tenant_id=tenant_id,
            name=name,
            actor=principal.user_id,
            allow_self_approval=settings.skill_review_allow_self_approval,
            rollout_mode=rollout.mode if rollout else None,
            rollout_tenants=rollout.tenants if rollout else None,
            note=body.note if body else None,
        )
    except SkillReviewError as exc:
        raise _review_failure(exc) from exc
    return _skill_response(row, await _deliver_skill(session, name))


@router.post("/skills/{name}/reject")
async def reject_skill(
    name: str,
    body: SkillRejectRequest,
    principal: PlatformPrincipal = Depends(require_permission("catalog:review")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Reject a pending skill, or revoke an approved one, with a readable reason."""
    tenant_id = await _tenant_id(session, principal)
    try:
        row = await skill_review.reject(
            session, tenant_id=tenant_id, name=name, actor=principal.user_id, reason=body.reason
        )
    except SkillReviewError as exc:
        raise _review_failure(exc) from exc
    return _skill_response(row, await _deliver_skill(session, name))


@router.put("/skills/{name}/rollout")
async def set_skill_rollout(
    name: str,
    body: SkillRolloutRequest,
    principal: PlatformPrincipal = Depends(require_permission("catalog:review")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Change which tenants an approved skill is rolled out to.

    Agents that are already published keep the whitelist they were published
    with; they pick the new rollout up the next time they are published.
    """
    tenant_id = await _tenant_id(session, principal)
    try:
        row = await skill_review.set_rollout(
            session,
            tenant_id=tenant_id,
            name=name,
            actor=principal.user_id,
            mode=body.mode,
            tenants=body.tenants,
        )
    except SkillReviewError as exc:
        raise _review_failure(exc) from exc
    return _skill_response(row)


@router.get("/skills/{name}/reviews")
async def skill_review_history(
    name: str,
    principal: PlatformPrincipal = Depends(require_permission("catalog:read")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """The audit trail of a skill: who submitted, approved, rejected or rolled it out."""
    tenant_id = await _tenant_id(session, principal)
    return {"name": name, "events": await skill_review.history(session, tenant_id=tenant_id, name=name)}


@router.get("/knowledge-bases")
async def list_knowledge_bases(
    principal: PlatformPrincipal = Depends(require_permission("knowledge:read")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """List the knowledge bases the tenant may bind to an agent.

    Unlike the model, MCP and skill catalogs, this one is not pushed to
    DeerFlow: the datasets live in the retrieval provider, and the platform
    only keeps the tenant facing name and the provider id.
    """
    tenant_id = await _tenant_id(session, principal)
    rows = await list_bases(session, tenant_id)

    agents = list(
        await session.scalars(select(Agent).where(Agent.tenant_id == tenant_id))
    )
    bindings: dict[str, int] = {}
    for agent in agents:
        definition = agent.definition or {}
        names = ((definition.get("knowledge") or {}).get("bases")) or []
        for name in names:
            bindings[name] = bindings.get(name, 0) + 1

    return {
        "knowledge_bases": [
            {
                "name": row.name,
                "display_name": row.display_name,
                "description": row.description,
                "dataset_id": row.dataset_id,
                "provider": row.provider,
                "enabled": bool(row.enabled),
                "platform_wide": row.tenant_id is None,
                "bound_agents": bindings.get(row.name, 0),
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in rows
        ]
    }


@router.post("/knowledge-bases")
async def upsert_knowledge_base(
    body: KnowledgeBaseRequest,
    principal: PlatformPrincipal = Depends(require_permission("knowledge:write")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Create or update a knowledge base of the tenant."""
    tenant_id = await _tenant_id(session, principal)
    row = await session.scalar(
        select(KnowledgeBaseEntry).where(
            KnowledgeBaseEntry.tenant_id == tenant_id,
            KnowledgeBaseEntry.name == body.name,
        )
    )
    if row is None:
        row = KnowledgeBaseEntry(tenant_id=tenant_id, name=body.name)
        session.add(row)
    row.display_name = body.display_name
    row.description = body.description
    row.dataset_id = body.dataset_id
    row.provider = body.provider
    row.enabled = body.enabled
    await session.commit()
    await session.refresh(row)

    return {
        "knowledge_base": {
            "name": row.name,
            "display_name": row.display_name,
            "description": row.description,
            "dataset_id": row.dataset_id,
            "provider": row.provider,
            "enabled": bool(row.enabled),
            "platform_wide": row.tenant_id is None,
        }
    }


@router.put("/knowledge-bases/{name}")
async def set_knowledge_base(
    name: str,
    body: KnowledgeBaseStateRequest,
    principal: PlatformPrincipal = Depends(require_permission("knowledge:write")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Enable or disable a knowledge base."""
    tenant_id = await _tenant_id(session, principal)
    row = await session.scalar(
        select(KnowledgeBaseEntry).where(
            KnowledgeBaseEntry.tenant_id == tenant_id, KnowledgeBaseEntry.name == name
        )
    )
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"knowledge base {name!r} not found",
        )
    row.enabled = body.enabled
    await session.commit()
    return {"name": name, "enabled": body.enabled}


@router.delete("/knowledge-bases/{name}")
async def delete_knowledge_base(
    name: str,
    principal: PlatformPrincipal = Depends(require_permission("knowledge:write")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Remove a knowledge base from the tenant catalog."""
    tenant_id = await _tenant_id(session, principal)
    row = await session.scalar(
        select(KnowledgeBaseEntry).where(
            KnowledgeBaseEntry.tenant_id == tenant_id, KnowledgeBaseEntry.name == name
        )
    )
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"knowledge base {name!r} not found",
        )
    await session.delete(row)
    await session.commit()
    return {"name": name, "deleted": True}


@router.get("/verify")
async def verify_catalog(
    principal: PlatformPrincipal = Depends(require_permission("catalog:read")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Read the live deployment back and report where it disagrees.

    A sync answering "pushed" only proves the call did not raise. This asks
    the deployment what it actually holds, so "delivered" and "in effect"
    stop being the same claim. The response is a report, not an error: a
    catalog that cannot be read is listed with its reason while the others
    are still checked.
    """
    tenant_id = await _tenant_id(session, principal)
    admin = _admin()
    try:
        return await verify_all(session, tenant_id, admin)
    finally:
        await admin.aclose()


@router.post("/sync", response_model=CatalogSyncResponse)
async def sync_catalog(
    verify: bool = False,
    principal: PlatformPrincipal = Depends(require_permission("catalog:write")),
    session: AsyncSession = Depends(get_session),
) -> CatalogSyncResponse:
    """Push every platform catalog to the DeerFlow deployment.

    ``verify=true`` reads the deployment back in the same call: the operator
    sees whether the push took effect instead of finding out later.
    """
    tenant_id = await _tenant_id(session, principal)
    admin = _admin()
    try:
        result = await sync_all(session, tenant_id, admin)
        response = CatalogSyncResponse(**result)
        if verify:
            response.verification = await verify_all(session, tenant_id, admin)
        return response
    except DeerFlowAdminError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    finally:
        await admin.aclose()
