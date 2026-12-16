"""Channel routing: from an inbound message to a platform run.

The channel adapter has already proved that the message came from the
provider. This service decides what happens next:

* which tenant and which agent the conversation belongs to,
* which DeerFlow identity the run acts for,
* the run that answers the message.

The rule that keeps the tenants apart: a chat belongs to exactly one
tenant, and the binding says so. Nothing in the inbound message decides
that -- the platform does.

The conversation itself is **not** run here. The run is queued and a
worker picks it up, so the answer survives a restart of the control
plane (see ADR-0008).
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
from app.logs import event, log_context
from app.models import Agent, AuditLog, ChannelBinding, ChannelChat, ChannelEvent, User
from app.services import budget
from app.services import runs as run_service
from app.services.tenants import resolve_tenant_slug

logger = logging.getLogger(__name__)

UNBOUND_REPLY = (
    "这个会话还没有绑定平台 Agent。\n"
    "请在控制台的「渠道」里把本会话绑定到一个已发布的 Agent，之后我就在这里回答。"
)

AGENT_UNAVAILABLE_REPLY = "绑定的 Agent 已经不可用（可能已归档或没有发布），请在控制台重新绑定。"

BUDGET_REFUSED_REPLY = "这条消息没有被执行：{reason}"

BLOCKED_BY_CONFIRMATION_REPLY = (
    "上一个操作还在等你确认（见上面的确认卡片，超时未点击会自动拒绝）。"
    "这条消息会在它结束后再处理。"
)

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
) -> dict[str, Any]:
    """Route one inbound message to a run.

    The adapter put the message in the platform; this is where the tenant
    rules apply. The conversation itself is **not** run here: the run is
    queued, and a worker picks it up. That is what makes the answer
    survive a restart of the control plane.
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
        event(
            logger,
            "channel.unbound",
            channel=message.channel,
            chat_id=message.chat_id,
            user_id=message.user_id,
        )
        return {"status": "unbound", "chat_id": message.chat_id, "replied": delivered}

    agent = await session.get(Agent, binding.agent_id)
    if agent is None or agent.status != "published" or not agent.deerflow_agent_name:
        delivered = await _safe_reply(adapter, message, AGENT_UNAVAILABLE_REPLY)
        return {"status": "agent_unavailable", "replied": delivered}

    identity = await _run_identity(session, binding=binding, agent=agent)
    tenant = await resolve_tenant_slug(session, binding.tenant_id)
    with log_context(tenant=tenant):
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

    context = {
        "channel": message.channel,
        "event_id": message.event_id,
        "message_id": message.message_id,
        "chat_id": message.chat_id,
        "chat_type": message.chat_type,
        "user_id": message.user_id,
        "text": message.text,
        "binding_id": str(binding.id),
    }
    agent_name = agent.name
    # A conversation whose last run is paused on a confirmation must not get a
    # second gateway run: the gateway would start it and drop the pause. The
    # message is queued behind that run instead and says so.
    blocker = await run_service.blocking_run(session, tenant_id=binding.tenant_id, thread_id=binding.thread_id)
    try:
        run = await run_service.submit(
            session,
            tenant_id=binding.tenant_id,
            agent=agent,
            deerflow_user_id=identity,
            message=message.text,
            thread_id=binding.thread_id,
            trace_id=trace_id,
            channel_context=context,
            after_run_id=blocker.id if blocker is not None else None,
        )
    except budget.BudgetError as exc:
        # The run was refused before it was queued. Say who refused and why in
        # the chat, so the person is not left waiting for an answer that will
        # never come.
        delivered = await _safe_reply(adapter, message, BUDGET_REFUSED_REPLY.format(reason=exc))
        event(
            logger,
            "channel.budget_refused",
            level=logging.WARNING,
            channel=message.channel,
            chat_id=message.chat_id,
            agent=agent_name,
            reason=str(exc),
        )
        return {"status": "budget_refused", "reason": str(exc), "replied": delivered}
    binding.last_seen_at = datetime.now(UTC)
    await session.commit()

    logger.info(
        "channel %s: chat %s queued a run (%s) for agent %s",
        message.channel,
        message.chat_id,
        run.id,
        agent.name,
    )
    event(
        logger,
        "channel.queued",
        channel=message.channel,
        chat_id=message.chat_id,
        user_id=message.user_id,
        run=str(run.id),
        agent=agent.name,
    )
    if blocker is not None:
        await _safe_reply(adapter, message, BLOCKED_BY_CONFIRMATION_REPLY)
        event(
            logger,
            "channel.queued_behind_pause",
            channel=message.channel,
            chat_id=message.chat_id,
            run=str(run.id),
            after_run=str(blocker.id),
        )
        return {"status": "queued", "run_id": str(run.id), "agent": agent.name, "after_run_id": str(blocker.id)}
    return {"status": "queued", "run_id": str(run.id), "agent": agent.name}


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


async def update_binding_thread(
    session: AsyncSession,
    binding_id: str,
    thread_id: str,
) -> None:
    """Remember the thread of a conversation.

    The worker calls this after a run: the next message of the same chat
    continues in the same DeerFlow thread.
    """
    try:
        parsed = uuid.UUID(binding_id)
    except ValueError:
        return
    binding = await session.get(ChannelBinding, parsed)
    if binding is None:
        return
    binding.thread_id = thread_id
    await session.commit()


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
