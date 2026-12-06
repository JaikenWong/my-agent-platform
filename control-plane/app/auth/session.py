"""Browser sessions and the OAuth state cookie.

The session lives in the platform database rather than in a signed token:
a session can be revoked on logout, it is shared by every replica through
the database, and the platform keeps no signing key of its own.

The OAuth state is a signed payload in an HttpOnly cookie: the state value,
the nonce for the id token and the PKCE verifier. The signature stops
tampering, the state comparison stops a callback that was never started by
us, and both providers get what they need out of one cookie.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import AuthSession

SESSION_COOKIE = "platform_session"
STATE_COOKIE = "platform_oidc_state"
STATE_TTL_SECONDS = 300
_STATE_PURPOSE = b"platform-oidc-state-v1"


def _key() -> bytes:
    """Derive the state signing key from the shared secret.

    The purpose prefix keeps this key separate from any other use of the
    shared secret.
    """
    secret = settings.jwt_secret or "platform-development-state-key"
    return hashlib.sha256(_STATE_PURPOSE + secret.encode("utf-8")).digest()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _sign(payload: dict) -> str:
    body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signature = hmac.new(_key(), body.encode("ascii"), hashlib.sha256).digest()
    return body + "." + _b64(signature)


def _verify(signed: str) -> dict | None:
    """Return the payload of a signed state, or None when it does not check out."""
    try:
        body, signature = signed.split(".", 1)
    except ValueError:
        return None
    expected = hmac.new(_key(), body.encode("ascii"), hashlib.sha256).digest()
    try:
        given = _unb64(signature)
    except ValueError:
        return None
    if not hmac.compare_digest(expected, given):
        return None
    try:
        payload = json.loads(_unb64(body))
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def issue_state() -> tuple[str, str, str, str]:
    """Return the state, the signed cookie value, the nonce and the verifier.

    The nonce and the verifier travel inside the signed payload, but the
    provider needs the plain values: the nonce goes into the id token
    request, the verifier into the token exchange.
    """
    payload = {
        "state": secrets.token_urlsafe(32),
        "nonce": secrets.token_urlsafe(16),
        "verifier": secrets.token_urlsafe(48),
        "issued_at": datetime.now(UTC).isoformat(),
    }
    return payload["state"], _sign(payload), payload["nonce"], payload["verifier"]


def read_state(signed: str | None, received: str | None) -> dict | None:
    """Verify the state cookie and return its payload.

    Returns None when the cookie is missing, its signature does not match,
    the state does not match the one that came back, or it is too old.
    """
    if not signed or not received:
        return None
    payload = _verify(signed)
    if payload is None:
        return None
    if not hmac.compare_digest(str(payload.get("state") or ""), received):
        return None
    issued = payload.get("issued_at")
    if isinstance(issued, str):
        try:
            moment = datetime.fromisoformat(issued)
        except ValueError:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        if datetime.now(UTC) - moment > timedelta(seconds=STATE_TTL_SECONDS):
            return None
    return payload


def pkce_challenge(verifier: str) -> str:
    """The S256 PKCE challenge for a verifier."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return _b64(digest)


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
        return None
    row = await session.scalar(
        select(AuthSession).where(AuthSession.token_hash == _hash(token))
    )
    if row is None:
        return None
    await session.delete(row)
    await session.commit()