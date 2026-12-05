"""Platform principal resolution.

The control plane authenticates the end user at its own edge (OIDC in front
of the console). Everything downstream works with a PlatformPrincipal that
carries the composite identity used to derive the DeerFlow user bucket.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import get_session
from app.identity import build_deerflow_user_id


@dataclass(frozen=True)
class PlatformPrincipal:
    tenant_slug: str
    user_id: str
    role: str
    deerflow_user_id: str


async def get_principal(
    x_platform_tenant: str = Header(..., alias="X-Platform-Tenant"),
    x_platform_user: str = Header(..., alias="X-Platform-User"),
    x_platform_role: str = Header("member", alias="X-Platform-Role"),
    session: AsyncSession = Depends(get_session),
) -> PlatformPrincipal:
    """Resolve the caller's platform identity.

    The headers are placeholders for the real OIDC-derived identity. They are
    trusted only because the console-facing edge strips and re-injects them;
    the gateway must never be reachable with these headers set by a client.

    The mapping to the DeerFlow user id is recorded on first use so that
    runtime callbacks carrying only the DeerFlow id (the quota middleware,
    for example) can be resolved back to a tenant.
    """
    if not x_platform_tenant.strip():
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="missing tenant")
    if not x_platform_user.strip():
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="missing user")

    deerflow_user_id = build_deerflow_user_id(
        x_platform_tenant.strip(),
        x_platform_user.strip(),
        namespace=settings.user_id_namespace,
    )

    principal = PlatformPrincipal(
        tenant_slug=x_platform_tenant.strip(),
        user_id=x_platform_user.strip(),
        role=x_platform_role.strip() or "member",
        deerflow_user_id=deerflow_user_id,
    )

    await record_user_mapping(session, principal)
    return principal


async def record_user_mapping(session: AsyncSession, principal: PlatformPrincipal) -> None:
    """Persist the platform-user to DeerFlow-user mapping."""
    from sqlalchemy import select

    from app.models import User
    from app.services.tenants import resolve_tenant_id

    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    existing = await session.scalar(
        select(User).where(User.tenant_id == tenant_id, User.external_subject == principal.user_id)
    )
    if existing is not None:
        if existing.deerflow_user_id != principal.deerflow_user_id:
            existing.deerflow_user_id = principal.deerflow_user_id
            await session.commit()
        return

    session.add(
        User(
            tenant_id=tenant_id,
            external_subject=principal.user_id,
            role=principal.role,
            deerflow_user_id=principal.deerflow_user_id,
        )
    )
    await session.commit()


def internal_auth_headers(owner_user_id: str) -> dict[str, str]:
    """Headers for a trusted internal call to the DeerFlow Gateway.

    DeerFlow validates the shared internal token and then normalises the owner
    id through make_safe_user_id, which is what scopes agent definitions,
    memory, uploads and sub-agent directories to this principal.
    """
    token = os.environ.get("DEER_FLOW_INTERNAL_AUTH_TOKEN", "")
    if not token:
        raise RuntimeError(
            "DEER_FLOW_INTERNAL_AUTH_TOKEN is not configured; "
            "the control plane cannot call the DeerFlow Gateway as a trusted internal caller."
        )
    return {
        "X-DeerFlow-Internal-Token": token,
        "X-DeerFlow-Owner-User-Id": owner_user_id,
    }
