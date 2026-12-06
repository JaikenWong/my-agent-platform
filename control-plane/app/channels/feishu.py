"""The Feishu bot adapter.

Feishu's "send to the developer server" mode posts every event to one
HTTP endpoint. The platform uses that mode instead of the websocket one
because the callback belongs to the control plane: it is the process that
knows which tenant and which agent a conversation belongs to.

Three things have to be checked before a message is trusted:

1. the payload may be encrypted with the console's Encrypt Key,
2. the request carries a signature over the raw body,
3. the payload carries the console's Verification Token.

The adapter knows nothing about tenants or agents. It turns bytes into an
:class:`InboundMessage` and puts text back into the same conversation.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
from collections.abc import Mapping
from typing import Any

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from app.channels.base import (
    ChannelAdapter,
    ChannelAuthError,
    ChannelError,
    Handshake,
    InboundMessage,
)

logger = logging.getLogger(__name__)

MESSAGE_EVENT = "im.message.receive_v1"
TOKEN_PATH = "/open-apis/auth/v3/tenant_access_token/internal"
REPLY_PATH = "/open-apis/im/v1/messages/{message_id}/reply"

# Feishu refuses a text message above this size; the platform clips its
# answer instead of letting the send fail.
MAX_REPLY_CHARS = 4000


def compute_signature(timestamp: str, nonce: str, encrypt_key: str, body: bytes) -> str:
    """The signature Feishu sends in the X-Lark-Signature header."""
    raw = f"{timestamp}{nonce}{encrypt_key}{body.decode('utf-8')}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def decrypt_event(encrypted: str, encrypt_key: str) -> bytes:
    """Decrypt an encrypted event body.

    Feishu encrypts with AES-256-CBC: the key is the sha256 of the
    Encrypt Key, the first 16 bytes of the payload are the iv and the rest
    is the cipher text with PKCS#7 padding.
    """
    raw = base64.b64decode(encrypted)
    if len(raw) <= 16:
        raise ChannelError("the encrypted payload is too short to carry an iv")

    key = hashlib.sha256(encrypt_key.encode("utf-8")).digest()
    iv, ciphertext = raw[:16], raw[16:]
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()

    padding = padded[-1]
    if not 1 <= padding <= 16:
        raise ChannelError("the decrypted payload has no valid padding")
    return padded[:-padding]


def _header(headers: Mapping[str, str], name: str) -> str:
    """Read a header without caring about its case."""
    wanted = name.lower()
    for key, value in headers.items():
        if key.lower() == wanted:
            return value
    return ""


class FeishuBotAdapter(ChannelAdapter):
    """A Feishu bot that talks to the platform."""

    name = "feishu"

    def __init__(
        self,
        *,
        app_id: str,
        app_secret: str,
        verification_token: str = "",
        encrypt_key: str = "",
        api_base: str = "https://open.feishu.cn",
        timeout: float = 20.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.app_id = app_id
        self.app_secret = app_secret
        self.verification_token = verification_token
        self.encrypt_key = encrypt_key
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout
        self._client = client
        self._token: str | None = None
        self._token_expires_at = 0.0

    # --- inbound ------------------------------------------------------------

    async def verify(
        self,
        body: bytes,
        headers: Mapping[str, str],
    ) -> Handshake | InboundMessage | None:
        """Authenticate a callback and read the message out of it."""
        payload = self._decode(body)
        self._check_auth(payload, body, headers)

        kind = payload.get("type") or (payload.get("header") or {}).get("event_type")
        if kind == "url_verification":
            challenge = payload.get("challenge")
            if not isinstance(challenge, str) or not challenge:
                raise ChannelError("the url verification payload carries no challenge")
            return Handshake(challenge=challenge)

        event = payload.get("event")
        if not isinstance(event, dict):
            return None

        event_type = event.get("type") or (payload.get("header") or {}).get("event_type")
        if event_type != MESSAGE_EVENT:
            return None

        message = self._parse_message(payload, event)
        return message

    def _decode(self, body: bytes) -> dict[str, Any]:
        """Parse the body, decrypting it when the provider encrypted it."""
        try:
            payload = json.loads(body)
        except ValueError as exc:
            raise ChannelError(f"the callback body is not JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ChannelError("the callback body is not a JSON object")

        encrypted = payload.get("encrypt")
        if isinstance(encrypted, str) and encrypted:
            if not self.encrypt_key:
                raise ChannelAuthError("the payload is encrypted but no Encrypt Key is configured")
            plain = decrypt_event(encrypted, self.encrypt_key)
            try:
                payload = json.loads(plain)
            except ValueError as exc:
                raise ChannelError(f"the decrypted payload is not JSON: {exc}") from exc
        return payload

    def _check_auth(
        self,
        payload: dict[str, Any],
        body: bytes,
        headers: Mapping[str, str],
    ) -> None:
        """Prove the callback came from Feishu."""
        if not self.encrypt_key and not self.verification_token:
            raise ChannelAuthError(
                "the Feishu channel has neither an Encrypt Key nor a Verification Token; "
                "an unauthenticated callback is refused"
            )

        if self.encrypt_key:
            timestamp = _header(headers, "X-Lark-Request-Timestamp")
            nonce = _header(headers, "X-Lark-Request-Nonce")
            signature = _header(headers, "X-Lark-Signature")
            if not (timestamp and nonce and signature):
                raise ChannelAuthError("the callback carries no signature headers")
            expected = compute_signature(timestamp, nonce, self.encrypt_key, body)
            if not hmac.compare_digest(expected, signature):
                raise ChannelAuthError("the callback signature does not match")

        if self.verification_token:
            token = self._verification_token(payload)
            if not isinstance(token, str) or not hmac.compare_digest(token, self.verification_token):
                raise ChannelAuthError("the callback carries the wrong Verification Token")

    @staticmethod
    def _verification_token(payload: dict[str, Any]) -> Any:
        """Read the Verification Token out of a callback.

        The event schema 2.0 carries it in the header, the older schema
        and the url verification carry it at the top level.
        """
        header = payload.get("header")
        if isinstance(header, dict) and header.get("token"):
            return header.get("token")
        return payload.get("token")

    def _parse_message(self, payload: dict[str, Any], event: dict[str, Any]) -> InboundMessage | None:
        """Read the text message out of an im.message.receive_v1 event."""
        message = event.get("message")
        if not isinstance(message, dict):
            return None
        if message.get("message_type") != "text":
            # Images, files and posts are not answered by the platform.
            return None

        content = message.get("content")
        text = ""
        if isinstance(content, str):
            try:
                parsed = json.loads(content)
            except ValueError:
                parsed = {}
            if isinstance(parsed, dict):
                raw_text = parsed.get("text")
                text = raw_text if isinstance(raw_text, str) else ""
        if not text.strip():
            return None

        sender = event.get("sender") if isinstance(event.get("sender"), dict) else {}
        sender_id = sender.get("sender_id") if isinstance(sender.get("sender_id"), dict) else {}
        # The union id is stable across the applications of one company, so
        # it is the identity the platform binds a conversation to.
        user_id = (
            sender_id.get("union_id")
            or sender_id.get("open_id")
            or sender_id.get("user_id")
            or ""
        )
        if not isinstance(user_id, str) or not user_id:
            return None

        header = payload.get("header") if isinstance(payload.get("header"), dict) else {}
        event_id = header.get("event_id") or payload.get("event_id") or message.get("message_id") or ""
        chat_id = message.get("chat_id")
        if not isinstance(chat_id, str) or not chat_id:
            return None

        return InboundMessage(
            channel=self.name,
            event_id=str(event_id),
            message_id=str(message.get("message_id") or ""),
            chat_id=chat_id,
            chat_type=str(message.get("chat_type") or ""),
            user_id=user_id,
            text=text,
            raw=payload,
        )

    # --- outbound -----------------------------------------------------------

    async def reply(self, message: InboundMessage, text: str) -> str:
        """Answer in the conversation the message came from."""
        clipped = text[:MAX_REPLY_CHARS]
        if len(text) > MAX_REPLY_CHARS:
            clipped = f"{clipped}\n\n（内容过长，已截断）"

        token = await self._tenant_access_token()
        payload = {
            "msg_type": "text",
            "content": json.dumps({"text": clipped}, ensure_ascii=False),
        }
        response = await self._http_client().post(
            f"{self.api_base}{REPLY_PATH.format(message_id=message.message_id)}",
            json=payload,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=utf-8",
            },
        )
        if response.status_code >= 400:
            raise ChannelError(f"the Feishu reply failed with {response.status_code}: {response.text[:200]}")

        body = response.json()
        if not isinstance(body, dict) or body.get("code") not in (0, None):
            raise ChannelError(f"the Feishu reply was refused: {body.get('msg') if isinstance(body, dict) else body}")
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        return str(data.get("message_id") or "")

    async def _tenant_access_token(self) -> str:
        """Fetch the application token, reusing it until it is about to expire."""
        now = time.monotonic()
        if self._token and now < self._token_expires_at:
            return self._token

        response = await self._http_client().post(
            f"{self.api_base}{TOKEN_PATH}",
            json={"app_id": self.app_id, "app_secret": self.app_secret},
        )
        if response.status_code >= 400:
            raise ChannelError(f"the Feishu token request failed with {response.status_code}")
        body = response.json()
        # The application token sits at the top level, not inside "data".
        token = body.get("tenant_access_token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token:
            raise ChannelError("the Feishu token response carried no token")
        expire = int(body.get("expire") or 7200)
        self._token = token
        self._token_expires_at = now + max(expire - 60, 60)
        return token

    # --- plumbing -----------------------------------------------------------

    def _http_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
