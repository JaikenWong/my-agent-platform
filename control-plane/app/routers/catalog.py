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
    SkillStateRequest,
)
from app.security import PlatformPrincipal, get_principal, require_permission
from app.services.catalog import sync_all, sync_mcp_servers, sync_models, sync_skills, verify_all
from app.services.knowledge import list_bases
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
@router.get("/skills")
async def list_skills(
    principal: PlatformPrincipal = Depends(require_permission("catalog:read")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """List the skills the deployment knows about with their live state."""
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

    entries = live.get("skills", [])
    inventory = []
    for entry in entries:
        name = entry.get("name") if isinstance(entry, dict) else getattr(entry, "name", None)
        if not name:
            continue
        inventory.append(
            {
                "name": name,
                "description": (entry.get("description") if isinstance(entry, dict) else None),
                "enabled": bool(entry.get("enabled", True)) if isinstance(entry, dict) else True,
                "managed": managed.get(name),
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
    """Enable or disable a skill and apply it to the deployment."""
    tenant_id = await _tenant_id(session, principal)
    row = await session.scalar(
        select(SkillCatalogEntry).where(
            SkillCatalogEntry.tenant_id == tenant_id, SkillCatalogEntry.name == name
        )
    )
    if row is None:
        row = SkillCatalogEntry(tenant_id=tenant_id, name=name)
        session.add(row)
    row.enabled = body.enabled
    await session.commit()

    admin = _admin()
    try:
        await admin.set_skill_enabled(name, body.enabled)
    except DeerFlowAdminError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    finally:
        await admin.aclose()

    return {"name": name, "enabled": body.enabled}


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
