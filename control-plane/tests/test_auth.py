"""The identity providers, the signed state and the roles."""

from __future__ import annotations

import json
import time

import httpx
import jwt
import pytest

from app.auth.base import IdentityError
from app.auth.feishu import FeishuProvider
from app.auth.oidc import OidcProvider
from app.auth.roles import ROLE_ADMIN, ROLE_MEMBER, ROLE_OWNER, can, normalise, role_from_claims
from app.auth.session import issue_state, pkce_challenge, read_state


# --- the Feishu provider -------------------------------------------------


def _feishu_handler(request: httpx.Request) -> httpx.Response:
    """Answer the three calls the login makes."""
    path = request.url.path
    if path.endswith("/tenant_access_token/internal"):
        # The real endpoint answers at the top level, not inside "data".
        return httpx.Response(
            200,
            json={"code": 0, "msg": "ok", "tenant_access_token": "t-app", "expire": 7200},
        )
    if path.endswith("/authen/v1/access_token"):
        return httpx.Response(
            200,
            json={"code": 0, "msg": "ok", "data": {"access_token": "u-user", "refresh_token": "r-user"}},
        )
    if path.endswith("/authen/v1/user_info"):
        return httpx.Response(
            200,
            json={
                "code": 0,
                "msg": "ok",
                "data": {
                    "name": "张三",
                    "en_name": "Zhang San",
                    "open_id": "ou_1",
                    "union_id": "on_1",
                    "email": "zhangsan@example.com",
                    "tenant_key": "tk_1",
                },
            },
        )
    raise AssertionError("unexpected request: " + path)


def _feishu(handler=_feishu_handler) -> FeishuProvider:
    return FeishuProvider(
        app_id="cli_test",
        app_secret="secret",
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


@pytest.mark.asyncio
async def test_the_feishu_authorize_url_carries_the_app_and_the_state() -> None:
    provider = _feishu()
    url = await provider.authorize_url(state="st-1", redirect_uri="https://x.test/cb")
    assert url.startswith("https://open.feishu.cn/open-apis/authen/v1/authorize?")
    assert "client_id=cli_test" in url
    assert "redirect_uri=https%3A%2F%2Fx.test%2Fcb" in url
    assert "response_type=code" in url
    assert "state=st-1" in url


@pytest.mark.asyncio
async def test_the_feishu_code_is_exchanged_for_the_user_identity() -> None:
    provider = _feishu()
    identity = await provider.exchange(code="code-1", redirect_uri="https://x.test/cb")
    assert identity.provider == "feishu"
    # The union id is the stable subject; the open id would do too.
    assert identity.subject == "on_1"
    assert identity.external_tenant == "tk_1"
    assert identity.email == "zhangsan@example.com"
    assert identity.display_name == "张三"


@pytest.mark.asyncio
async def test_the_feishu_app_token_is_reused_between_calls() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tenant_access_token/internal"):
            calls["count"] += 1
        return _feishu_handler(request)

    provider = _feishu(handler)
    await provider.exchange(code="c1", redirect_uri="https://x.test/cb")
    await provider.exchange(code="c2", redirect_uri="https://x.test/cb")
    assert calls["count"] == 1


@pytest.mark.asyncio
async def test_a_feishu_error_becomes_an_identity_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"tenant_access_token": "t"}})
        return httpx.Response(200, json={"code": 20013, "msg": "invalid code"})

    provider = _feishu(handler)
    with pytest.raises(IdentityError) as error:
        await provider.exchange(code="bad", redirect_uri="https://x.test/cb")
    assert "invalid code" in str(error.value)


# --- the standard OpenID Connect provider ---------------------------------

ISSUER = "https://kc.test/realms/acme"
CLIENT_ID = "platform"


def _rsa_key():
    """A throwaway RSA key pair for the id token tests."""
    from cryptography.hazmat.primitives.asymmetric import rsa

    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _oidc_handler(key, *, sign_with=None, issuer=ISSUER) -> callable:
    """Serve the discovery document, the token endpoint and the key set."""
    public_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    public_jwk["kid"] = "k1"
    public_jwk["use"] = "sig"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(
                200,
                json={
                    "issuer": issuer,
                    "authorization_endpoint": ISSUER + "/protocol/openid-connect/auth",
                    "token_endpoint": ISSUER + "/protocol/openid-connect/token",
                    "userinfo_endpoint": ISSUER + "/protocol/openid-connect/userinfo",
                    "jwks_uri": ISSUER + "/protocol/openid-connect/certs",
                },
            )
        if path.endswith("/protocol/openid-connect/certs"):
            return httpx.Response(200, json={"keys": [public_jwk]})
        if path.endswith("/protocol/openid-connect/token"):
            now = int(time.time())
            claims = {
                "iss": issuer,
                "aud": CLIENT_ID,
                "sub": "u-1",
                "iat": now,
                "exp": now + 300,
                "email": "u@acme.test",
                "name": "Alice",
                "realm_access": {"roles": ["member"]},
            }
            id_token = jwt.encode(
                claims,
                sign_with or key,
                algorithm="RS256",
                headers={"kid": "k1"},
            )
            return httpx.Response(
                200,
                json={"access_token": "at-1", "id_token": id_token, "token_type": "Bearer", "expires_in": 300},
            )
        if path.endswith("/protocol/openid-connect/userinfo"):
            return httpx.Response(
                200,
                json={"sub": "u-1", "email": "u@acme.test", "name": "Alice", "preferred_username": "alice"},
            )
        raise AssertionError("unexpected request: " + path)

    return handler


def _oidc(key, **kwargs) -> OidcProvider:
    handler = _oidc_handler(key, **kwargs)
    return OidcProvider(
        issuer=ISSUER,
        client_id=CLIENT_ID,
        client_secret="secret",
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


@pytest.mark.asyncio
async def test_the_oidc_authorize_url_carries_pkce_and_nonce() -> None:
    provider = _oidc(_rsa_key())
    url = await provider.authorize_url(
        state="st-1",
        redirect_uri="https://x.test/cb",
        nonce="no-1",
        code_challenge="ch-1",
    )
    assert url.startswith(ISSUER + "/protocol/openid-connect/auth?")
    assert "client_id=platform" in url
    assert "response_type=code" in url
    assert "state=st-1" in url
    assert "nonce=no-1" in url
    assert "code_challenge=ch-1" in url
    assert "code_challenge_method=S256" in url


@pytest.mark.asyncio
async def test_the_oidc_code_is_exchanged_for_a_verified_identity() -> None:
    provider = _oidc(_rsa_key())
    identity = await provider.exchange(
        code="code-1",
        redirect_uri="https://x.test/cb",
        code_verifier="verifier",
    )
    assert identity.provider == "oidc"
    assert identity.subject == "u-1"
    assert identity.email == "u@acme.test"
    assert identity.display_name == "Alice"
    # Without a tenant claim the realm of the issuer is the tenant.
    assert identity.external_tenant == "acme"
    assert identity.raw.get("realm_access") == {"roles": ["member"]}


@pytest.mark.asyncio
async def test_an_oidc_id_token_signed_by_somebody_else_is_refused() -> None:
    provider = _oidc(_rsa_key(), sign_with=_rsa_key())
    with pytest.raises(IdentityError):
        await provider.exchange(code="code-1", redirect_uri="https://x.test/cb")


@pytest.mark.asyncio
async def test_an_oidc_provider_naming_another_issuer_is_refused() -> None:
    provider = _oidc(_rsa_key(), issuer="https://evil.test/realms/acme")
    with pytest.raises(IdentityError):
        await provider.exchange(code="code-1", redirect_uri="https://x.test/cb")


@pytest.mark.asyncio
async def test_an_oidc_nonce_mismatch_is_refused() -> None:
    provider = _oidc(_rsa_key())
    with pytest.raises(IdentityError):
        await provider.exchange(
            code="code-1",
            redirect_uri="https://x.test/cb",
            nonce="not-the-nonce",
        )


# --- the signed state -----------------------------------------------------


def test_the_state_round_trips() -> None:
    state, signed, nonce, verifier = issue_state()
    payload = read_state(signed, state)
    assert payload is not None
    assert payload["nonce"] == nonce
    assert payload["verifier"] == verifier


def test_a_tampered_state_cookie_is_refused() -> None:
    state, signed, _, _ = issue_state()
    body, signature = signed.split(".", 1)
    tampered = body[:-1] + ("A" if body[-1] != "A" else "B") + "." + signature
    assert read_state(tampered, state) is None


def test_a_state_that_does_not_match_is_refused() -> None:
    _, signed, _, _ = issue_state()
    assert read_state(signed, "another-state") is None


def test_a_missing_state_cookie_is_refused() -> None:
    assert read_state(None, "st") is None
    assert read_state("whatever", None) is None


def test_the_pkce_challenge_is_the_sha256_of_the_verifier() -> None:
    import base64
    import hashlib

    verifier = "a" * 48
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
    expected = expected.decode("ascii").rstrip("=")
    assert pkce_challenge(verifier) == expected


# --- roles ----------------------------------------------------------------


def test_a_keycloak_realm_role_is_found() -> None:
    assert role_from_claims({"realm_access": {"roles": ["member", "admin"]}}) == "admin"


def test_a_plain_roles_claim_is_found() -> None:
    assert role_from_claims({"roles": ["owner"]}) == "owner"


def test_no_role_in_the_claims_means_no_role() -> None:
    assert role_from_claims({"email": "a@b.c"}) is None
    assert role_from_claims(None) is None


def test_roles_are_normalised() -> None:
    assert normalise("ADMIN") == ROLE_ADMIN
    assert normalise("administrator") == ROLE_ADMIN
    assert normalise("platform-owner") == ROLE_OWNER
    assert normalise("something") == ROLE_MEMBER
    assert normalise(None) == ROLE_MEMBER


def test_the_permission_matrix() -> None:
    assert can(ROLE_OWNER, "catalog:write")
    assert can(ROLE_ADMIN, "catalog:write")
    assert not can(ROLE_MEMBER, "catalog:write")
    assert can(ROLE_MEMBER, "agents:write")
    assert not can(ROLE_MEMBER, "audit:read")
