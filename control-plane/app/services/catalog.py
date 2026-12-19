"""Catalog delivery: platform catalog -> DeerFlow runtime.

The platform owns the catalog of its DeerFlow deployment. A sync renders
the platform rows into the shape DeerFlow expects and pushes them through
its admin APIs, which apply the change without a gateway restart.

Ownership model:

* models  - upsert only. A model is removed from DeerFlow only through the
            explicit delete path, so an operator profile is never lost.
* mcp     - the platform owns the whole server map. A sync replaces it,
            because DeerFlow exposes the map as one unit.
* skills  - the platform owns the enabled state of the skills it knows, and
            only an approved skill may be on (R-2.9). Skill content stays in
            the deployment skill directories.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.deerflow.admin import DeerFlowAdminClient, DeerFlowAdminError
from app.models import McpServerEntry, ModelCatalogEntry, SkillCatalogEntry
from app.services.skill_review import deployment_enabled


class CatalogSyncError(RuntimeError):
    """A catalog sync failed."""


def validate_secret_refs(*refs: str | None) -> None:
    for ref in refs:
        if ref and ref.upper().startswith(("PLATFORM_LANGFUSE_", "LANGFUSE_", "NATIVE_MODEL_")):
            raise CatalogSyncError("平台观测与执行进程的凭据不能用作目录密钥。")


def _catalog_secret(ref: str) -> str | None:
    # Also protect against references persisted before validation was added.
    validate_secret_refs(ref)
    return os.environ.get(ref)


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
        key = _catalog_secret(row.secret_ref)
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
            value = _catalog_secret(ref)
            if value:
                env[name] = value
        if env:
            server["env"] = env
    else:
        server["url"] = row.url
        headers: dict[str, Any] = {}
        for name, ref in (row.header_secret_refs or {}).items():
            value = _catalog_secret(ref)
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
    # The managed model catalog is deployment level: one encrypted catalog
    # holds every model, and the agent whitelist narrows it per agent.
    rows = list(await session.scalars(select(ModelCatalogEntry)))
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
    # Every tenant's servers live in the one deployment. The agent whitelist
    # is what keeps a tenant from reaching another tenant's server.
    rows = list(await session.scalars(select(McpServerEntry)))
    servers = {row.installation_id: render_mcp_server(row) for row in rows}
    await admin.put_mcp_config(servers)
    return {"pushed": sorted(servers), "removed": 0}


async def sync_skills(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    admin: DeerFlowAdminClient,
) -> dict[str, Any]:
    """Apply the skills' deployment switch to DeerFlow.

    A skill is only switched on when an approved row says so (R-2.9): the
    review state gates the switch, whatever the ``enabled`` flag holds.
    """
    rows = list(await session.scalars(select(SkillCatalogEntry)))
    pushed: list[str] = []
    errors: list[str] = []
    for name, enabled in sorted(deployment_enabled(rows).items()):
        try:
            await admin.set_skill_enabled(name, enabled)
            pushed.append(name)
        except DeerFlowAdminError as exc:
            errors.append(f"{name}: {exc}")
    return {"pushed": pushed, "errors": errors}


async def sync_skill(session: AsyncSession, name: str, admin: DeerFlowAdminClient) -> bool:
    """Push the deployment switch of one skill and return what was pushed."""
    rows = list(await session.scalars(select(SkillCatalogEntry).where(SkillCatalogEntry.name == name)))
    enabled = deployment_enabled(rows).get(name, False)
    await admin.set_skill_enabled(name, enabled)
    return enabled


async def sync_all(
    session: AsyncSession,
    tenant_id: uuid.UUID | None,
    admin: DeerFlowAdminClient,
) -> dict[str, Any]:
    """Push every catalog to DeerFlow and report what happened.

    The deployment hosts every tenant's entries; the agent whitelist is what
    narrows them per agent, so the sync pushes the whole catalog.
    """
    models = await sync_models(session, tenant_id, admin)
    mcp = await sync_mcp_servers(session, tenant_id, admin)
    skills = await sync_skills(session, tenant_id, admin)
    return {"models": models, "mcp": mcp, "skills": skills}


# --- read-back: did the push actually take effect? -----------------------

# A sync returning "pushed" only proves the call did not raise. The
# deployment can still disagree: a save that lost a race, a hand edit to
# the extensions document, a gateway restarted onto an older file. These
# functions read the live side back and report the difference, so "it was
# delivered" and "it is in effect" stop being the same claim.


@dataclass(frozen=True, slots=True)
class Drift:
    """One disagreement between the platform row and the live deployment."""

    catalog: str
    name: str
    problem: str
    expected: Any = None
    actual: Any = None

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "catalog": self.catalog,
            "name": self.name,
            "problem": self.problem,
        }
        if self.expected is not None:
            payload["expected"] = self.expected
        if self.actual is not None:
            payload["actual"] = self.actual
        return payload


def _live_models(items: Any) -> dict[str, dict[str, Any]]:
    """Index the live managed models by name, ignoring unreadable entries."""
    live: dict[str, dict[str, Any]] = {}
    for item in items or []:
        if isinstance(item, dict) and item.get("name"):
            live[str(item["name"])] = item
    return live


def _live_mcp_servers(payload: Any) -> dict[str, Any]:
    """Index the live MCP map.

    DeerFlow answers with ``{"mcp_servers": {...}}``; a bare map is accepted
    too, so an upstream shape change degrades to "no servers found" instead
    of a crash.
    """
    if not isinstance(payload, dict):
        return {}
    servers = payload.get("mcp_servers")
    if servers is None:
        servers = payload.get("servers")
    if servers is None:
        servers = {key: value for key, value in payload.items() if isinstance(value, dict)}
    if not isinstance(servers, dict):
        return {}
    return {str(key): value for key, value in servers.items() if isinstance(value, dict)}


def _live_skills(payload: Any) -> dict[str, Any]:
    """Index the live skills, accepting the shapes DeerFlow has used."""
    if not isinstance(payload, dict):
        return {}
    skills = payload.get("skills")
    if isinstance(skills, dict):
        return {
            str(name): (value if isinstance(value, dict) else {"enabled": value})
            for name, value in skills.items()
        }
    if isinstance(skills, list):
        live: dict[str, Any] = {}
        for item in skills:
            if isinstance(item, str):
                live[item] = {}
            elif isinstance(item, dict):
                name = item.get("name") or item.get("skill")
                if name:
                    live[str(name)] = item
        return live
    return {}


async def verify_models(
    session: AsyncSession,
    tenant_id: uuid.UUID | None,
    admin: DeerFlowAdminClient,
) -> dict[str, Any]:
    """Check every platform model against the live managed catalog."""
    rows = list(await session.scalars(select(ModelCatalogEntry)))
    try:
        live = _live_models(await admin.list_managed_models())
    except DeerFlowAdminError as exc:
        return {"catalog": "models", "expected": len(rows), "drift": [], "error": str(exc)}

    drift: list[Drift] = []
    for row in rows:
        item = live.get(row.name)
        if item is None:
            drift.append(Drift("models", row.name, "missing", expected=row.model))
            continue
        if "enabled" in item and bool(item["enabled"]) != bool(row.enabled):
            drift.append(
                Drift("models", row.name, "enabled_mismatch", bool(row.enabled), bool(item["enabled"]))
            )
        if item.get("model") not in (None, row.model):
            drift.append(Drift("models", row.name, "model_mismatch", row.model, item.get("model")))
    return {
        "catalog": "models",
        "expected": len(rows),
        "drift": [item.as_dict() for item in drift],
    }


async def verify_mcp_servers(
    session: AsyncSession,
    tenant_id: uuid.UUID | None,
    admin: DeerFlowAdminClient,
) -> dict[str, Any]:
    """Check the live MCP map against the platform, both directions.

    The platform owns this map as a whole, so a server the platform does not
    know is drift too: someone edited the deployment directly and the next
    sync will silently remove it.
    """
    rows = list(await session.scalars(select(McpServerEntry)))
    expected = {row.installation_id: row for row in rows}
    try:
        live = _live_mcp_servers(await admin.get_mcp_config())
    except DeerFlowAdminError as exc:
        return {"catalog": "mcp", "expected": len(expected), "drift": [], "error": str(exc)}

    drift: list[Drift] = []
    for name, row in expected.items():
        item = live.get(name)
        if item is None:
            drift.append(Drift("mcp", name, "missing", expected=True))
            continue
        if "enabled" in item and bool(item["enabled"]) != bool(row.enabled):
            drift.append(
                Drift("mcp", name, "enabled_mismatch", bool(row.enabled), bool(item["enabled"]))
            )
    for name in live:
        if name not in expected:
            drift.append(Drift("mcp", name, "unexpected", expected=False, actual=True))
    return {
        "catalog": "mcp",
        "expected": len(expected),
        "drift": [item.as_dict() for item in drift],
    }


async def verify_skills(
    session: AsyncSession,
    tenant_id: uuid.UUID | None,
    admin: DeerFlowAdminClient,
) -> dict[str, Any]:
    """Check the enable state of the skills the platform knows.

    A skill the platform does not know is not drift: skill content lives in
    the deployment directories, and the platform only owns the switch of the
    entries it has a row for. The expected switch folds in the review state:
    a skill that is not approved must be off in the deployment.
    """
    rows = list(await session.scalars(select(SkillCatalogEntry)))
    expected = deployment_enabled(rows)
    try:
        live = _live_skills(await admin.list_skills())
    except DeerFlowAdminError as exc:
        return {"catalog": "skills", "expected": len(expected), "drift": [], "error": str(exc)}

    drift: list[Drift] = []
    for name, want in sorted(expected.items()):
        item = live.get(name)
        if item is None:
            drift.append(Drift("skills", name, "missing", expected=want))
            continue
        if "enabled" in item and bool(item["enabled"]) != want:
            drift.append(Drift("skills", name, "enabled_mismatch", want, bool(item["enabled"])))
    return {
        "catalog": "skills",
        "expected": len(expected),
        "drift": [item.as_dict() for item in drift],
    }


async def verify_all(
    session: AsyncSession,
    tenant_id: uuid.UUID | None,
    admin: DeerFlowAdminClient,
) -> dict[str, Any]:
    """Read every catalog back and say whether the deployment agrees.

    A catalog that cannot be read is reported rather than raised: a partial
    answer ("models agree, MCP could not be read") is more useful to an
    operator than a 502 that hides the two catalogs that are fine.
    """
    catalogs = {
        "models": await verify_models(session, tenant_id, admin),
        "mcp": await verify_mcp_servers(session, tenant_id, admin),
        "skills": await verify_skills(session, tenant_id, admin),
    }
    drift = [entry for catalog in catalogs.values() for entry in catalog["drift"]]
    errors = [
        f"{name}: {catalog['error']}"
        for name, catalog in catalogs.items()
        if catalog.get("error")
    ]
    return {
        "verified": not drift and not errors,
        "checked_at": datetime.now(UTC).isoformat(),
        "catalogs": catalogs,
        "drift": drift,
        "errors": errors,
    }
