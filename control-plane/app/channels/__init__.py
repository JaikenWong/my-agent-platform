"""Channel adapters: the platform's way in from an external IM surface.

An adapter turns an inbound webhook into an :class:`InboundMessage` and
sends text back. It knows nothing about tenants, agents or DeerFlow --
that belongs to the routing service. Keeping the two apart is what makes
the second channel (Slack, WeCom, ...) an adapter instead of a feature.
"""

from app.channels.base import (
    ChannelAdapter,
    ChannelAuthError,
    ChannelError,
    ChannelNotConfigured,
    Handshake,
    InboundMessage,
)
from app.channels.registry import build_channel, channel_status

__all__ = [
    "ChannelAdapter",
    "ChannelAuthError",
    "ChannelError",
    "ChannelNotConfigured",
    "Handshake",
    "InboundMessage",
    "build_channel",
    "channel_status",
]
