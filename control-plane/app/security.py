"""Platform principal resolution.

The control plane authenticates the end user at its own edge (OIDC in front
of the console). Everything downstream works with a PlatformPrincipal that
carries the composite identity used to derive the DeerFlow user bucket.
"""

from __future__ import annotations

import hmac
import os
from dataclasses import dataclass

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import build_provider
from app.auth.roles import ROLE_METRICS_SCRAPER, can
from app.auth.session import SESSION_COOKIE, load_session
from app.config import settings
from app.db import get_session
from app.identity import build_deerflow_user_id
from app.logs import set_context
from app.models import Tenant, User


@dataclass(frozen=True)
class PlatformPrincipal:
    tenant_slug: str
    user_id: str
    role: str
    deerflow_user_id: str


def _bearer_token(request: Request) -> str | None:
    """Return the raw Bearer token from Authorization, or None."""
    header = request.headers.get("Authorization") or request.headers.get("authorization")
    if not header:
        return None
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        return None
    return value.strip()


async def get_principal(
    request: Request,
    x_platform_tenant: str | None = Header(None, alias="X-Platform-Tenant"),
    x_platform_user: str | None = Header(None, alias="X-Platform-User"),
    x_platform_role: str | None = Header(None, alias="X-Platform-Role"),
    session: AsyncSession = Depends(get_session),
) -> PlatformPrincipal:
    """Resolve the caller's platform identity.

    With an identity provider configured the session cookie decides who the
    caller is; the session was opened by the login round trip and cannot be
    forged. The placeholder headers are only honoured in the development
    mode, where nobody authenticates at all.

    The mapping to the DeerFlow user id is recorded on first use so that
    runtime callbacks carrying only the DeerFlow id (the quota middleware,
    for example) can be resolved back to a tenant.
    """
    provider = build_provider()
    if provider.name == "dev":
        return await _principal_from_headers(
            session,
            tenant=x_platform_tenant,
            user=x_platform_user,
            role=x_platform_role,
        )

    token = request.cookies.get(SESSION_COOKIE)
    row = await load_session(session, token)
    if row is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="not signed in")

    user = await session.get(User, row.user_id)
    tenant = await session.get(Tenant, row.tenant_id)
    if user is None or tenant is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="not signed in")

    # The log lines of this request belong to this tenant.
    set_context(tenant=tenant.slug, trace_id=request.headers.get("X-Trace-Id"))

    deerflow_user_id = build_deerflow_user_id(
        str(tenant.id),
        user.external_subject,
        namespace=settings.user_id_namespace,
    )
    if user.deerflow_user_id != deerflow_user_id:
        user.deerflow_user_id = deerflow_user_id
        await session.commit()

    return PlatformPrincipal(
        tenant_slug=tenant.slug,
        user_id=user.external_subject,
        role=user.role,
        deerflow_user_id=deerflow_user_id,
    )


async def _principal_from_headers(
    session: AsyncSession,
    *,
    tenant: str | None,
    user: str | None,
    role: str | None,
) -> PlatformPrincipal:
    """Resolve the identity from the development headers."""
    if not tenant or not tenant.strip():
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="missing tenant")
    if not user or not user.strip():
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="missing user")

    deerflow_user_id = build_deerflow_user_id(
        tenant.strip(),
        user.strip(),
        namespace=settings.user_id_namespace,
    )

    # The development provider does not authenticate anybody, so the default
    # role is the full one. The real providers take the role from the claims
    # or from the configured owner list.
    principal = PlatformPrincipal(
        tenant_slug=tenant.strip(),
        user_id=user.strip(),
        role=(role or "owner").strip() or "owner",
        deerflow_user_id=deerflow_user_id,
    )

    await record_user_mapping(session, principal)
    return principal


async def get_metrics_principal(
    request: Request,
    x_platform_tenant: str | None = Header(None, alias="X-Platform-Tenant"),
    x_platform_user: str | None = Header(None, alias="X-Platform-User"),
    x_platform_role: str | None = Header(None, alias="X-Platform-Role"),
    session: AsyncSession = Depends(get_session),
) -> PlatformPrincipal:
    """Resolve identity for ``GET /platform/v1/metrics``.

    Prefer the machine scrape path when ``PLATFORM_METRICS_TOKEN`` is set and
    the request carries a matching ``Authorization: Bearer …`` plus
    ``X-Platform-Tenant``. Otherwise fall through to the normal session /
    dev-header principal. The scraper role only carries read permissions for
    observability surfaces; it is never issued by an IdP.
    """
    expected = (settings.metrics_token or "").strip()
    presented = _bearer_token(request)
    if expected and presented is not None and hmac.compare_digest(presented, expected):
        tenant = (x_platform_tenant or "").strip()
        if not tenant:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="metrics scrape requires X-Platform-Tenant",
            )
        set_context(tenant=tenant, trace_id=request.headers.get("X-Trace-Id"))
        return PlatformPrincipal(
            tenant_slug=tenant,
            user_id="metrics-scraper",
            role=ROLE_METRICS_SCRAPER,
            deerflow_user_id=build_deerflow_user_id(
                tenant,
                "metrics-scraper",
                namespace=settings.user_id_namespace,
            ),
        )

    return await get_principal(
        request,
        x_platform_tenant=x_platform_tenant,
        x_platform_user=x_platform_user,
        x_platform_role=x_platform_role,
        session=session,
    )


def require_permission(permission: str, *, principal_dependency=None):
    """Return a dependency that checks the caller's role.

    The role comes from the identity provider, so the check is the same
    wherever the request comes from. A denial is a 403: the caller is known,
    it is just not allowed to do this.

    ``principal_dependency`` defaults to ``get_principal``; the metrics
    router passes ``get_metrics_principal`` so a scrape token is accepted.
    """
    resolve = principal_dependency or get_principal

    async def dependency(
        principal: PlatformPrincipal = Depends(resolve),
    ) -> PlatformPrincipal:
        if not can(principal.role, permission):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"the role {principal.role!r} is not allowed to {permission}",
            )
        return principal

    return dependency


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
