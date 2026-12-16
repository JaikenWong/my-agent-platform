"""The channel adapter and the routing that turns a message into a run."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy.exc import IntegrityError
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from app.channels.base import ChannelAuthError, InboundMessage
from app.channels.feishu import FeishuBotAdapter, compute_signature, decrypt_event
from app.channels.registry import channel_status
from app.models import PlatformRun
from app.services.channels import claim_event, handle_inbound, resolve_binding

TOKEN = "verification-token"
ENCRYPT_KEY = "encrypt-key"


def _event_payload(text: str = "hello", **overrides) -> dict:
    payload = {
        "schema": "2.0",
        "header": {
            "event_id": "evt-1",
            "event_type": "im.message.receive_v1",
            "token": TOKEN,
        },
        "event": {
            "sender": {
                "sender_id": {"union_id": "on_user", "open_id": "ou_user"},
                "sender_type": "user",
            },
            "message": {
                "message_id": "om_1",
                "chat_id": "oc_1",
                "chat_type": "group",
                "message_type": "text",
                "content": json.dumps({"text": text}),
            },
        },
    }
    payload.update(overrides)
    return payload


def _body(payload: dict) -> bytes:
    return json.dumps(payload).encode("utf-8")


def _sign(body: bytes, *, timestamp: str = "1700000000", nonce: str = "abc") -> dict[str, str]:
    return {
        "X-Lark-Request-Timestamp": timestamp,
        "X-Lark-Request-Nonce": nonce,
        "X-Lark-Signature": compute_signature(timestamp, nonce, ENCRYPT_KEY, body),
    }


def _encrypt(payload: dict) -> str:
    """Encrypt the way Feishu does, so the decryption can be checked."""
    key = hashlib.sha256(ENCRYPT_KEY.encode("utf-8")).digest()
    iv = b"0123456789abcdef"
    plain = json.dumps(payload).encode("utf-8")
    padding = 16 - len(plain) % 16
    plain += bytes([padding]) * padding
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return base64.b64encode(iv + encryptor.update(plain) + encryptor.finalize()).decode()


# --- the adapter ----------------------------------------------------------


def _adapter(handler=None, **kwargs) -> FeishuBotAdapter:
    transport = httpx.MockTransport(handler) if handler else None
    return FeishuBotAdapter(
        app_id="cli_test",
        app_secret="secret",
        verification_token=TOKEN,
        encrypt_key=ENCRYPT_KEY,
        api_base="https://feishu.test",
        client=httpx.AsyncClient(transport=transport),
        **kwargs,
    )


async def test_a_text_message_becomes_an_inbound_message() -> None:
    adapter = _adapter()
    body = _body(_event_payload("你好"))

    message = await adapter.verify(body, _sign(body))

    assert isinstance(message, InboundMessage)
    assert message.channel == "feishu"
    assert message.message_id == "om_1"
    assert message.chat_id == "oc_1"
    assert message.user_id == "on_user"
    assert message.text == "你好"


async def test_the_url_verification_is_answered_with_the_challenge() -> None:
    adapter = _adapter()
    body = _body({"type": "url_verification", "challenge": "ch-1", "token": TOKEN})

    result = await adapter.verify(body, _sign(body))

    assert getattr(result, "challenge", None) == "ch-1"


async def test_a_wrong_signature_is_refused() -> None:
    adapter = _adapter()
    body = _body(_event_payload())
    headers = _sign(body)
    headers["X-Lark-Signature"] = "0" * 64

    with pytest.raises(ChannelAuthError):
        await adapter.verify(body, headers)


async def test_a_wrong_verification_token_is_refused() -> None:
    adapter = _adapter()
    body = _body(_event_payload())
    payload = _event_payload()
    payload["header"]["token"] = "wrong"
    body = _body(payload)

    with pytest.raises(ChannelAuthError):
        await adapter.verify(body, _sign(body))


async def test_a_missing_signature_is_refused() -> None:
    adapter = _adapter()
    body = _body(_event_payload())

    with pytest.raises(ChannelAuthError):
        await adapter.verify(body, {})


async def test_an_encrypted_payload_is_decrypted() -> None:
    adapter = _adapter()
    inner = _event_payload("密文")
    body = _body({"encrypt": _encrypt(inner)})

    message = await adapter.verify(body, _sign(body))

    assert isinstance(message, InboundMessage)
    assert message.text == "密文"


def test_the_decryption_rejects_a_short_payload() -> None:
    with pytest.raises(Exception):
        decrypt_event(base64.b64encode(b"short").decode(), ENCRYPT_KEY)


async def test_a_non_text_message_is_ignored() -> None:
    adapter = _adapter()
    payload = _event_payload()
    payload["event"]["message"]["message_type"] = "image"
    body = _body(payload)

    assert await adapter.verify(body, _sign(body)) is None


async def test_the_reply_goes_to_the_message() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        seen["auth"] = request.headers.get("Authorization")
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-1", "expire": 7200})
        return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_reply"}})

    adapter = _adapter(handler)
    message = InboundMessage(
        channel="feishu",
        event_id="evt-1",
        message_id="om_1",
        chat_id="oc_1",
        chat_type="group",
        user_id="on_user",
        text="你好",
        received_at=datetime.now(UTC),
    )

    reply_id = await adapter.reply(message, "答案")

    assert reply_id == "om_reply"
    assert seen["url"].endswith("/open-apis/im/v1/messages/om_1/reply")
    assert seen["auth"] == "Bearer t-1"
    assert json.loads(seen["body"]["content"])["text"] == "答案"


async def test_a_long_answer_is_clipped() -> None:
    sent: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-1", "expire": 7200})
        sent["body"] = json.loads(request.content)
        return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_reply"}})

    adapter = _adapter(handler)
    message = InboundMessage(
        channel="feishu",
        event_id="evt-1",
        message_id="om_1",
        chat_id="oc_1",
        chat_type="group",
        user_id="on_user",
        text="你好",
    )

    await adapter.reply(message, "x" * 5000)

    text = json.loads(sent["body"]["content"])["text"]
    assert len(text) < 5000
    assert "截断" in text


# --- the routing ----------------------------------------------------------


class _FakeSession:
    """Just enough session for the routing service."""

    def __init__(self, *, rows=None, objects=None):
        self.rows = rows or []
        self.objects = objects or {}
        self.added: list[object] = []
        self.events: list[object] = []
        self.commits = 0

    async def scalars(self, statement):  # noqa: ARG002
        return list(self.rows)

    async def scalar(self, statement):
        # The queued run appends its first stream step, which asks for the
        # highest sequence of that run; everything else asks for one row.
        if "max(" in str(statement).lower():
            return max((row.seq for row in self.events), default=None)
        return self.rows[0] if self.rows else None

    async def get(self, model, key):
        return self.objects.get((model.__name__, str(key)))

    def add(self, row):
        self.added.append(row)
        if getattr(row, "__tablename__", "") == "run_events":
            self.events.append(row)

    async def commit(self):
        self.commits += 1

    async def refresh(self, row):  # noqa: ARG002
        return None

    async def rollback(self):
        return None


def _binding(*, external_user_id: str, enabled: bool = True):
    return SimpleNamespace(
        id="b-1",
        tenant_id="t-1",
        owner_user_id=None,
        channel="feishu",
        chat_id="oc_1",
        external_user_id=external_user_id,
        agent_id="a-1",
        thread_id=None,
        enabled=enabled,
        last_seen_at=None,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )


async def test_the_binding_of_the_user_wins_over_the_open_one() -> None:
    session = _FakeSession(rows=[_binding(external_user_id=""), _binding(external_user_id="on_user")])

    binding = await resolve_binding(session, channel="feishu", chat_id="oc_1", user_id="on_user")

    assert binding is not None
    assert binding.external_user_id == "on_user"


async def test_the_open_binding_serves_every_other_member() -> None:
    session = _FakeSession(rows=[_binding(external_user_id="")])

    binding = await resolve_binding(session, channel="feishu", chat_id="oc_1", user_id="on_somebody")

    assert binding is not None
    assert binding.external_user_id == ""


async def test_a_disabled_binding_is_ignored() -> None:
    session = _FakeSession(rows=[_binding(external_user_id="", enabled=False)])

    assert await resolve_binding(session, channel="feishu", chat_id="oc_1", user_id="on_user") is None


async def test_an_event_is_claimed_only_once() -> None:
    class _ConflictSession(_FakeSession):
        async def commit(self):
            raise IntegrityError("duplicate", {}, Exception())

    session = _ConflictSession()
    assert await claim_event(session, channel="feishu", event_id="evt-1") is False


class _FakeAdapter:
    """An adapter that keeps the answers instead of sending them."""

    name = "feishu"

    def __init__(self) -> None:
        self.replies: list[str] = []

    async def verify(self, body, headers):  # noqa: ARG002
        return None

    async def reply(self, message, text):  # noqa: ARG002
        self.replies.append(text)
        return "om_reply"


class _FakeClient:
    """A DeerFlow client that answers without a gateway."""

    def __init__(self) -> None:
        self.closed = False
        self.trace_id: str | None = None

    async def run_wait(self, thread_id, payload):  # noqa: ARG002
        return {
            "status": "completed",
            "messages": [{"role": "assistant", "content": "答案"}],
        }

    async def create_thread(self, payload):  # noqa: ARG002
        return {"thread_id": "th-1"}

    async def create_run(self, thread_id, payload):  # noqa: ARG002
        return {"run_id": "gr-1"}

    async def get_run(self, thread_id, run_id):  # noqa: ARG002
        return {"run_id": "gr-1", "status": "success"}

    async def get_thread(self, thread_id):  # noqa: ARG002
        return {
            "thread_id": "th-1",
            "status": "idle",
            "interrupts": {},
            "values": {"messages": [{"type": "ai", "content": "答案"}]},
        }

    async def get_thread_token_usage(self, thread_id):  # noqa: ARG002
        return {"total_input_tokens": 10, "total_output_tokens": 5, "by_model": {"deepseek": {}}}

    async def list_thread_runs(self, thread_id):  # noqa: ARG002
        return [{"run_id": "run-1", "status": "completed", "total_tokens": 15}]

    async def list_run_events(self, thread_id, run_id, limit=500):  # noqa: ARG002
        return []

    async def aclose(self) -> None:
        self.closed = True


def _message(text: str = "你好") -> InboundMessage:
    return InboundMessage(
        channel="feishu",
        event_id="evt-1",
        message_id="om_1",
        chat_id="oc_1",
        chat_type="group",
        user_id="on_user",
        text=text,
    )


async def test_an_unbound_chat_is_answered_with_the_hint() -> None:
    adapter = _FakeAdapter()
    session = _FakeSession(rows=[])

    result = await handle_inbound(session, adapter, _message())

    assert result["status"] == "unbound"
    assert adapter.replies
    assert "渠道" in adapter.replies[0]


async def test_a_bound_chat_queues_a_run_instead_of_running_it_inline() -> None:
    binding = _binding(external_user_id="")
    agent = SimpleNamespace(
        id="a-1",
        name="agent-x",
        status="published",
        deerflow_agent_name="agent-x",
        deerflow_owner_user_id="platform:acme:owner-abc",
    )
    adapter = _FakeAdapter()
    session = _FakeSession(
        rows=[binding],
        objects={("Agent", "a-1"): agent},
    )

    result = await handle_inbound(session, adapter, _message(), trace_id="trace-1")

    # The conversation is queued, not run here: that is what makes it
    # survive a restart of the control plane.
    assert result["status"] == "queued"
    assert result["run_id"]
    assert result["agent"] == "agent-x"

    # The answer is not sent yet -- the worker sends it.
    assert adapter.replies == []

    queued = [row for row in session.added if isinstance(row, PlatformRun)]
    assert len(queued) == 1
    assert queued[0].message == "你好"
    assert queued[0].status == "queued"
    assert queued[0].trace_id == "trace-1"
    assert queued[0].channel_context["chat_id"] == "oc_1"
    assert queued[0].channel_context["binding_id"] == str(binding.id)
    assert queued[0].deerflow_user_id == "platform:acme:owner-abc"


async def test_a_missing_agent_is_answered_instead_of_crashing() -> None:
    binding = _binding(external_user_id="")
    adapter = _FakeAdapter()
    session = _FakeSession(rows=[binding], objects={})

    result = await handle_inbound(session, adapter, _message())

    assert result["status"] == "agent_unavailable"
    assert adapter.replies


def test_the_channel_status_matches_its_schema() -> None:
    from app.schemas import ChannelStatusRecord

    for item in channel_status():
        ChannelStatusRecord(**item)
