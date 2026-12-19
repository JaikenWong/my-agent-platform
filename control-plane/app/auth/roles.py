"""Platform roles and the permissions they carry.

The role comes from the identity provider, never from a request header:
Keycloak puts it in the claims, Feishu has no role concept so it comes
from the configured owner list.
"""

from __future__ import annotations

from typing import Any

ROLE_OWNER = "owner"
ROLE_ADMIN = "admin"
ROLE_MEMBER = "member"
# Machine scraper for GET /platform/v1/metrics (Bearer PLATFORM_METRICS_TOKEN).
# Not issued by any IdP; only constructed inside get_metrics_principal.
ROLE_METRICS_SCRAPER = "metrics_scraper"
ROLES = (ROLE_OWNER, ROLE_ADMIN, ROLE_MEMBER, ROLE_METRICS_SCRAPER)

# What each role may do. The permission names follow the resource:action
# shape DeerFlow uses, so the two sides read the same way.
PERMISSIONS: dict[str, frozenset[str]] = {
    ROLE_OWNER: frozenset(
        {
            "agents:read",
            "agents:write",
            "agents:publish",
            "a2a:read",
            "a2a:write",
            "versions:read",
            "versions:write",
            "catalog:read",
            "catalog:write",
            # Approving, rejecting and rolling out a skill (R-2.9). Owner only,
            # so an admin can submit a skill but never approve it.
            "catalog:review",
            "knowledge:read",
            "knowledge_eval:write",
            "knowledge:write",
            "traces:read",
            "langfuse:read",
            "usage:read",
            "alerts:read",
            "quota:read",
            "audit:read",
            "channels:read",
            "channels:write",
            "confirmations:read",
            "confirmations:write",
            "authz:read",
            "authz:write",
            "runtime:write",
            "lab:write",
            "runtime:read",
            "lab:read",
            "logs:read",
        }
    ),
    ROLE_ADMIN: frozenset(
        {
            "agents:read",
            "agents:write",
            "agents:publish",
            "a2a:read",
            "a2a:write",
            "versions:read",
            "versions:write",
            "catalog:read",
            "catalog:write",
            "knowledge:read",
            "knowledge_eval:write",
            "knowledge:write",
            "traces:read",
            "langfuse:read",
            "usage:read",
            "alerts:read",
            "quota:read",
            "audit:read",
            "channels:read",
            "channels:write",
            "confirmations:read",
            "confirmations:write",
            "authz:read",
            "authz:write",
            "runtime:write",
            "lab:write",
            "runtime:read",
            "lab:read",
            "logs:read",
        }
    ),
    # A member works with the agents of their tenant and reads the catalog,
    # but does not change what the deployment offers.
    ROLE_MEMBER: frozenset(
        {
            "agents:read",
            "agents:write",
            "agents:publish",
            "catalog:read",
            "knowledge:read",
            "knowledge_eval:write",
            "traces:read",
            "usage:read",
            "alerts:read",
            "quota:read",
            "channels:read",
            "confirmations:read",
            "authz:read",
            "runtime:read",
            "lab:read",
            "logs:read",
        }
    ),
    # Read-only scrape identity: Prometheus (and similar) with PLATFORM_METRICS_TOKEN.
    ROLE_METRICS_SCRAPER: frozenset(
        {
            "traces:read",
            "alerts:read",
            "usage:read",
        }
    ),
}


def normalise(role: str | None) -> str:
    """Map whatever the provider said onto a platform role."""
    if not role:
        return ROLE_MEMBER
    lowered = role.strip().lower()
    if lowered in ROLES:
        return lowered
    if lowered in ("administrator", "admin", "is_admin"):
        return ROLE_ADMIN
    if lowered in ("owner", "platform-owner", "superuser"):
        return ROLE_OWNER
    return ROLE_MEMBER


def role_from_claims(claims: dict[str, Any] | None) -> str | None:
    """Find a platform role in the claims an identity provider returned.

    Keycloak puts realm roles in ``realm_access.roles``; other providers
    use a plain ``roles`` or ``groups`` claim.
    """
    if not claims:
        return None
    candidates: list[str] = []
    realm_access = claims.get("realm_access")
    if isinstance(realm_access, dict):
        roles = realm_access.get("roles")
        if isinstance(roles, list):
            candidates.extend(str(item) for item in roles)
    for name in ("roles", "role", "groups"):
        value = claims.get(name)
        if isinstance(value, str):
            candidates.append(value)
        elif isinstance(value, list):
            candidates.extend(str(item) for item in value)
    found = {candidate.strip().lower() for candidate in candidates}
    for role in (ROLE_OWNER, ROLE_ADMIN, ROLE_MEMBER):
        if role in found:
            return role
    return None


def can(role: str, permission: str) -> bool:
    """Whether a role carries a permission."""
    return permission in PERMISSIONS.get(normalise(role), frozenset())