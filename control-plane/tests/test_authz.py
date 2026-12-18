"""Runtime authz: policy evaluation, skill gate, API, permissions."""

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
from app.schemas import AUTHZ_ACTION_PATTERN, AuthzPolicy, AuthzRule, AuthzUpdate
from app.security import PlatformPrincipal, get_principal
from app.services import authz as authz_service
from app.services.authz import _Subject, evaluate_policy

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schema" / "agent-definition.v1.json"


# --- validation -----------------------------------------------------------


def test_authz_actions_are_trimmed_and_deduplicated() -> None:
    rule = AuthzRule(effect="allow", actions=[" bash ", "bash", "write_file"], action_prefixes=["mcp_x_", "mcp_x_"])
    assert rule.actions == ["bash", "write_file"]
    assert rule.action_prefixes == ["mcp_x_"]


@pytest.mark.parametrize("bad", ["rm -rf", "", "   ", "a b", "名字", "-lead"])
def test_bad_authz_actions_are_refused(bad: str) -> None:
    with pytest.raises(ValidationError):
        AuthzRule(effect="allow", actions=[bad])


def test_authz_rule_needs_a_target() -> None:
    with pytest.raises(ValidationError) as caught:
        AuthzRule(effect="allow")
    assert "at least one action" in str(caught.value)


def test_authz_default_effect_is_deny() -> None:
    policy = AuthzPolicy()
    assert policy.default_effect == "deny"
    assert policy.rules == []


def test_authz_update_accepts_null() -> None:
    assert AuthzUpdate.model_validate({"authz": None}).authz is None
    assert AuthzUpdate.model_validate(
        {"authz": {"default_effect": "deny", "rules": [{"effect": "allow", "actions": ["bash"]}]}}
    ).authz


def test_json_schema_authz_default_is_deny() -> None:
    props = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))["properties"]["authz"]["properties"]
    assert props["default_effect"]["default"] == "deny"
    assert props["rules"]["items"]["properties"]["actions"]["items"]["pattern"] == AUTHZ_ACTION_PATTERN
    assert re.match(AUTHZ_ACTION_PATTERN, "skill:web-search")
    assert re.match(AUTHZ_ACTION_PATTERN, "mcp:github:create_issue")


def test_permission_matrix_for_authz_write() -> None:
    assert can(ROLE_OWNER, "authz:write")
    assert can(ROLE_ADMIN, "authz:write")
    assert not can(ROLE_MEMBER, "authz:write")
    assert can(ROLE_MEMBER, "authz:read")


# --- pure evaluation ------------------------------------------------------


def test_no_policy_allows() -> None:
    verdict = evaluate_policy(None, tool="bash", subject=_Subject("channel_user", "ou_1"))
    assert verdict.effect == "allow"
    assert verdict.default_applied is True


def test_deny_default_allowlist() -> None:
    policy = AuthzPolicy(
        default_effect="deny",
        rules=[AuthzRule(id="allow-bash", effect="allow", actions=["bash"])],
    )
    subject = _Subject("channel_user", "ou_1")
    assert evaluate_policy(policy, tool="bash", subject=subject).effect == "allow"
    denied = evaluate_policy(policy, tool="write_file", subject=subject)
    assert denied.effect == "deny"
    assert denied.default_applied is True
    assert "default_effect" in (denied.message or "")


def test_prefix_match_and_deny_beats_allow_same_priority() -> None:
    policy = AuthzPolicy(
        default_effect="deny",
        rules=[
            AuthzRule(id="allow-mcp", effect="allow", action_prefixes=["mcp_"], priority=100),
            AuthzRule(id="deny-write", effect="deny", actions=["mcp_github.create_issue"], priority=100),
        ],
    )
    subject = _Subject("channel_user", "ou_1")
    assert evaluate_policy(policy, tool="mcp_github.create_issue", subject=subject).rule_id == "deny-write"
    assert evaluate_policy(policy, tool="mcp_github.list", subject=subject).rule_id == "allow-mcp"


def test_higher_priority_wins() -> None:
    policy = AuthzPolicy(
        default_effect="deny",
        rules=[
            AuthzRule(id="low-deny", effect="deny", actions=["bash"], priority=10),
            AuthzRule(id="high-allow", effect="allow", actions=["bash"], priority=200),
        ],
    )
    assert evaluate_policy(policy, tool="bash", subject=_Subject("channel_user", "ou_1")).rule_id == "high-allow"


def test_subject_channel_user_filter() -> None:
    from app.schemas import AuthzSubjects

    policy = AuthzPolicy(
        default_effect="deny",
        rules=[
            AuthzRule(
                id="only-alice",
                effect="allow",
                actions=["bash"],
                subjects=AuthzSubjects(channel_user_ids=["ou_alice"]),
            )
        ],
    )
    assert evaluate_policy(policy, tool="bash", subject=_Subject("channel_user", "ou_alice")).effect == "allow"
    assert evaluate_policy(policy, tool="bash", subject=_Subject("channel_user", "ou_bob")).effect == "deny"


# --- check_tool_call with stubs ------------------------------------------


class _Session:
    def __init__(self, *, run=None, agent=None, tenant=None, skills=None):
        self.run = run
        self.agent = agent
        self.tenant = tenant
        self.skills = skills or []
        self.added: list[object] = []
        self.commits = 0

    async def get(self, model, ident):  # noqa: ARG002
        name = getattr(model, "__name__", str(model))
        if name == "Agent":
            return self.agent
        if name == "Tenant":
            return self.tenant
        return None

    async def scalar(self, statement):  # noqa: ARG002
        return self.run

    async def scalars(self, statement):  # noqa: ARG002
        return self.skills

    def add(self, row) -> None:
        self.added.append(row)

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, row) -> None:  # noqa: ARG002
        return None

    async def rollback(self) -> None:
        return None


def _agent(*, authz: dict | None = None, skills: list[str] | None = None):
    definition: dict = {"schema_version": "1.0", "name": "ops-bot", "system_prompt": "hi"}
    if authz is not None:
        definition["authz"] = authz
    if skills is not None:
        definition["skills"] = {"enabled": skills}
    return SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        name="ops-bot",
        version=1,
        status="published",
        definition=definition,
    )


def _run(agent, *, user_id: str = "ou_1"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=agent.tenant_id,
        agent_id=agent.id,
        deerflow_user_id="ns:acme:x",
        status="running",
        trace_id="tr-1",
        thread_id="th-1",
        channel_context={"user_id": user_id, "channel": "feishu", "chat_id": "oc_1"},
    )


@pytest.mark.asyncio
async def test_check_allows_when_no_authz_configured() -> None:
    agent = _agent()
    session = _Session(run=_run(agent), agent=agent, tenant=SimpleNamespace(slug="acme"))
    result = await authz_service.check_tool_call(
        session, user_id="ns:acme:x", tool="bash", args={"cmd": "ls"}, trace_id="tr-1"
    )
    assert result.action == "allow"


@pytest.mark.asyncio
async def test_check_denies_unlisted_tool() -> None:
    agent = _agent(
        authz={
            "default_effect": "deny",
            "rules": [{"id": "allow-bash", "effect": "allow", "actions": ["bash"]}],
        }
    )
    session = _Session(run=_run(agent), agent=agent, tenant=SimpleNamespace(slug="acme"))
    result = await authz_service.check_tool_call(
        session, user_id="ns:acme:x", tool="write_file", args={}, trace_id="tr-1"
    )
    assert result.action == "deny"
    assert "write_file" in (result.message or "")
    assert "ops-bot" in (result.message or "")
    assert any(getattr(row, "action", None) == "authz.decision" for row in session.added)


@pytest.mark.asyncio
async def test_skill_runtime_gate_denies_rollout_narrow() -> None:
    agent = _agent(
        authz={
            "default_effect": "deny",
            "rules": [{"id": "allow-skill", "effect": "allow", "skills": ["web-search"]}],
        },
        skills=["web-search"],
    )
    skill_row = SimpleNamespace(
        name="web-search",
        review_state="approved",
        rollout_mode="tenants",
        rollout_tenants=["other"],
        tenant_id=uuid.uuid4(),
        enabled=True,
        submitted_by=None,
        reviewed_by="owner",
        review_reason=None,
    )
    session = _Session(
        run=_run(agent),
        agent=agent,
        tenant=SimpleNamespace(slug="acme"),
        skills=[skill_row],
    )
    result = await authz_service.check_tool_call(
        session, user_id="ns:acme:x", tool="web-search", args={}, trace_id="tr-1"
    )
    assert result.action == "deny"
    assert result.rule_id == "skill-runtime-gate"
    assert "not rolled out" in (result.message or "")


# --- API ------------------------------------------------------------------


class _AgentSession:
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


def _stored_agent(*, status: str = "published", authz: dict | None = None):
    definition = {"schema_version": "1.0", "name": "agent-x", "system_prompt": "hello"}
    if authz is not None:
        definition["authz"] = authz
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


def _api_client(agent, role: str, monkeypatch: pytest.MonkeyPatch) -> tuple[httpx.AsyncClient, _AgentSession]:
    session = _AgentSession(agent)

    async def _tenant(_session, _slug):
        return agent.tenant_id

    monkeypatch.setattr(agents_router, "resolve_tenant_id", _tenant)

    def _no_deerflow(_principal):
        raise AssertionError("editing the authz policy must not call DeerFlow")

    monkeypatch.setattr(agents_router, "_client", _no_deerflow)

    app = FastAPI()
    app.include_router(agents_router.router)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_principal] = lambda: PlatformPrincipal(
        tenant_slug="acme", user_id="u1", role=role, deerflow_user_id="platform:acme:u1"
    )
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://test"), session


@pytest.mark.asyncio
async def test_put_authz_requires_write_permission(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _stored_agent()
    client, session = _api_client(agent, ROLE_MEMBER, monkeypatch)
    async with client:
        response = await client.put(
            "/platform/v1/agents/agent-x/authz",
            json={"authz": {"default_effect": "deny", "rules": [{"effect": "allow", "actions": ["bash"]}]}},
        )
    assert response.status_code == 403
    assert "authz:write" in response.json()["detail"]
    assert session.added == []


@pytest.mark.asyncio
async def test_put_and_get_authz(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _stored_agent()
    client, session = _api_client(agent, ROLE_ADMIN, monkeypatch)
    async with client:
        put = await client.put(
            "/platform/v1/agents/agent-x/authz",
            json={
                "authz": {
                    "default_effect": "deny",
                    "rules": [
                        {
                            "id": "allow-list",
                            "effect": "allow",
                            "actions": ["bash"],
                            "action_prefixes": ["mcp_safe_"],
                        }
                    ],
                }
            },
        )
        assert put.status_code == 200, put.text
        body = put.json()
        assert body["version"] == 4
        assert body["authz"]["default_effect"] == "deny"
        assert body["authz"]["rules"][0]["actions"] == ["bash"]
        got = await client.get("/platform/v1/agents/agent-x/authz")
        assert got.status_code == 200
        assert got.json()["authz"]["rules"][0]["action_prefixes"] == ["mcp_safe_"]
    assert any(getattr(row, "action", None) == "agent.authz_updated" for row in session.added)


@pytest.mark.asyncio
async def test_put_null_switches_authz_off(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _stored_agent(authz={"default_effect": "deny", "rules": [{"effect": "allow", "actions": ["bash"]}]})
    client, _ = _api_client(agent, ROLE_OWNER, monkeypatch)
    async with client:
        response = await client.put("/platform/v1/agents/agent-x/authz", json={"authz": None})
    assert response.status_code == 200
    assert response.json()["authz"] is None
    assert "authz" not in agent.definition
