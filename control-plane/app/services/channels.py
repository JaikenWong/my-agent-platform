"""Channel routing: from an inbound message to a platform conversation.

The channel adapter has already proved that the message came from the
provider. This service decides what happens next:

* which tenant and which agent the conversation belongs to,
* which DeerFlow identity the run acts for,
* what the answer is and how it goes back.

The rule that keeps the tenants apart: a chat belongs to exactly one
tenant, and the binding says so. Nothing in the inbound message decides
that -- the platform does.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.channels.base import ChannelAdapter, InboundMessage
from app.deerflow.client import DeerFlowClient
from app.models import Agent, AuditLog, ChannelBinding, ChannelChat, ChannelEvent, User
from app.services.conversation import ConversationError, run_conversation
from app.services.tracing import collect_run_trace
from app.services.usage import record_run_usage

logger = logging.getLogger(__name__)

UNBOUND_REPLY = (
    "这个会话还没有绑定平台 Agent。\n"
    "请在控制台的「渠道」里把本会话绑定到一个已发布的 Agent，之后我就在这里回答。"
)

AGENT_UNAVAILABLE_REPLY = "绑定的 Agent 已经不可用（可能已归档或没有发布），请在控制台重新绑定。"

RUN_FAILED_REPLY = "这次对话没有跑完：{error}\n可以在控制台的可观测性里查看这次调用链。"


class ChannelRoutingError(RuntimeError):
    """A conversation could not be routed to an agent."""


async def claim_event(session: AsyncSession, *, channel: str, event_id: str) -> bool:
    """Claim an event id.

    Providers retry a callback they did not get an answer for, so the same
    event can arrive twice. The claim is a unique insert: the second copy
    is refused.
    """
    if not event_id:
        return True

    session.add(ChannelEvent(channel=channel, event_id=event_id))
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        return False
    return True


async def remember_chat(session: AsyncSession, message: InboundMessage) -> ChannelChat:
    """Keep track of a chat, bound or not.

    A chat that messages the bot before anyone binds it still shows up in
    the console, which is how the chat id becomes known at all.
    """
    chat = await session.scalar(
        select(ChannelChat).where(
            ChannelChat.channel == message.channel,
            ChannelChat.chat_id == message.chat_id,
        )
    )
    if chat is None:
        chat = ChannelChat(channel=message.channel, chat_id=message.chat_id)
        session.add(chat)

    chat.chat_type = message.chat_type
    chat.last_user_id = message.user_id
    chat.last_text = message.text[:500]
    chat.last_seen_at = datetime.now(UTC)
    await session.commit()
    await session.refresh(chat)
    return chat


async def resolve_binding(
    session: AsyncSession,
    *,
    channel: str,
    chat_id: str,
    user_id: str,
) -> ChannelBinding | None:
    """Find the binding that owns a conversation.

    A binding limited to one external user wins over the binding that
    accepts every member of the chat.
    """
    rows = list(
        await session.scalars(
            select(ChannelBinding).where(
                ChannelBinding.channel == channel,
                ChannelBinding.chat_id == chat_id,
                ChannelBinding.enabled.is_(True),
            )
        )
    )
    for row in rows:
        if not row.enabled:
            continue
        if row.external_user_id and row.external_user_id == user_id:
            return row
    for row in rows:
        if row.enabled and not row.external_user_id:
            return row
    return None


async def handle_inbound(
    session: AsyncSession,
    adapter: ChannelAdapter,
    message: InboundMessage,
    *,
    trace_id: str | None = None,
    client_factory=None,
) -> dict[str, Any]:
    """Answer one inbound message.

    The adapter put the message in the platform; this is where the tenant
    rules apply. The answer goes back through the same adapter.
    """
    binding = await resolve_binding(
        session,
        channel=message.channel,
        chat_id=message.chat_id,
        user_id=message.user_id,
    )

    if binding is None:
        chat = await remember_chat(session, message)
        delivered = await _safe_reply(adapter, message, UNBOUND_REPLY)
        logger.info("channel %s: chat %s is not bound", message.channel, chat.chat_id)
        return {"status": "unbound", "chat_id": message.chat_id, "replied": delivered}

    agent = await session.get(Agent, binding.agent_id)
    if agent is None or agent.status != "published" or not agent.deerflow_agent_name:
        delivered = await _safe_reply(adapter, message, AGENT_UNAVAILABLE_REPLY)
        return {"status": "agent_unavailable", "replied": delivered}

    identity = await _run_identity(session, binding=binding, agent=agent)
    await _audit(
        session,
        tenant_id=binding.tenant_id,
        action="channel.message",
        resource_type="channel_binding",
        resource_id=str(binding.id),
        detail={
            "channel": message.channel,
            "chat_id": message.chat_id,
            "agent": agent.name,
            "text": message.text[:200],
        },
    )

    client = (client_factory or _default_client)(identity)
    client.trace_id = trace_id
    try:
        outcome = await run_conversation(
            client,
            agent_name=agent.deerflow_agent_name,
            message=message.text,
            thread_id=binding.thread_id,
        )
    except ConversationError as exc:
        logger.warning("channel %s: the run failed: %s", message.channel, exc)
        await session.commit()
        delivered = await _safe_reply(adapter, message, RUN_FAILED_REPLY.format(error=exc))
        return {"status": "failed", "error": str(exc), "replied": delivered}

    try:
        binding.thread_id = outcome["thread_id"]
        binding.last_seen_at = datetime.now(UTC)
        await session.commit()

        await record_run_usage(
            session,
            client=client,
            tenant_id=binding.tenant_id,
            agent_id=agent.id,
            thread_id=outcome["thread_id"],
        )
        if trace_id:
            await collect_run_trace(
                session,
                client,
                trace_id=trace_id,
                tenant_id=binding.tenant_id,
                agent_id=agent.id,
                agent_name=agent.name,
                thread_id=outcome["thread_id"],
            )
            await session.commit()
    finally:
        await client.aclose()

    reply = outcome.get("reply") or "（这次运行没有产出内容）"
    delivered = await _safe_reply(adapter, message, reply)
    await _audit(
        session,
        tenant_id=binding.tenant_id,
        action="channel.replied",
        resource_type="channel_binding",
        resource_id=str(binding.id),
        detail={
            "channel": message.channel,
            "chat_id": message.chat_id,
            "agent": agent.name,
            "thread_id": outcome["thread_id"],
            "delivered": delivered,
        },
    )
    await session.commit()

    return {
        "status": "answered",
        "thread_id": outcome["thread_id"],
        "agent": agent.name,
        "reply": reply,
        "replied": delivered,
    }


async def _run_identity(
    session: AsyncSession,
    *,
    binding: ChannelBinding,
    agent: Agent,
) -> str:
    """The DeerFlow identity the run acts for.

    DeerFlow scopes an agent definition by the user it belongs to, so the
    run has to use the same bucket the agent was published into. The
    binding owner is the fallback for agents that predate the record.
    """
    identity = agent.deerflow_owner_user_id
    if identity:
        return identity

    if binding.owner_user_id:
        owner = await session.get(User, binding.owner_user_id)
        if owner is not None and owner.deerflow_user_id:
            return owner.deerflow_user_id

    raise ChannelRoutingError(
        f"the agent {agent.name!r} has no DeerFlow owner; publish it again before binding a channel"
    )


def _default_client(identity: str) -> DeerFlowClient:
    """Build a DeerFlow client for one identity."""
    import os

    from app.config import settings

    token = os.environ.get("DEER_FLOW_INTERNAL_AUTH_TOKEN", "")
    return DeerFlowClient.for_owner(
        settings.deerflow_base_url,
        internal_token=token,
        owner_user_id=identity,
        timeout=settings.deerflow_timeout_seconds,
        run_timeout=settings.deerflow_run_timeout_seconds,
        service_email=settings.deerflow_service_email,
        service_password=settings.deerflow_service_password,
    )


async def _safe_reply(adapter: ChannelAdapter, message: InboundMessage, text: str) -> bool:
    """Send the answer, but never fail the conversation because of it."""
    try:
        await adapter.reply(message, text)
        return True
    except Exception:  # noqa: BLE001 - a failed delivery must not raise
        logger.warning("channel %s: the reply failed", message.channel, exc_info=True)
        return False


async def _audit(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    action: str,
    resource_type: str,
    resource_id: str,
    detail: dict[str, Any],
) -> None:
    session.add(
        AuditLog(
            tenant_id=str(tenant_id),
            actor_id=None,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            detail=detail,
        )
    )
