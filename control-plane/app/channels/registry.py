"""The channel registry.

A channel is built from the settings, so adding one is a matter of
credentials, not of code. The instances are cached per process: an
adapter holds an HTTP client, and building a new one per callback would
throw away the connection pool every time.
"""

from __future__ import annotations

from typing import Any

from app.channels.base import ChannelAdapter, ChannelNotConfigured
from app.channels.feishu import FeishuBotAdapter
from app.config import settings

CHANNEL_LABELS = {
    "feishu": "飞书机器人",
}

_instances: dict[str, ChannelAdapter] = {}


def build_channel(name: str) -> ChannelAdapter:
    """Return the adapter of a channel.

    Raises :class:`ChannelNotConfigured` when the channel is switched off
    or its credentials are missing.
    """
    cached = _instances.get(name)
    if cached is not None:
        return cached

    if name == "feishu":
        if not settings.channel_feishu_enabled:
            raise ChannelNotConfigured("the Feishu channel is switched off")
        if not settings.feishu_app_id or not settings.feishu_app_secret:
            raise ChannelNotConfigured("the Feishu application credentials are missing")
        adapter = FeishuBotAdapter(
            app_id=settings.feishu_app_id,
            app_secret=settings.feishu_app_secret,
            verification_token=settings.feishu_verification_token,
            encrypt_key=settings.feishu_encrypt_key,
            api_base=settings.channel_feishu_api_base or settings.feishu_api_base,
        )
        _instances[name] = adapter
        return adapter

    raise ChannelNotConfigured(f"unknown channel {name!r}")


def channel_status() -> list[dict[str, Any]]:
    """Describe the channels for the console."""
    statuses: list[dict[str, Any]] = []

    feishu_ready = bool(settings.feishu_app_id and settings.feishu_app_secret)
    statuses.append(
        {
            "name": "feishu",
            "label": CHANNEL_LABELS["feishu"],
            "enabled": settings.channel_feishu_enabled,
            "configured": feishu_ready,
            "app_id": _mask(settings.feishu_app_id),
            "verification_token": bool(settings.feishu_verification_token),
            "encrypt_key": bool(settings.feishu_encrypt_key),
            "webhook_path": "/platform/v1/channels/feishu/events",
            "webhook_url": _webhook_url("/platform/v1/channels/feishu/events"),
            "detail": (
                "回调地址已就绪"
                if settings.channel_feishu_enabled and feishu_ready
                else "缺少应用凭据或未启用"
            ),
        }
    )
    return statuses


def _webhook_url(path: str) -> str:
    """The address the Feishu console has to call."""
    base = settings.public_url.rstrip("/")
    return f"{base}{path}" if base else path


def _mask(value: str) -> str:
    """Show the beginning of an app id, never the whole secret."""
    if not value:
        return ""
    if len(value) <= 8:
        return "***"
    return f"{value[:6]}***{value[-2:]}"
