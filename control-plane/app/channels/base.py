"""The contract every channel adapter implements."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any


class ChannelError(RuntimeError):
    """A channel could not do what was asked."""


class ChannelAuthError(ChannelError):
    """The inbound request did not prove that it came from the channel."""


class ChannelNotConfigured(ChannelError):
    """The channel is switched off or missing its credentials."""


@dataclass(frozen=True, slots=True)
class Handshake:
    """A provider handshake that carries no user message.

    Feishu sends one when the event subscription URL is registered. The
    platform has to answer with the same challenge, otherwise the console
    refuses the callback.
    """

    challenge: str


@dataclass(frozen=True, slots=True)
class InboundMessage:
    """One user message that arrived through a channel."""

    channel: str
    event_id: str
    message_id: str
    chat_id: str
    chat_type: str
    user_id: str
    text: str
    received_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def is_direct(self) -> bool:
        """Whether the message came from a one to one chat."""
        return self.chat_type == "p2p"


@dataclass(frozen=True, slots=True)
class CardAction:
    """A click on an interactive card (approve / reject)."""

    channel: str
    event_id: str
    user_id: str
    confirmation_id: str
    decision: str
    action_token: str
    message_id: str = ""
    chat_id: str = ""
    received_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    raw: dict[str, Any] = field(default_factory=dict)


class ChannelAdapter(ABC):
    """Base class for the channel adapters.

    An adapter owns exactly two responsibilities: decide whether an inbound
    request is genuine, and put text back into the conversation it came
    from. Everything the platform does with the message -- which tenant it
    belongs to, which agent answers it, what the quota is -- happens in the
    routing service, so a new channel never has to repeat it.
    """

    name: str

    @abstractmethod
    async def verify(
        self,
        body: bytes,
        headers: Mapping[str, str],
    ) -> Handshake | InboundMessage | CardAction | None:
        """Turn a raw webhook into a handshake, a message, or a card action.

        Raises :class:`ChannelAuthError` when the request did not come from
        the provider.
        """

    @abstractmethod
    async def reply(self, message: InboundMessage, text: str) -> str:
        """Send *text* back into the conversation.

        Returns the provider message id of the reply.
        """

    async def aclose(self) -> None:
        """Release the adapter's resources. The default does nothing."""
        return None
