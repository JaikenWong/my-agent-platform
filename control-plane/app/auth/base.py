"""The identity provider interface."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


class IdentityError(RuntimeError):
    """The identity provider could not identify the caller.

    The message is safe to show to the user: it never carries a token.
    """


@dataclass(frozen=True)
class ExternalIdentity:
    """Who the provider says the user is.

    subject        the stable per-user identifier (Feishu: union_id)
    external_tenant the tenant the provider knows (Feishu: the enterprise)
    """

    provider: str
    subject: str
    external_tenant: str | None = None
    email: str | None = None
    display_name: str | None = None
    username: str | None = None
    avatar_url: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class IdentityProvider(Protocol):
    """What every identity provider has to be able to do."""

    name: str

    async def authorize_url(
        self,
        *,
        state: str,
        redirect_uri: str,
        nonce: str = "",
        code_challenge: str = "",
    ) -> str:
        """Return the URL the browser has to be sent to."""

    async def exchange(
        self,
        *,
        code: str,
        redirect_uri: str,
        code_verifier: str = "",
        nonce: str = "",
    ) -> ExternalIdentity:
        """Exchange the authorization code for an identity."""
