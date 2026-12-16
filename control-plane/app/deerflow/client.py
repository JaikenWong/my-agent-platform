"""HTTP client for the DeerFlow Gateway.

The control plane authenticates as a trusted internal caller
(X-DeerFlow-Internal-Token) and states which owner the call acts for
(X-DeerFlow-Owner-User-Id). DeerFlow normalises that owner id itself, which
is what scopes the call to the right user bucket.

DeerFlow protects every state-changing route with a double-submit CSRF
cookie, including internal calls. The client therefore keeps a service
account session whose only purpose is to hold the csrf_token cookie, and
echoes that token in the X-CSRF-Token header. The internal token still takes
precedence over the session cookie when the gateway resolves the caller, so
the owner header keeps working.

Only the endpoints the platform actually uses are wrapped, so upstream API
changes stay contained in this module.
"""

from __future__ import annotations

from typing import Any

import httpx

INTERNAL_AUTH_HEADER = "X-DeerFlow-Internal-Token"
OWNER_USER_ID_HEADER = "X-DeerFlow-Owner-User-Id"
TRACE_ID_HEADER = "X-Trace-Id"
CSRF_COOKIE_NAME = "csrf_token"
CSRF_HEADER_NAME = "X-CSRF-Token"

_STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "DELETE", "PATCH"})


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
        run_timeout: float | None = None,
        service_email: str | None = None,
        service_password: str | None = None,
        trace_id: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._internal_token = internal_token
        self._owner_user_id = owner_user_id
        self._timeout = timeout
        # A run waits for the agent to finish, which is minutes for a real
        # task (tools plus a sandbox). It gets its own budget: the CRUD
        # timeout would otherwise expire while the gateway is still working,
        # and the platform would lose the answer, the usage and the trace.
        self._run_timeout = run_timeout if run_timeout is not None else timeout
        self._service_email = service_email
        self._service_password = service_password
        # The gateway binds the inbound X-Trace-Id for the whole request, so
        # sending ours makes the run, its runtime events and the audit spans
        # land on one chain with the control plane's own span.
        self.trace_id = trace_id
        self._client = client
        self._csrf_token: str | None = None

    @classmethod
    def for_owner(
        cls,
        base_url: str,
        *,
        internal_token: str,
        owner_user_id: str,
        timeout: float = 30.0,
        run_timeout: float | None = None,
        service_email: str | None = None,
        service_password: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> DeerFlowClient:
        return cls(
            base_url,
            internal_token=internal_token,
            owner_user_id=owner_user_id,
            timeout=timeout,
            run_timeout=run_timeout,
            service_email=service_email,
            service_password=service_password,
            client=client,
        )

    @property
    def owner_user_id(self) -> str:
        """The DeerFlow identity every call of this client acts for."""
        return self._owner_user_id

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            INTERNAL_AUTH_HEADER: self._internal_token,
            OWNER_USER_ID_HEADER: self._owner_user_id,
        }
        if self.trace_id:
            headers[TRACE_ID_HEADER] = self.trace_id
        return headers

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(base_url=self.base_url, timeout=self._timeout)
        return self._client

    async def _ensure_csrf(self) -> str | None:
        """Hold a csrf_token cookie so state-changing calls can be made.

        The token is issued by the auth routes on a successful login. The
        service account is created on first use; an existing account is fine.
        """
        if self._csrf_token:
            return self._csrf_token
        if not self._service_email or not self._service_password:
            return None

        client = self._ensure_client()

        try:
            await client.post(
                "/api/v1/auth/register",
                json={"email": self._service_email, "password": self._service_password},
                headers={INTERNAL_AUTH_HEADER: self._internal_token},
            )
        except httpx.HTTPError:
            pass

        try:
            response = await client.post(
                "/api/v1/auth/login/local",
                data={"username": self._service_email, "password": self._service_password},
                headers={INTERNAL_AUTH_HEADER: self._internal_token},
            )
        except httpx.HTTPError as exc:
            raise DeerFlowError(f"could not obtain a CSRF token: {exc}") from exc

        if response.status_code >= 400:
            raise DeerFlowError(
                f"DeerFlow service login failed with {response.status_code}: {response.text[:200]}",
                status_code=response.status_code,
            )

        token = client.cookies.get(CSRF_COOKIE_NAME)
        self._csrf_token = token
        return token

    async def _request(self, method: str, path: str, *, timeout: float | None = None, **kwargs: Any) -> Any:
        client = self._ensure_client()
        url = path if path.startswith("/") else f"/{path}"
        headers = self._headers()

        if method.upper() in _STATE_CHANGING_METHODS:
            token = await self._ensure_csrf()
            if token:
                headers[CSRF_HEADER_NAME] = token

        if timeout is not None:
            kwargs["timeout"] = timeout

        try:
            response = await client.request(method, url, headers=headers, **kwargs)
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
        """List the configured tool groups.

        The endpoint is newer than some DeerFlow releases; a 404 means the
        deployment predates it, which is not an error for the platform.
        """
        try:
            result = await self._request("GET", "/api/agent-tool-groups")
        except DeerFlowError as exc:
            if exc.status_code == 404:
                return []
            raise
        if isinstance(result, dict):
            return list(result.get("tool_groups", []))
        return list(result or [])

    # --- Models -------------------------------------------------------------

    async def list_models(self) -> list[dict[str, Any]]:
        result = await self._request("GET", "/api/models")
        if isinstance(result, dict):
            return list(result.get("models", []))
        return list(result or [])

    # --- Threads and runs ---------------------------------------------------

    async def create_thread(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._request("POST", "/api/threads", json=payload)

    async def get_thread(self, thread_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/api/threads/{thread_id}")

    async def get_thread_token_usage(self, thread_id: str) -> dict[str, Any]:
        # Cumulative token usage of one thread.
        result = await self._request("GET", f"/api/threads/{thread_id}/token-usage")
        return result if isinstance(result, dict) else {}

    async def run_wait(self, thread_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Start a run on a thread and block until it completes.

        Returns the serialized channel values of the final checkpoint. The
        wait gets its own timeout: a real agent task runs for minutes.
        """
        result = await self._request(
            "POST",
            f"/api/threads/{thread_id}/runs/wait",
            timeout=self._run_timeout,
            json=payload,
        )
        return result if isinstance(result, dict) else {}

    async def create_run(self, thread_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Start a run on a thread **without** waiting for it.

        ``POST /runs`` answers as soon as the run is registered; the caller
        follows it with ``get_run``. Unlike ``run_wait`` this is the only way
        to see a run that stopped to ask a person: ``/runs/wait`` returns the
        checkpoint values for a paused run and says nothing about the pause.
        """
        result = await self._request("POST", f"/api/threads/{thread_id}/runs", json=payload)
        return result if isinstance(result, dict) else {}

    async def get_run(self, thread_id: str, run_id: str) -> dict[str, Any]:
        """One run of a thread: ``status`` is pending / running / success /
        waiting_for_input / error / timeout / interrupted."""
        result = await self._request("GET", f"/api/threads/{thread_id}/runs/{run_id}")
        return result if isinstance(result, dict) else {}

    async def resume_run(
        self,
        thread_id: str,
        *,
        assistant_id: str,
        resume: Any,
    ) -> dict[str, Any]:
        """Continue a thread that is waiting at an interrupt.

        The gateway answers with a **new** run id on the same thread and
        checkpoint; the run that paused is marked done on its side. ``resume``
        is the value handed back to ``interrupt()`` -- a mapping keyed by the
        interrupt id when more than one interrupt is open.
        """
        payload = {
            "assistant_id": assistant_id,
            "config": {"configurable": {"thread_id": thread_id}},
            "command": {"resume": resume},
        }
        return await self.create_run(thread_id, payload)

    async def list_thread_runs(self, thread_id: str) -> list[dict[str, Any]]:
        """List the runs of a thread, newest first."""
        result = await self._request("GET", f"/api/threads/{thread_id}/runs")
        return list(result or [])

    async def list_run_events(self, thread_id: str, run_id: str, limit: int = 500) -> list[dict[str, Any]]:
        """Return the runtime event stream of a run."""
        result = await self._request(
            "GET",
            f"/api/threads/{thread_id}/runs/{run_id}/events",
            params={"limit": limit},
        )
        return list(result or [])
