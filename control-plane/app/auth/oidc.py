"""The standard OpenID Connect identity provider.

This one speaks the real protocol: RFC 8414 discovery, an authorization
code flow with PKCE, and an id token whose signature is verified against
the provider JWKS. The issuer is pinned, so a tampered discovery document
cannot point the platform at another issuer.

Keycloak is the obvious deployment, but anything that serves a discovery
document works.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt

from app.auth.base import ExternalIdentity, IdentityError
from app.auth.session import pkce_challenge

DISCOVERY_PATH = "/.well-known/openid-configuration"


class OidcProvider:
    """Authenticate a user against a standard OpenID Connect provider."""

    name = "oidc"

    def __init__(
        self,
        *,
        issuer: str,
        client_id: str,
        client_secret: str = "",
        scope: str = "openid email profile",
        timeout: float = 10.0,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        if not issuer or not client_id:
            raise ValueError("the OIDC provider needs an issuer and a client id")
        self._issuer = issuer.rstrip("/")
        self._client_id = client_id
        self._client_secret = client_secret
        self._scope = scope.strip()
        self._timeout = timeout
        self._client_factory = client_factory or (lambda: httpx.AsyncClient(timeout=timeout))
        self._metadata: dict[str, Any] | None = None

    # --- the browser half -------------------------------------------------

    async def authorize_url(
        self,
        *,
        state: str,
        redirect_uri: str,
        nonce: str = "",
        code_challenge: str = "",
    ) -> str:
        """Return the URL the browser has to be sent to."""
        metadata = await self._discover()
        params = {
            "client_id": self._client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": self._scope,
            "state": state,
        }
        if nonce:
            params["nonce"] = nonce
        if code_challenge:
            params["code_challenge"] = code_challenge
            params["code_challenge_method"] = "S256"
        endpoint = metadata.get("authorization_endpoint")
        if not endpoint:
            raise IdentityError("the provider has no authorization endpoint")
        return endpoint + "?" + urlencode(params)

    # --- the server half --------------------------------------------------

    async def exchange(
        self,
        *,
        code: str,
        redirect_uri: str,
        code_verifier: str = "",
        nonce: str = "",
    ) -> ExternalIdentity:
        """Exchange the authorization code for the identity of the user."""
        metadata = await self._discover()
        token_endpoint = metadata.get("token_endpoint")
        if not token_endpoint:
            raise IdentityError("the provider has no token endpoint")

        payload = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": self._client_id,
        }
        if code_verifier:
            payload["code_verifier"] = code_verifier
        headers = {"Accept": "application/json"}
        if self._client_secret:
            payload["client_secret"] = self._client_secret

        async with self._client_factory() as client:
            response = await client.post(token_endpoint, data=payload, headers=headers)
            token = _json(response, "the authorization code could not be exchanged")
            id_token = token.get("id_token")
            claims: dict[str, Any] = {}
            if id_token:
                claims = await self._verify_id_token(id_token, nonce)
                access_token = token.get("access_token")
                subject = claims.get("sub")
                if access_token and subject:
                    info = await self._userinfo(client, access_token, subject)
                    claims = {**claims, **info}
            else:
                access_token = token.get("access_token")
                if not access_token:
                    raise IdentityError("the provider returned neither an id token nor an access token")
                claims = await self._userinfo(client, access_token, None)

        subject = claims.get("sub")
        if not subject:
            raise IdentityError("the provider did not return a user identifier")

        return ExternalIdentity(
            provider=self.name,
            subject=str(subject),
            external_tenant=self._tenant_of(claims),
            email=_optional(claims.get("email")),
            display_name=_optional(claims.get("name") or claims.get("preferred_username")),
            username=_optional(claims.get("preferred_username")),
            avatar_url=_optional(claims.get("picture")),
            raw=claims,
        )

    async def _discover(self) -> dict[str, Any]:
        """Read the provider metadata, once."""
        if self._metadata is not None:
            return self._metadata
        url = self._issuer + DISCOVERY_PATH
        async with self._client_factory() as client:
            response = await client.get(url, headers={"Accept": "application/json"})
        metadata = _json(response, "the provider metadata could not be read")
        issuer = metadata.get("issuer")
        if issuer and issuer.rstrip("/") != self._issuer:
            raise IdentityError("the provider metadata names a different issuer")
        self._metadata = metadata
        return metadata

    async def _verify_id_token(self, id_token: str, nonce: str) -> dict[str, Any]:
        """Verify the signature and the claims of the id token."""
        try:
            header = jwt.get_unverified_header(id_token)
        except jwt.PyJWTError as exc:
            raise IdentityError("the id token could not be read") from exc

        algorithm = header.get("alg") or ""
        if algorithm not in ("RS256", "RS384", "RS512", "ES256", "ES384", "PS256"):
            raise IdentityError("the id token uses an unsupported algorithm: " + algorithm)

        metadata = await self._discover()
        jwks_uri = metadata.get("jwks_uri")
        if not jwks_uri:
            raise IdentityError("the provider publishes no key set")
        async with self._client_factory() as client:
            response = await client.get(jwks_uri, headers={"Accept": "application/json"})
        keys = _json(response, "the provider key set could not be read").get("keys") or []

        key = None
        for candidate in keys:
            if candidate.get("kid") in (None, header.get("kid")):
                key = candidate
                break
        if key is None:
            raise IdentityError("the provider key set has no key for this token")

        try:
            public_key = jwt.PyJWK.from_dict(dict(key)).key
            claims = jwt.decode(
                id_token,
                key=public_key,
                algorithms=[algorithm],
                audience=self._client_id,
                issuer=self._issuer,
                options={"require": ["exp", "iat"]},
            )
        except jwt.PyJWTError as exc:
            raise IdentityError("the id token could not be verified") from exc

        if nonce and claims.get("nonce") != nonce:
            raise IdentityError("the id token nonce does not match")
        return claims

    async def _userinfo(
        self,
        client: httpx.AsyncClient,
        access_token: str,
        expected_subject: str | None,
    ) -> dict[str, Any]:
        """Read the profile of the user."""
        metadata = await self._discover()
        endpoint = metadata.get("userinfo_endpoint")
        if not endpoint:
            return {}
        response = await client.get(endpoint, headers={"Authorization": "Bearer " + access_token})
        info = _json(response, "the user information could not be read")
        if expected_subject and info.get("sub") and info["sub"] != expected_subject:
            raise IdentityError("the user information belongs to another user")
        return info

    def _tenant_of(self, claims: dict[str, Any]) -> str | None:
        """The external tenant of the user.

        A configured claim wins; otherwise the realm of the issuer is used,
        so one provider deployment maps onto one platform tenant.
        """
        for name in ("tenant", "tenant_id", "organization"):
            value = claims.get(name)
            if isinstance(value, str) and value.strip():
                return value.strip()
        realm = self._issuer.rstrip("/").rsplit("/", 1)[-1]
        return realm or None


def _optional(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _json(response: httpx.Response, message: str) -> dict[str, Any]:
    """Read a JSON response and turn a failure into an identity error."""
    try:
        body = response.json()
    except ValueError as exc:
        raise IdentityError(message) from exc
    if not isinstance(body, dict):
        raise IdentityError(message)
    return body