"""HTTP client for the DeerFlow Gateway.

The control plane authenticates as a trusted internal caller
(X-DeerFlow-Internal-Token) and states which owner the call acts for
(X-DeerFlow-Owner-User-Id). DeerFlow normalises that owner id itself, which
is what scopes the call to the right user bucket.

Only the endpoints the platform actually uses are wrapped, so upstream API
changes stay contained in this module.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx

INTERNAL_AUTH_HEADER = "X-DeerFlow-Internal-Token"
OWNER_USER_ID_HEADER = "X-DeerFlow-Owner-User-Id"


class DeerFlowError(RuntimeError):
    """A DeerFlow Gateway call failed."""

    def __init__(self, message: str, *, status_code: int | None = None, payload: Any = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload


class DeerFlowClient:
    def __init__(
        self,
        base_url: str,
        *,
        internal_token: str,
        owner_user_id: str,
        timeout: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._internal_token = internal_token
        self._owner_user_id = owner_user_id
        self._timeout = timeout
        self._client = client

    @classmethod
    def for_owner(
        cls,
        base_url: str,
        *,
        internal_token: str,
        owner_user_id: str,
        timeout: float = 30.0,
    ) -> DeerFlowClient:
        return cls(base_url, internal_token=internal_token, owner_user_id=owner_user_id, timeout=timeout)

    def _headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            INTERNAL_AUTH_HEADER: self._internal_token,
            OWNER_USER_ID_HEADER: self._owner_user_id,
        }

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        if self._client is None:
            self._client = httpx.AsyncClient(base_url=self.base_url, timeout=self._timeout)
        url = path if path.startswith("/") else f"/{path}"
        try:
            response = await self._client.request(method, url, headers=self._headers(), **kwargs)
        except httpx.HTTPError as exc:
            raise DeerFlowError(f"DeerFlow request failed: {method} {url}: {exc}") from exc

        if response.status_code >= 400:
            try:
                payload = response.json()
            except ValueError:
                payload = response.text
            detail = payload.get("detail") if isinstance(payload, dict) else payload
            raise DeerFlowError(
                f"DeerFlow returned {response.status_code} for {method} {url}: {detail}",
                status_code=response.status_code,
                payload=payload,
            )

        if response.status_code == 204 or not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            return response.text

    # --- Agent CRUD ---------------------------------------------------------

    async def list_agents(self) -> list[dict[str, Any]]:
        result = await self._request("GET", "/api/agents")
        if isinstance(result, dict):
            return list(result.get("agents", []))
        return list(result or [])

    async def get_agent(self, name: str) -> dict[str, Any]:
        return await self._request("GET", f"/api/agents/{name}")

    async def create_agent(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._request("POST", "/api/agents", json=payload)

    async def update_agent(self, name: str, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._request("PUT", f"/api/agents/{name}", json=payload)

    async def delete_agent(self, name: str) -> None:
        await self._request("DELETE", f"/api/agents/{name}")

    async def check_agent_name(self, name: str) -> dict[str, Any]:
        return await self._request("GET", "/api/agents/check", params={"name": name})

    async def list_tool_groups(self) -> list[str]:
        result = await self._request("GET", "/api/agent-tool-groups")
        if isinstance(result, dict):
            return list(result.get("tool_groups", []))
        return list(result or [])

    # --- Models -------------------------------------------------------------

    async def list_models(self) -> list[dict[str, Any]]:
        result = await self._request("GET", "/api/models")
        if isinstance(result, dict):
            return list(result.get("models", []))
        return list(result or [])
