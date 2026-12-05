"""Catalog delivery: platform catalog -> DeerFlow runtime.

The platform owns the catalog of its DeerFlow deployment. A sync renders
the platform rows into the shape DeerFlow expects and pushes them through
its admin APIs, which apply the change without a gateway restart.

Ownership model:

* models  - upsert only. A model is removed from DeerFlow only through the
            explicit delete path, so an operator profile is never lost.
* mcp     - the platform owns the whole server map. A sync replaces it,
            because DeerFlow exposes the map as one unit.
* skills  - the platform owns the enabled state of the skills it knows.
            Skill content stays in the deployment skill directories.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.deerflow.admin import DeerFlowAdminClient, DeerFlowAdminError
from app.models import McpServerEntry, ModelCatalogEntry, SkillCatalogEntry


class CatalogSyncError(RuntimeError):
    """A catalog sync failed."""


def render_managed_model(row: ModelCatalogEntry) -> dict[str, Any]:
    """Render a platform model row into DeerFlow's ManagedModel shape."""
    profile: dict[str, Any] = {
        "name": row.name,
        "provider": row.provider or "openai-compatible",
        "display_name": row.name,
        "model": row.model,
        "enabled": bool(row.enabled),
    }
    if row.base_url:
        profile["base_url"] = row.base_url
    if row.secret_ref:
        key = os.environ.get(row.secret_ref)
        if key:
            profile["api_key"] = key
    capabilities = row.capabilities or {}
    if "context_window" in capabilities:
        profile["context_window"] = int(capabilities["context_window"])
    if "max_tokens" in capabilities:
        profile["max_tokens"] = int(capabilities["max_tokens"])
    if "supports_vision" in capabilities:
        profile["supports_vision"] = bool(capabilities["supports_vision"])
    return profile


def render_mcp_server(row: McpServerEntry) -> dict[str, Any]:
    """Render a platform MCP row into DeerFlow's McpServerConfig shape."""
    server: dict[str, Any] = {
        "enabled": bool(row.enabled),
        "type": row.transport,
        # Pin the installation id explicitly. Without it DeerFlow derives a
        # uuid5 from the server name, and an agent's mcp_plugins whitelist
        # has to carry that opaque id. Pinning it keeps one stable,
        # human-readable identifier across the catalog and the agent.
        "capability": {"id": row.installation_id},
    }
    if row.transport == "stdio":
        server["command"] = row.command
        server["args"] = list(row.args or [])
        env: dict[str, Any] = {}
        for name, ref in (row.env_secret_refs or {}).items():
            value = os.environ.get(ref)
            if value:
                env[name] = value
        if env:
            server["env"] = env
    else:
        server["url"] = row.url
        headers: dict[str, Any] = {}
        for name, ref in (row.header_secret_refs or {}).items():
            value = os.environ.get(ref)
            if value:
                headers[name] = value
        if headers:
            server["headers"] = headers
    if row.description:
        server["description"] = row.description
    if row.routing:
        server["routing"] = row.routing
    return server


async def sync_models(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    admin: DeerFlowAdminClient,
) -> dict[str, Any]:
    """Upsert the tenant's models into DeerFlow's managed model catalog."""
    rows = list(
        await session.scalars(
            select(ModelCatalogEntry).where(
                or_(ModelCatalogEntry.tenant_id == tenant_id, ModelCatalogEntry.tenant_id.is_(None))
            )
        )
    )
    pushed: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []

    # Updating an existing managed model needs the revision it currently
    # carries, so read the catalog first and use it for the write.
    revisions: dict[str, str] = {}
    try:
        for item in await admin.list_managed_models():
            if isinstance(item, dict) and item.get("name") and item.get("revision"):
                revisions[str(item["name"])] = str(item["revision"])
    except DeerFlowAdminError:
        pass

    for row in rows:
        profile = render_managed_model(row)
        if row.provider != "openai-compatible" and not profile.get("api_key"):
            skipped.append(row.name)
            continue
        try:
            await admin.save_managed_model(profile, expected_revision=revisions.get(row.name))
            pushed.append(row.name)
        except DeerFlowAdminError as exc:
            errors.append(f"{row.name}: {exc}")
    return {"pushed": pushed, "skipped": skipped, "errors": errors}


async def sync_mcp_servers(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    admin: DeerFlowAdminClient,
) -> dict[str, Any]:
    """Replace DeerFlow's MCP server map with the platform's."""
    rows = list(
        await session.scalars(
            select(McpServerEntry).where(
                or_(McpServerEntry.tenant_id == tenant_id, McpServerEntry.tenant_id.is_(None))
            )
        )
    )
    servers = {row.installation_id: render_mcp_server(row) for row in rows}
    await admin.put_mcp_config(servers)
    return {"pushed": sorted(servers), "removed": 0}


async def sync_skills(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    admin: DeerFlowAdminClient,
) -> dict[str, Any]:
    """Apply the tenant's skill enablement to DeerFlow."""
    rows = list(
        await session.scalars(
            select(SkillCatalogEntry).where(
                or_(SkillCatalogEntry.tenant_id == tenant_id, SkillCatalogEntry.tenant_id.is_(None))
            )
        )
    )
    pushed: list[str] = []
    errors: list[str] = []
    for row in rows:
        try:
            await admin.set_skill_enabled(row.name, bool(row.enabled))
            pushed.append(row.name)
        except DeerFlowAdminError as exc:
            errors.append(f"{row.name}: {exc}")
    return {"pushed": pushed, "errors": errors}


async def sync_all(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    admin: DeerFlowAdminClient,
) -> dict[str, Any]:
    """Push every catalog to DeerFlow and report what happened."""
    models = await sync_models(session, tenant_id, admin)
    mcp = await sync_mcp_servers(session, tenant_id, admin)
    skills = await sync_skills(session, tenant_id, admin)
    return {"models": models, "mcp": mcp, "skills": skills}
