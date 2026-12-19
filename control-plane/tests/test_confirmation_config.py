"""The console edits an agent's confirmation policy: validation, API, permissions."""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from app.auth.roles import ROLE_ADMIN, ROLE_MEMBER, ROLE_OWNER, can
from app.db import get_session
from app.routers import agents as agents_router
from app.schemas import CONFIRMATION_TOOL_PATTERN, ConfirmationPolicy, ConfirmationUpdate
from app.security import PlatformPrincipal, get_principal

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schema" / "agent-definition.v1.json"


# --- validation -----------------------------------------------------------


def test_names_are_trimmed_and_deduplicated() -> None:
    policy = ConfirmationPolicy(tools=[" bash ", "bash", "write_file"], tool_prefixes=["mcp_x_", "mcp_x_"])
    assert policy.tools == ["bash", "write_file"]
    assert policy.tool_prefixes == ["mcp_x_"]


@pytest.mark.parametrize("bad", ["rm -rf", "mcp_*", "", "   ", "a b", "名字", "-lead"])
def test_bad_tool_names_are_refused(bad: str) -> None:
    with pytest.raises(ValidationError):
        ConfirmationPolicy(tools=[bad])
    with pytest.raises(ValidationError):
        ConfirmationPolicy(tool_prefixes=[bad])


def test_the_error_names_the_offending_entry() -> None:
    with pytest.raises(ValidationError) as caught:
        ConfirmationPolicy(tools=["mcp_*"])
    assert "'mcp_*'" in str(caught.value)
    assert "wildcards" in str(caught.value)


@pytest.mark.parametrize("seconds", [4, 301, 0, -1])
def test_timeout_bounds(seconds: int) -> None:
    with pytest.raises(ValidationError):
        ConfirmationPolicy(tools=["bash"], timeout_seconds=seconds)


def test_prompt_is_clipped_to_500_and_blank_becomes_default() -> None:
    with pytest.raises(ValidationError):
        ConfirmationPolicy(tools=["bash"], prompt="x" * 501)
    assert ConfirmationPolicy(tools=["bash"], prompt="   ").prompt is None
    assert ConfirmationPolicy(tools=["bash"], prompt=" 请确认 ").prompt == "请确认"


def test_unknown_fields_are_refused() -> None:
    with pytest.raises(ValidationError):
        ConfirmationPolicy.model_validate({"tools": ["bash"], "mode": "always"})


def test_an_update_needs_a_rule_or_null() -> None:
    with pytest.raises(ValidationError) as caught:
        ConfirmationUpdate.model_validate({"confirmation": {"timeout_seconds": 30}})
    assert "at least one tool or tool prefix" in str(caught.value)
    assert ConfirmationUpdate.model_validate({"confirmation": None}).confirmation is None
    assert ConfirmationUpdate.model_validate({"confirmation": {"tool_prefixes": ["mcp_"]}}).confirmation


def test_json_schema_uses_the_same_name_pattern() -> None:
    props = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))["properties"]["confirmation"]["properties"]
    assert props["tools"]["items"]["pattern"] == CONFIRMATION_TOOL_PATTERN
    assert props["tool_prefixes"]["items"]["pattern"] == CONFIRMATION_TOOL_PATTERN
    assert re.match(CONFIRMATION_TOOL_PATTERN, "mcp_server.tool-1:v2/x")


def test_permission_matrix_for_confirmation_write() -> None:
    assert can(ROLE_OWNER, "confirmations:write")
    assert can(ROLE_ADMIN, "confirmations:write")
    assert not can(ROLE_MEMBER, "confirmations:write")
    assert can(ROLE_MEMBER, "confirmations:read")


# --- API ------------------------------------------------------------------


class _Session:
    def __init__(self, agent) -> None:
        self.agent = agent
        self.added: list[object] = []
        self.commits = 0

    async def scalar(self, statement):  # noqa: ARG002
        return self.agent

    def add(self, row) -> None:
        self.added.append(row)

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, row) -> None:  # noqa: ARG002
        return None

    async def rollback(self) -> None:
        return None


def _stored_agent(*, status: str = "published", confirmation: dict | None = None):
    definition = {"schema_version": "1.0", "name": "agent-x", "system_prompt": "hello"}
    if confirmation is not None:
        definition["confirmation"] = confirmation
    return SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        name="agent-x",
        version=3,
        status=status,
        visibility="private",
        definition=definition,
        deerflow_agent_name="agent-x",
        published_at=datetime.now(UTC),
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )


def _client(agent, role: str, monkeypatch: pytest.MonkeyPatch) -> tuple[httpx.AsyncClient, _Session]:
    session = _Session(agent)

    async def _tenant(_session, _slug):
        return agent.tenant_id

    monkeypatch.setattr(agents_router, "resolve_tenant_id", _tenant)

    def _no_deerflow(_principal):
        raise AssertionError("editing the confirmation policy must not call DeerFlow")

    monkeypatch.setattr(agents_router, "_client", _no_deerflow)

    app = FastAPI()
    app.include_router(agents_router.router)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_principal] = lambda: PlatformPrincipal(
        tenant_slug="acme", user_id="u1", role=role, deerflow_user_id="platform:acme:u1"
    )
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://test"), session


async def test_put_stores_policy_versions_it_and_does_not_republish(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _stored_agent()
    client, session = _client(agent, ROLE_ADMIN, monkeypatch)
    async with client:
        response = await client.put(
            "/platform/v1/agents/agent-x/confirmation",
            json={"confirmation": {"tools": ["bash"], "tool_prefixes": ["mcp_danger_"], "timeout_seconds": 45, "prompt": "确认？"}},
        )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["version"] == 4
    assert body["confirmation"] == {
        "tools": ["bash"],
        "tool_prefixes": ["mcp_danger_"],
        "timeout_seconds": 45,
        "prompt": "确认？",
        "mode": None,
    }
    assert agent.definition["confirmation"]["timeout_seconds"] == 45
    kinds = [type(row).__name__ for row in session.added]
    assert kinds == ["AgentVersion", "AuditLog"]
    assert session.added[1].action == "agent.confirmation_updated"
    assert session.added[1].detail["tools"] == ["bash"]


async def test_get_returns_policy_and_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _stored_agent(confirmation={"tools": ["bash"], "timeout_seconds": 30})
    client, _ = _client(agent, ROLE_MEMBER, monkeypatch)
    async with client:
        response = await client.get("/platform/v1/agents/agent-x/confirmation")
    assert response.status_code == 200
    body = response.json()
    assert body["confirmation"]["tools"] == ["bash"]
    assert body["default_timeout_seconds"] == 30
    assert body["default_prompt"]


async def test_put_null_switches_it_off(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _stored_agent(confirmation={"tools": ["bash"], "timeout_seconds": 30})
    client, _ = _client(agent, ROLE_OWNER, monkeypatch)
    async with client:
        response = await client.put("/platform/v1/agents/agent-x/confirmation", json={"confirmation": None})
    assert response.status_code == 200
    assert response.json()["confirmation"] is None
    assert "confirmation" not in agent.definition


async def test_member_cannot_change_the_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _stored_agent()
    client, session = _client(agent, ROLE_MEMBER, monkeypatch)
    async with client:
        response = await client.put(
            "/platform/v1/agents/agent-x/confirmation", json={"confirmation": {"tools": ["bash"]}}
        )
    assert response.status_code == 403
    assert "confirmations:write" in response.json()["detail"]
    assert session.added == []
    assert "confirmation" not in agent.definition


@pytest.mark.parametrize(
    "payload",
    [
        {"confirmation": {"tools": ["mcp_*"]}},
        {"confirmation": {"timeout_seconds": 30}},
        {"confirmation": {"tools": ["bash"], "timeout_seconds": 1}},
        {"confirmation": {"tools": ["bash"], "extra": 1}},
    ],
)
async def test_invalid_policy_is_422_and_nothing_is_stored(payload: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _stored_agent()
    client, session = _client(agent, ROLE_ADMIN, monkeypatch)
    async with client:
        response = await client.put("/platform/v1/agents/agent-x/confirmation", json=payload)
    assert response.status_code == 422
    assert session.added == []
    assert "confirmation" not in agent.definition


async def test_archived_agent_is_409(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _stored_agent(status="archived")
    client, _ = _client(agent, ROLE_ADMIN, monkeypatch)
    async with client:
        response = await client.put(
            "/platform/v1/agents/agent-x/confirmation", json={"confirmation": {"tools": ["bash"]}}
        )
    assert response.status_code == 409
    assert "archived" in response.json()["detail"]


async def test_member_cannot_slip_a_policy_change_through_the_full_update(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _stored_agent(confirmation={"tools": ["bash"], "timeout_seconds": 30})
    client, session = _client(agent, ROLE_MEMBER, monkeypatch)
    async with client:
        response = await client.put(
            "/platform/v1/agents/agent-x",
            json={"schema_version": "1.0", "name": "agent-x", "system_prompt": "hello"},
        )
    assert response.status_code == 403
    assert "confirmations:write" in response.json()["detail"]
    assert session.added == []
    assert agent.definition["confirmation"]["tools"] == ["bash"]


async def test_member_may_still_edit_other_fields_when_the_policy_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _stored_agent(confirmation={"tools": ["bash"], "timeout_seconds": 30})
    client, session = _client(agent, ROLE_MEMBER, monkeypatch)

    class _Client:
        owner_user_id = "platform:acme:u1"

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(agents_router, "_client", lambda _principal: _Client())

    async def _publish(_session, *, agent, client, actor_id, revision):  # noqa: ARG001
        assert revision
        await _session.commit()
        return agent

    monkeypatch.setattr(agents_router, "publish", _publish)

    async with client:
        response = await client.put(
            "/platform/v1/agents/agent-x",
            json={
                "schema_version": "1.0",
                "name": "agent-x",
                "system_prompt": "changed",
                "confirmation": {"tools": ["bash"], "timeout_seconds": 30},
            },
        )
    assert response.status_code == 200, response.text
    assert agent.definition["system_prompt"] == "changed"
    assert session.commits >= 1
