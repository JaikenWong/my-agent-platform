"""The Feishu (Lark) identity provider.

Feishu is not a standard OpenID Connect provider: there is no discovery
document, no JWKS signed id_token and no id_token at all. The flow is:

    1. the browser goes to the authorize endpoint with the app id, the
       redirect uri and a state value
    2. Feishu shows the login page and redirects back with a code
    3. the platform exchanges the code for a user access token, using the
       app's tenant access token
    4. the platform reads the user information with that token

The email address Feishu returns was imported by the administrator and is
not verified by the user, so it is never used as the login credential: the
stable union id is the subject of the session.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

import httpx

from app.auth.base import ExternalIdentity, IdentityError

DEFAULT_AUTHORIZE_ENDPOINT = "https://open.feishu.cn/open-apis/authen/v1/authorize"
DEFAULT_API_BASE = "https://open.feishu.cn"
APP_TOKEN_PATH = "/open-apis/auth/v3/tenant_access_token/internal"
ACCESS_TOKEN_PATH = "/open-apis/authen/v1/access_token"
USER_INFO_PATH = "/open-apis/authen/v1/user_info"

# The tenant access token lives for two hours. Refresh it well before that.
APP_TOKEN_TTL_SECONDS = 90 * 60


class FeishuProvider:
    """Authenticate a user against a Feishu enterprise application."""

    name = "feishu"

    def __init__(
        self,
        *,
        app_id: str,
        app_secret: str,
        authorize_endpoint: str = DEFAULT_AUTHORIZE_ENDPOINT,
        api_base: str = DEFAULT_API_BASE,
        scope: str = "",
        timeout: float = 10.0,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        if not app_id or not app_secret:
            raise ValueError("the Feishu provider needs an app id and an app secret")
        self._app_id = app_id
        self._app_secret = app_secret
        self._authorize_endpoint = authorize_endpoint
        self._api_base = api_base.rstrip("/")
        self._scope = scope.strip()
        self._timeout = timeout
        self._client_factory = client_factory or (lambda: httpx.AsyncClient(timeout=timeout))
        self._app_token: str | None = None
        self._app_token_expires_at: float = 0.0

    async def authorize_url(
        self,
        *,
        state: str,
        redirect_uri: str,
        nonce: str = "",
        code_challenge: str = "",
    ) -> str:
        """Return the URL the browser has to be sent to.

        Feishu's flow does not use a nonce or PKCE.
        """
        params = {
            "client_id": self._app_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "state": state,
        }
        if self._scope:
            params["scope"] = self._scope
        return self._authorize_endpoint + "?" + urlencode(params)

    async def exchange(
        self,
        *,
        code: str,
        redirect_uri: str,
        code_verifier: str = "",
        nonce: str = "",
    ) -> ExternalIdentity:
        """Exchange the authorization code for the identity of the user."""
        app_token = await self._app_access_token()
        async with self._client_factory() as client:
            response = await client.post(
                self._api_base + ACCESS_TOKEN_PATH,
                headers={"Authorization": "Bearer " + app_token},
                json={"grant_type": "authorization_code", "code": code},
            )
            payload = _payload(response, "the authorization code could not be exchanged")
            user_access_token = payload.get("access_token")
            if not user_access_token:
                raise IdentityError("Feishu did not return a user access token")

            info_response = await client.get(
                self._api_base + USER_INFO_PATH,
                headers={"Authorization": "Bearer " + str(user_access_token)},
            )
            info = _payload(info_response, "the user information could not be read")

        subject = info.get("union_id") or info.get("open_id") or info.get("user_id")
        if not subject:
            raise IdentityError("Feishu did not return a user identifier")

        return ExternalIdentity(
            provider=self.name,
            subject=str(subject),
            external_tenant=_optional(info.get("tenant_key")),
            email=_optional(info.get("email") or info.get("enterprise_email")),
            display_name=_optional(info.get("name")),
            username=_optional(info.get("en_name")),
            avatar_url=_optional(info.get("avatar_url")),
            raw=info,
        )

    async def _app_access_token(self) -> str:
        """Return the app's access token, refreshing it when it is stale.

        For a custom application Feishu issues a tenant access token and
        accepts it where the documentation says app access token.
        """
        now = time.monotonic()
        if self._app_token and now < self._app_token_expires_at:
            return self._app_token

        async with self._client_factory() as client:
            response = await client.post(
                self._api_base + APP_TOKEN_PATH,
                json={"app_id": self._app_id, "app_secret": self._app_secret},
            )
        # The application token endpoint answers at the top level
        # ({"code":0,"tenant_access_token":"t-..."}), not inside "data" like
        # the authen endpoints do.
        body = _body(response, "the Feishu application credentials were rejected")
        payload = body.get("data") if isinstance(body.get("data"), dict) else body
        token = payload.get("tenant_access_token") or payload.get("app_access_token")
        if not token:
            raise IdentityError("Feishu did not return an application access token")

        self._app_token = str(token)
        self._app_token_expires_at = now + APP_TOKEN_TTL_SECONDS
        return self._app_token


def _optional(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _body(response: httpx.Response, message: str) -> dict[str, Any]:
    """Read a Feishu response and turn its error code into an exception."""
    try:
        body = response.json()
    except ValueError as exc:
        raise IdentityError(message) from exc

    if not isinstance(body, dict):
        raise IdentityError(message)

    code = body.get("code")
    if code not in (0, None):
        detail = str(body.get("msg") or "unknown error")
        raise IdentityError(message + ": " + detail)

    return body


def _payload(response: httpx.Response, message: str) -> dict[str, Any]:
    """Read the "data" object of a Feishu response.

    The authen endpoints answer with {"code":0,"data":{...}}, while the
    application token endpoint answers at the top level.
    """
    body = _body(response, message)
    data = body.get("data")
    return data if isinstance(data, dict) else {}
