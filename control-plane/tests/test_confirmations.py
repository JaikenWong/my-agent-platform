"""Path A tool confirmation: policy, check, card decide, Feishu parse."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from app.channels.base import CardAction, ChannelError, ChannelNotConfigured
from app.channels.feishu import FeishuBotAdapter, compute_signature
from app.schemas import AgentDefinition, ConfirmationPolicy
from app.services.confirmations import (
    STATUS_APPROVED,
    STATUS_PENDING,
    STATUS_SEND_FAILED,
    args_digest,
    check_tool_call,
    decide_from_card,
    expire_stale,
    policy_matches,
)
from app.services.projection import project_to_deerflow

TOKEN = "verification-token"
ENCRYPT_KEY = "encrypt-key"


# --- pure helpers ---------------------------------------------------------


def test_policy_matches_exact_and_prefix() -> None:
    policy = ConfirmationPolicy(tools=["bash"], tool_prefixes=["mcp_danger_"])
    assert policy_matches(policy, "bash")
    assert policy_matches(policy, "mcp_danger_rm")
    assert not policy_matches(policy, "read_file")
    assert not policy_matches(None, "bash")


def test_args_digest_is_stable() -> None:
    assert args_digest({"a": 1, "b": 2}) == args_digest({"b": 2, "a": 1})
    assert args_digest({"a": 1}) != args_digest({"a": 2})


def test_args_digest_golden_vectors_match_the_middleware() -> None:
    """The middleware computes the same digest in another process; these vectors are
    pinned in ``extensions/platform-middlewares/tests/test_confirm_interrupt.py`` too."""
    assert args_digest({"path": "/a", "n": 1, "u": "中文"}) == "299747433626b5568c6b553ad4258ebe"
    assert args_digest({}) == "44136fa355b3678a1146ad16f7e8649e"
    assert args_digest({"b": [1, 2], "a": None}) == "c5f84d13a25f42c915a0a02ab8e5d18a"


def test_confirmation_is_not_projected_to_deerflow() -> None:
    definition = AgentDefinition.model_validate(
        {
            "schema_version": "1.0",
            "name": "demo",
            "system_prompt": "hi",
            "confirmation": {
                "tools": ["bash"],
                "tool_prefixes": ["mcp_x_"],
                "timeout_seconds": 30,
            },
        }
    )
    config, _ = project_to_deerflow(definition)
    assert "confirmation" not in config


def test_schema_accepts_confirmation_field() -> None:
    definition = AgentDefinition.model_validate(
        {
            "schema_version": "1.0",
            "name": "demo",
            "system_prompt": "hi",
            "confirmation": {"tools": ["bash"], "timeout_seconds": 30},
        }
    )
    assert definition.confirmation is not None
    assert definition.confirmation.tools == ["bash"]


# --- fakes ----------------------------------------------------------------


def _statement_kind(statement) -> str:
    text = str(statement)
    lowered = text.lower()
    if "PendingConfirmation" in text or "pending_confirmations" in lowered:
        return "pending"
    if "PlatformRun" in text or ".runs" in lowered or "platform_data.runs" in lowered:
        return "run"
    try:
        entity = statement.column_descriptions[0]["entity"]
        name = getattr(entity, "__name__", "")
        if name == "PendingConfirmation":
            return "pending"
        if name == "PlatformRun":
            return "run"
    except Exception:  # noqa: BLE001
        pass
    return "unknown"


class _FakeSession:
    def __init__(self, *, runs=None, agents=None, pendings=None):
        self.runs = list(runs or [])
        self.agents = {str(a.id): a for a in (agents or [])}
        self.pendings = list(pendings or [])
        self.added: list[object] = []
        self.commits = 0

    def _filter_pendings(self, statement):
        text = str(statement).lower()
        rows = list(self.pendings)
        # expire_stale compares expires_at; the column also appears in SELECT lists.
        if "expires_at <=" in text or "expires_at <" in text or "expires_at)" in text and "<=" in text:
            now = datetime.now(UTC)
            return [
                p
                for p in rows
                if getattr(p, "status", None) == STATUS_PENDING
                and getattr(p, "expires_at", now) <= now
            ]
        # Bind-parameter form still mentions the compared columns in WHERE.
        where = text.split("where", 1)[-1] if "where" in text else ""
        if "expires_at" in where:
            now = datetime.now(UTC)
            return [
                p
                for p in rows
                if getattr(p, "status", None) == STATUS_PENDING
                and getattr(p, "expires_at", now) <= now
            ]
        if "status" in where:
            # reusable approval vs anything else: prefer approved when that
            # comparison is present in the WHERE clause shape used by the service.
            return [p for p in rows if getattr(p, "status", None) == STATUS_APPROVED]
        return rows

    async def scalars(self, statement):
        kind = _statement_kind(statement)
        if kind == "run":
            return list(self.runs)
        return self._filter_pendings(statement)

    async def scalar(self, statement):
        kind = _statement_kind(statement)
        if kind == "run":
            return self.runs[0] if self.runs else None
        rows = self._filter_pendings(statement)
        return rows[0] if rows else None

    async def get(self, model, key):
        name = getattr(model, "__name__", str(model))
        if name == "Agent":
            return self.agents.get(str(key))
        if name == "PendingConfirmation":
            for row in self.pendings:
                if str(row.id) == str(key):
                    return row
            for row in self.added:
                if getattr(row, "__tablename__", "") == "pending_confirmations" and str(row.id) == str(key):
                    return row
        return None

    def add(self, row):
        self.added.append(row)
        if getattr(row, "__tablename__", "") == "pending_confirmations":
            if getattr(row, "id", None) is None:
                row.id = uuid.uuid4()
            self.pendings.append(row)

    async def commit(self):
        self.commits += 1

    async def refresh(self, row):  # noqa: ARG002
        if getattr(row, "id", None) is None:
            row.id = uuid.uuid4()
        return None

    async def rollback(self):
        return None


def _agent(*, confirmation=None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        name="agent-x",
        status="published",
        deerflow_agent_name="agent-x",
        deerflow_owner_user_id="platform:acme:owner",
        definition={
            "schema_version": "1.0",
            "name": "agent-x",
            "system_prompt": "x",
            "confirmation": confirmation
            or {"tools": ["bash"], "tool_prefixes": ["mcp_danger_"], "timeout_seconds": 30},
        },
        __tablename__="agents",
    )


def _run(*, agent, user_id="on_user", trace_id="tr-1"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        agent_id=agent.id,
        agent_name=agent.name,
        deerflow_user_id="platform:acme:owner",
        thread_id="th-1",
        status="running",
        trace_id=trace_id,
        channel_context={
            "channel": "feishu",
            "message_id": "om_1",
            "chat_id": "oc_1",
            "user_id": user_id,
            "binding_id": str(uuid.uuid4()),
            "text": "run bash",
        },
        created_at=datetime.now(UTC),
        __tablename__="runs",
    )


def _pending(*, agent, run, status=STATUS_PENDING, digest=None, token="tok", user="on_user"):
    now = datetime.now(UTC)
    return SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=run.tenant_id,
        agent_id=agent.id,
        agent_name=agent.name,
        run_id=run.id,
        binding_id=uuid.UUID(run.channel_context["binding_id"]),
        thread_id=run.thread_id,
        deerflow_user_id=run.deerflow_user_id,
        external_user_id=user,
        channel="feishu",
        chat_id="oc_1",
        source_message_id="om_1",
        tool_name="bash",
        tool_args={"cmd": "ls"},
        args_digest=digest or args_digest({"cmd": "ls"}),
        action_token=token,
        status=status,
        prompt="confirm",
        card_message_id=None,
        expires_at=now + timedelta(seconds=30),
        decided_at=None,
        decided_by=None,
        follow_up_run_id=None,
        created_at=now,
        __tablename__="pending_confirmations",
    )


class _FakeCardAdapter:
    name = "feishu"

    def __init__(self) -> None:
        self.cards: list[dict] = []
        self.replies: list[str] = []

    async def send_confirmation_card(self, **kwargs):
        self.cards.append(kwargs)
        return "om_card"

    async def reply(self, message, text):  # noqa: ARG002
        self.replies.append(text)
        return "om_reply"


# --- check / decide -------------------------------------------------------


async def test_check_allows_when_no_channel_context() -> None:
    session = _FakeSession(runs=[])
    result = await check_tool_call(
        session,
        user_id="platform:acme:owner",
        tool="bash",
        args={"cmd": "ls"},
        trace_id="missing",
    )
    assert result.action == "allow"


async def test_check_awaits_when_tool_needs_confirmation() -> None:
    agent = _agent()
    run = _run(agent=agent)
    session = _FakeSession(runs=[run], agents=[agent], pendings=[])
    adapter = _FakeCardAdapter()

    result = await check_tool_call(
        session,
        user_id=run.deerflow_user_id,
        tool="bash",
        args={"cmd": "ls"},
        trace_id=run.trace_id,
        adapter=adapter,
    )

    assert result.action == "await_confirmation"
    assert result.confirmation_id
    assert result.args_digest == args_digest({"cmd": "ls"})
    assert adapter.cards
    assert any(getattr(row, "__tablename__", "") == "pending_confirmations" for row in session.added)


async def test_check_allows_and_consumes_matching_approval() -> None:
    agent = _agent()
    run = _run(agent=agent)
    digest = args_digest({"cmd": "ls"})
    pending = _pending(agent=agent, run=run, status=STATUS_APPROVED, digest=digest)
    session = _FakeSession(runs=[run], agents=[agent], pendings=[pending])

    result = await check_tool_call(
        session,
        user_id=run.deerflow_user_id,
        tool="bash",
        args={"cmd": "ls"},
        trace_id=run.trace_id,
        adapter=_FakeCardAdapter(),
    )

    assert result.action == "allow"
    assert pending.status == "consumed"


async def test_decide_rejects_non_speaker() -> None:
    agent = _agent()
    run = _run(agent=agent)
    pending = _pending(agent=agent, run=run, token="secret")
    session = _FakeSession(agents=[agent], pendings=[pending])

    outcome = await decide_from_card(
        session,
        confirmation_id=str(pending.id),
        decision="approve",
        action_token="secret",
        operator_user_id="someone-else",
        adapter=_FakeCardAdapter(),
    )
    assert outcome["ok"] is False
    assert "原发言人" in outcome["toast"]
    assert pending.status == STATUS_PENDING


async def test_decide_approve_queues_follow_up(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _agent()
    run = _run(agent=agent)
    pending = _pending(agent=agent, run=run, token="secret")
    session = _FakeSession(agents=[agent], pendings=[pending])
    adapter = _FakeCardAdapter()

    follow = SimpleNamespace(id=uuid.uuid4())

    async def _submit(*args, **kwargs):  # noqa: ARG001
        return follow

    monkeypatch.setattr("app.services.confirmations.run_service.submit", _submit)

    outcome = await decide_from_card(
        session,
        confirmation_id=str(pending.id),
        decision="approve",
        action_token="secret",
        operator_user_id="on_user",
        adapter=adapter,
    )
    assert outcome["ok"] is True
    assert pending.status == STATUS_APPROVED
    assert pending.follow_up_run_id == follow.id
    assert adapter.replies


async def test_expire_stale_flips_pending() -> None:
    agent = _agent()
    run = _run(agent=agent)
    pending = _pending(agent=agent, run=run)
    pending.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    session = _FakeSession(pendings=[pending])

    flipped = await expire_stale(session)
    assert flipped == 1
    assert pending.status == "expired"


# --- card delivery failure: deny, persist, never wait ----------------------


class _FailingCardAdapter(_FakeCardAdapter):
    def __init__(self, exc: Exception) -> None:
        super().__init__()
        self.exc = exc

    async def send_confirmation_card(self, **kwargs):
        self.cards.append(kwargs)
        raise self.exc


class _HangingCardAdapter(_FakeCardAdapter):
    async def send_confirmation_card(self, **kwargs):
        self.cards.append(kwargs)
        await asyncio.sleep(30)
        return "om_never"


class _NoCardAdapter:
    name = "feishu"


def _audit_actions(session: _FakeSession) -> list[str]:
    return [getattr(row, "action", "") for row in session.added if getattr(row, "resource_type", "") == "pending_confirmation"]


async def _check_with(adapter) -> tuple[object, _FakeSession]:
    agent = _agent()
    run = _run(agent=agent)
    session = _FakeSession(runs=[run], agents=[agent], pendings=[])
    result = await check_tool_call(
        session,
        user_id=run.deerflow_user_id,
        tool="bash",
        args={"cmd": "ls"},
        trace_id=run.trace_id,
        adapter=adapter,
    )
    return result, session


async def test_card_send_error_denies_and_records_why() -> None:
    result, session = await _check_with(_FailingCardAdapter(ChannelError("the Feishu confirmation card was refused: bot not in chat")))

    assert result.action == "deny"
    assert result.confirmation_id
    assert "could not be delivered" in result.message
    assert "bot not in chat" in result.message
    assert "Nothing was executed" in result.message

    row = session.pendings[0]
    assert row.status == STATUS_SEND_FAILED
    assert "bot not in chat" in row.card_error
    assert row.decided_at is not None
    assert row.card_message_id is None
    assert "confirmation.send_failed" in _audit_actions(session)
    assert "confirmation.requested" not in _audit_actions(session)


async def test_card_send_timeout_denies_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.confirmations.settings.confirmation_card_timeout_seconds", 0.05)

    started = time.monotonic()
    result, session = await _check_with(_HangingCardAdapter())
    elapsed = time.monotonic() - started

    assert elapsed < 2, "a stuck channel must not hold the tool call"
    assert result.action == "deny"
    assert "did not accept the card" in result.message
    assert session.pendings[0].status == STATUS_SEND_FAILED


async def test_adapter_without_card_support_denies() -> None:
    result, session = await _check_with(_NoCardAdapter())
    assert result.action == "deny"
    assert "cannot send interactive cards" in result.message
    assert session.pendings[0].status == STATUS_SEND_FAILED


async def test_unconfigured_channel_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(name: str):
        raise ChannelNotConfigured("the Feishu channel is switched off")

    monkeypatch.setattr("app.channels.registry.build_channel", _boom)

    result, session = await _check_with(None)
    assert result.action == "deny"
    assert "switched off" in result.message
    assert "switched off" in session.pendings[0].card_error


async def test_long_send_error_is_clipped() -> None:
    result, session = await _check_with(_FailingCardAdapter(ChannelError("x" * 5000)))
    assert result.action == "deny"
    assert len(session.pendings[0].card_error) <= 500


async def test_late_click_on_undelivered_card_is_refused() -> None:
    result, session = await _check_with(_FailingCardAdapter(ChannelError("boom")))
    row = session.pendings[0]

    outcome = await decide_from_card(
        session,
        confirmation_id=str(row.id),
        decision="approve",
        action_token=row.action_token,
        operator_user_id="on_user",
        adapter=_FakeCardAdapter(),
    )
    assert outcome["ok"] is False
    assert STATUS_SEND_FAILED in outcome["toast"]
    assert row.status == STATUS_SEND_FAILED
    assert row.follow_up_run_id is None


async def test_blank_message_id_from_the_channel_still_counts_as_delivered() -> None:
    class _BlankId(_FakeCardAdapter):
        async def send_confirmation_card(self, **kwargs):
            return ""

    result, session = await _check_with(_BlankId())
    assert result.action == "await_confirmation"
    assert session.pendings[0].status == STATUS_PENDING


# --- Feishu card ----------------------------------------------------------


def _sign(body: bytes, *, timestamp: str = "1700000000", nonce: str = "abc") -> dict[str, str]:
    return {
        "X-Lark-Request-Timestamp": timestamp,
        "X-Lark-Request-Nonce": nonce,
        "X-Lark-Signature": compute_signature(timestamp, nonce, ENCRYPT_KEY, body),
    }


def _adapter(handler=None) -> FeishuBotAdapter:
    transport = httpx.MockTransport(handler) if handler else None
    return FeishuBotAdapter(
        app_id="cli_test",
        app_secret="secret",
        verification_token=TOKEN,
        encrypt_key=ENCRYPT_KEY,
        api_base="https://feishu.test",
        client=httpx.AsyncClient(transport=transport),
    )


async def test_card_action_event_is_parsed() -> None:
    payload = {
        "schema": "2.0",
        "header": {
            "event_id": "evt-card-1",
            "event_type": "card.action.trigger",
            "token": TOKEN,
        },
        "event": {
            "operator": {"union_id": "on_user", "open_id": "ou_user"},
            "action": {
                "tag": "button",
                "value": {
                    "confirmation_id": "11111111-1111-1111-1111-111111111111",
                    "decision": "approve",
                    "token": "act-1",
                },
            },
            "context": {"open_message_id": "om_card", "open_chat_id": "oc_1"},
        },
    }
    body = json.dumps(payload).encode()
    result = await _adapter().verify(body, _sign(body))
    assert isinstance(result, CardAction)
    assert result.decision == "approve"
    assert result.user_id == "on_user"
    assert result.action_token == "act-1"


async def test_legacy_card_action_is_parsed() -> None:
    payload = {
        "token": TOKEN,
        "open_id": "ou_user",
        "union_id": "on_user",
        "open_message_id": "om_card",
        "action": {
            "tag": "button",
            "value": {
                "confirmation_id": "11111111-1111-1111-1111-111111111111",
                "decision": "reject",
                "token": "act-2",
            },
        },
    }
    body = json.dumps(payload).encode()
    result = await _adapter().verify(body, _sign(body))
    assert isinstance(result, CardAction)
    assert result.decision == "reject"


async def test_confirmation_card_is_sent_as_interactive() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-1", "expire": 7200})
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_card"}})

    adapter = _adapter(handler)
    message_id = await adapter.send_confirmation_card(
        chat_id="oc_1",
        reply_to_message_id="om_1",
        confirmation_id="c-1",
        action_token="tok",
        tool_name="bash",
        args_preview='{"cmd":"ls"}',
        args_digest="abc",
        prompt="请确认",
        timeout_seconds=30,
    )
    assert message_id == "om_card"
    assert seen["body"]["msg_type"] == "interactive"
    card = json.loads(seen["body"]["content"])
    assert card["header"]["title"]["content"] == "需要确认的操作"
    assert any(a.get("value", {}).get("decision") == "approve" for el in card["elements"] if el.get("tag") == "action" for a in el["actions"])
