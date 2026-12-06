"""Browser sessions and the OAuth state cookie.

The session lives in the platform database rather than in a signed token:
a session can be revoked on logout, it is shared by every replica through
the database, and the platform keeps no signing key of its own.

The OAuth state is the double submit pattern: the platform puts a random
value in an HttpOnly cookie before it sends the browser to the provider and
compares it with the value that comes back. An attacker cannot read the
cookie, so a callback that does not match was not started by us.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AuthSession

SESSION_COOKIE = "platform_session"
STATE_COOKIE = "platform_oidc_state"
STATE_TTL_SECONDS = 300


def new_state() -> str:
    """Return a random OAuth state value."""
    return secrets.token_urlsafe(32)


def state_matches(expected: str | None, received: str | None) -> bool:
    """Compare the state in the cookie with the one in the callback."""
    if not expected or not received:
        return False
    return hmac.compare_digest(expected, received)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def create_session(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    provider: str,
    external_subject: str,
    ttl_seconds: int,
) -> str:
    """Create a browser session and return its token.

    Only the hash of the token is stored, so a database leak does not hand
    out live sessions.
    """
    token = secrets.token_urlsafe(32)
    row = AuthSession(
        token_hash=_hash(token),
        tenant_id=tenant_id,
        user_id=user_id,
        provider=provider,
        external_subject=external_subject,
        expires_at=datetime.now(UTC) + timedelta(seconds=ttl_seconds),
    )
    session.add(row)
    await session.commit()
    return token


async def load_session(session: AsyncSession, token: str | None) -> AuthSession | None:
    """Return the session behind a token, or None when it is missing or expired."""
    if not token:
        return None
    row = await session.scalar(
        select(AuthSession).where(AuthSession.token_hash == _hash(token))
    )
    if row is None:
        return None
    if row.expires_at is not None and row.expires_at <= datetime.now(UTC):
        await session.delete(row)
        await session.commit()
        return None
    return row


async def delete_session(session: AsyncSession, token: str | None) -> None:
    """Revoke a session."""
    if not token:
        return
    row = await session.scalar(
        select(AuthSession).where(AuthSession.token_hash == _hash(token))
    )
    if row is None:
        return
    await session.delete(row)
    await session.commit()
