"""Client for DeerFlow's admin-only catalog APIs.

The model, MCP and skill catalogs are administered through DeerFlow's own
runtime APIs rather than by editing its config files, so a change takes
effect on the next run without restarting the gateway.

Those routes require an administrator. The internal auth token used for
tenant-scoped calls is not an administrator: DeerFlow resolves the internal
caller first and it carries the role "internal", so the session cookie
would never be consulted. This client therefore logs in as a real admin
account and sends only the session cookie.
"""

from __future__ import annotations

from typing import Any

import httpx

CSRF_COOKIE_NAME = "csrf_token"
CSRF_HEADER_NAME = "X-CSRF-Token"

_STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "DELETE", "PATCH"})


class DeerFlowAdminError(RuntimeError):
    """An admin API call failed."""

    def __init__(self, message: str, *, status_code: int | None = None, payload: Any = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload


class DeerFlowAdminClient:
    """Session-authenticated access to the catalog APIs."""

    def __init__(
        self,
        base_url: str,
        *,
        email: str,
        password: str,
        timeout: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._email = email
        self._password = password
        self._timeout = timeout
        self._client = client
        self._logged_in = False

    async def __aenter__(self) -> DeerFlowAdminClient:
        await self.ensure_admin_account()
        await self.login()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(base_url=self.base_url, timeout=self._timeout)
        return self._client

    async def ensure_admin_account(self) -> None:
        """Create the admin account on a fresh deployment.

        DeerFlow only allows the first administrator to be created through
        the initialize route, which fails with 409 once one exists. That is
        the normal case on an already initialised deployment, so that error
        is not fatal here.
        """
        client = self._ensure_client()
        try:
            status = await client.get("/api/v1/auth/setup-status")
            needs_setup = bool(status.json().get("needs_setup"))
        except httpx.HTTPError:
            return
        if not needs_setup:
            return

        try:
            response = await client.post(
                "/api/v1/auth/initialize",
                json={"email": self._email, "password": self._password},
            )
        except httpx.HTTPError:
            return
        if response.status_code >= 400 and response.status_code != 409:
            raise DeerFlowAdminError(
                f"could not create the DeerFlow admin account: {response.status_code} {response.text[:200]}",
                status_code=response.status_code,
            )

    async def login(self) -> None:
        """Authenticate and keep the session and CSRF cookies.

        The admin account is created first when the deployment has none, so a
        fresh gateway does not need manual initialisation.
        """
        await self.ensure_admin_account()
        client = self._ensure_client()
        try:
            response = await client.post(
                "/api/v1/auth/login/local",
                data={"username": self._email, "password": self._password},
            )
        except httpx.HTTPError as exc:
            raise DeerFlowAdminError(f"DeerFlow admin login failed: {exc}") from exc

        if response.status_code >= 400:
            raise DeerFlowAdminError(
                f"DeerFlow admin login failed with {response.status_code}: {response.text[:200]}",
                status_code=response.status_code,
            )
        self._logged_in = True

    async def _request(self, method: str, path: str, json_body: Any = None, params: Any = None) -> Any:
        if not self._logged_in:
            await self.login()
        client = self._ensure_client()

        headers: dict[str, str] = {"Accept": "application/json"}
        if method.upper() in _STATE_CHANGING_METHODS:
            token = client.cookies.get(CSRF_COOKIE_NAME)
            if token:
                headers[CSRF_HEADER_NAME] = token

        try:
            response = await client.request(
                method, path, headers=headers, json=json_body, params=params
            )
        except httpx.HTTPError as exc:
            raise DeerFlowAdminError(f"DeerFlow admin request failed: {method} {path}: {exc}") from exc

        if response.status_code >= 400:
            try:
                payload = response.json()
            except ValueError:
                payload = response.text
            detail = payload.get("detail") if isinstance(payload, dict) else payload
            raise DeerFlowAdminError(
                f"DeerFlow admin API returned {response.status_code} for {method} {path}: {detail}",
                status_code=response.status_code,
                payload=payload,
            )

        if response.status_code == 204 or not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            return response.text

    # --- models -------------------------------------------------------------

    async def list_model_providers(self) -> list[dict[str, Any]]:
        result = await self._request("GET", "/api/managed-models/providers")
        return list(result or [])

    async def list_managed_models(self) -> list[dict[str, Any]]:
        result = await self._request("GET", "/api/managed-models")
        if isinstance(result, dict):
            return list(result.get("models", []))
        return list(result or [])

    async def save_managed_model(
        self,
        profile: dict[str, Any],
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        """Create or update a managed model.

        DeerFlow refuses to overwrite an existing model without the revision it
        currently carries, so an update has to be a read-modify-write.
        """
        body: dict[str, Any] = {"config": profile}
        if expected_revision is not None:
            body["expected_revision"] = expected_revision
        result = await self._request("PUT", "/api/managed-models", json_body=body)
        return result if isinstance(result, dict) else {}

    async def delete_managed_model(self, name: str) -> None:
        await self._request("DELETE", f"/api/managed-models/{name}")

    # --- MCP ----------------------------------------------------------------

    async def get_mcp_config(self) -> dict[str, Any]:
        result = await self._request("GET", "/api/mcp/config")
        return result if isinstance(result, dict) else {}

    async def put_mcp_config(self, servers: dict[str, Any]) -> dict[str, Any]:
        result = await self._request("PUT", "/api/mcp/config", json_body={"mcp_servers": servers})
        return result if isinstance(result, dict) else {}

    # --- skills -------------------------------------------------------------

    async def list_skills(self) -> dict[str, Any]:
        result = await self._request("GET", "/api/skills")
        return result if isinstance(result, dict) else {}

    async def set_skill_enabled(self, name: str, enabled: bool) -> dict[str, Any]:
        result = await self._request("PUT", f"/api/skills/{name}", json_body={"enabled": enabled})
        return result if isinstance(result, dict) else {}
