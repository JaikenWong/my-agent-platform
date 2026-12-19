"""Login, callback and logout for the platform edge.

The browser talks to the platform, not to the identity provider, so the
provider is an implementation detail of this router:

    GET  /platform/v1/auth/login     start the round trip
    GET  /platform/v1/auth/callback  finish it and open a session
    GET  /platform/v1/auth/me        who am I
    POST /platform/v1/auth/logout    close the session
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import get_session
from app.auth import IdentityError, build_provider, create_session, delete_session
from app.auth.base import ExternalIdentity
from app.auth.roles import ROLE_MEMBER, ROLE_OWNER, role_from_claims
from app.auth.session import (
    SESSION_COOKIE,
    STATE_COOKIE,
    STATE_TTL_SECONDS,
    issue_state,
    load_session,
    pkce_challenge,
    read_state,
)
from app.models import IdentityLink, Tenant, User
from app.services.tenants import resolve_tenant_id

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/platform/v1/auth", tags=["auth"])


def _redirect_uri() -> str:
    """The URL Feishu redirects back to."""
    explicit = getattr(settings, "feishu_redirect_uri", "")
    if explicit:
        return explicit
    base = (settings.public_url or "").rstrip("/")
    return base + "/platform/v1/auth/callback"


def _console_url() -> str:
    """Where the browser lands after a successful login."""
    base = (settings.public_url or "").rstrip("/")
    return base + "/"


async def _resolve_identity(session: AsyncSession, identity: ExternalIdentity) -> tuple[Tenant, User]:
    """Map an external identity onto a platform tenant and user."""
    tenant: Tenant | None = None
    if identity.external_tenant:
        link = await session.scalar(
            select(IdentityLink).where(
                IdentityLink.provider == identity.provider,
                IdentityLink.external_tenant == identity.external_tenant,
            )
        )
        if link is not None:
            tenant = await session.get(Tenant, link.tenant_id)

    if tenant is None:
        slug = _tenant_slug(identity)
        tenant_id = await resolve_tenant_id(session, slug, name=slug)
        tenant = await session.get(Tenant, tenant_id)
        if identity.external_tenant and tenant is not None:
            session.add(
                IdentityLink(
                    provider=identity.provider,
                    external_tenant=identity.external_tenant,
                    tenant_id=tenant.id,
                )
            )

    assert tenant is not None
    user = await session.scalar(
        select(User).where(
            User.tenant_id == tenant.id,
            User.external_subject == identity.subject,
        )
    )
    role = _role_for(identity)
    from app.identity import build_deerflow_user_id

    deerflow_user_id = build_deerflow_user_id(
        str(tenant.id),
        identity.subject,
        namespace=settings.user_id_namespace,
    )
    if user is None:
        user = User(
            tenant_id=tenant.id,
            external_subject=identity.subject,
            email=identity.email,
            display_name=identity.display_name,
            role=role,
            deerflow_user_id=deerflow_user_id,
        )
        session.add(user)
    else:
        if identity.email and user.email != identity.email:
            user.email = identity.email
        if identity.display_name and user.display_name != identity.display_name:
            user.display_name = identity.display_name
        user.role = role
        # Existing rows may still hold a pre-cap id that DeerFlow cannot store.
        user.deerflow_user_id = deerflow_user_id

    await session.commit()
    await session.refresh(user)
    return tenant, user


def _tenant_slug(identity: ExternalIdentity) -> str:
    """The slug of the tenant an external identity lands in."""
    external = identity.external_tenant or identity.subject
    slug = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in external).strip("-")
    return (identity.provider + "-" + slug)[:100]


def _role_for(identity: ExternalIdentity) -> str:
    """The platform role of a user.

    The provider's claims win; the configured owner list is the fallback,
    because Feishu does not carry roles.
    """
    owners = {item.strip() for item in (settings.admin_subjects or "").split(",") if item.strip()}
    if identity.subject in owners or (identity.email and identity.email in owners):
        return ROLE_OWNER
    return role_from_claims(identity.raw) or ROLE_MEMBER


@router.get("/login")
async def login(request: Request) -> Response:
    """Send the browser to the identity provider."""
    provider = build_provider()
    if provider.name == "dev":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="the development provider has no login flow",
        )

    state, signed, nonce, verifier = issue_state()
    url = await provider.authorize_url(
        state=state,
        redirect_uri=_redirect_uri(),
        nonce=nonce,
        code_challenge=pkce_challenge(verifier),
    )
    response = RedirectResponse(url, status_code=status.HTTP_307_TEMPORARY_REDIRECT)
    response.set_cookie(
        STATE_COOKIE,
        signed,
        max_age=STATE_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=settings.session_cookie_secure,
        path="/platform/v1/auth",
    )
    return response


@router.get("/callback")
async def callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Finish the login and open a session."""
    payload = read_state(request.cookies.get(STATE_COOKIE), state)
    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="the login state does not match; please start again",
        )
    if not code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="the identity provider did not return a code",
        )

    provider = build_provider()
    try:
        identity = await provider.exchange(
            code=code,
            redirect_uri=_redirect_uri(),
            code_verifier=str(payload.get("verifier") or ""),
            nonce=str(payload.get("nonce") or ""),
        )
    except IdentityError as exc:
        # The reason lands in the log too: the browser only shows a short
        # message, and a failing login is otherwise hard to diagnose.
        logger.warning("the identity provider refused the login: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
        ) from exc

    tenant, user = await _resolve_identity(session, identity)
    token = await create_session(
        session,
        tenant_id=tenant.id,
        user_id=user.id,
        provider=identity.provider,
        external_subject=identity.subject,
        ttl_seconds=settings.session_ttl_seconds,
    )

    response = RedirectResponse(_console_url(), status_code=status.HTTP_307_TEMPORARY_REDIRECT)
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=settings.session_ttl_seconds,
        httponly=True,
        samesite="lax",
        secure=settings.session_cookie_secure,
        path="/",
    )
    response.delete_cookie(STATE_COOKIE, path="/platform/v1/auth")
    return response


@router.get("/me")
async def me(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Who the browser is, as far as the platform knows."""
    provider = build_provider()
    token = request.cookies.get(SESSION_COOKIE)
    row = await load_session(session, token)
    if row is None:
        return {"authenticated": False, "provider": provider.name}

    user = await session.get(User, row.user_id)
    tenant = await session.get(Tenant, row.tenant_id)
    if user is None or tenant is None:
        return {"authenticated": False, "provider": provider.name}
    return {
        "authenticated": True,
        "provider": provider.name,
        "tenant": tenant.slug,
        "user": user.external_subject,
        "display_name": user.display_name,
        "email": user.email,
        "role": user.role,
    }


@router.post("/logout")
async def logout(request: Request, session: AsyncSession = Depends(get_session)) -> Response:
    """Close the session."""
    token = request.cookies.get(SESSION_COOKIE)
    await delete_session(session, token)
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response
