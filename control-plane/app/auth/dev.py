"""The development provider.

Local development keeps the placeholder headers
(X-Platform-Tenant / X-Platform-User) as the identity. There is no
login round trip: the browser never leaves the console.
"""

from __future__ import annotations

from app.auth.base import ExternalIdentity, IdentityError


class DevProvider:
    """A provider that never authenticates anybody."""

    name = "dev"

    async def authorize_url(
        self,
        *,
        state: str,
        redirect_uri: str,
        nonce: str = "",
        code_challenge: str = "",
    ) -> str:
        """There is nothing to log into; send the browser back to the console."""
        return redirect_uri

    async def exchange(
        self,
        *,
        code: str,
        redirect_uri: str,
        code_verifier: str = "",
        nonce: str = "",
    ) -> ExternalIdentity:
        """The development provider has no code to exchange."""
        raise IdentityError("the development provider does not run a login flow")
