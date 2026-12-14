"""Channel management API and the Feishu callback.

The callback is the only endpoint in the platform that is called from
outside and does not carry a session: the provider authenticates itself
with the signature and the Verification Token instead.
"""

from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.channels.base import (
    CardAction,
    ChannelAuthError,
    ChannelError,
    ChannelNotConfigured,
    Handshake,
    InboundMessage,
)
from app.channels.registry import build_channel, channel_status
from app.db import get_session
from app.models import Agent, ChannelBinding, ChannelChat, User
from app.schemas import (
    ChannelBindingCreate,
    ChannelBindingRecord,
    ChannelBindingUpdate,
    ChannelChatRecord,
    ChannelStatusRecord,
)
from app.security import PlatformPrincipal, require_permission
from app.services.channels import claim_event, handle_inbound
from app.services import confirmations as confirm_service
from app.services.tenants import resolve_tenant_id

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/platform/v1", tags=["channels"])


# --- the callback ---------------------------------------------------------


@router.post("/channels/feishu/events")
async def feishu_events(request: Request, background: BackgroundTasks) -> dict[str, object]:
    """The Feishu event callback.

    The provider retries a callback it did not get an answer for, so the
    answer comes fast: the event is claimed, the work happens in the
    background and a duplicate event is dropped.
    """
    body = await request.body()

    try:
        adapter = build_channel("feishu")
    except ChannelNotConfigured as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc

    try:
        result = await adapter.verify(body, request.headers)
    except ChannelAuthError as exc:
        logger.warning("the Feishu callback was refused: %s", exc)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    except ChannelError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    if isinstance(result, Handshake):
        # The console registers the callback URL with this answer.
        return {"challenge": result.challenge}
    if result is None:
        # An event the platform does not answer to (a file, a reaction).
        return {"ok": True}

    if isinstance(result, CardAction):
        # Card clicks must answer with a toast payload Feishu understands.
        from app.db import SessionFactory

        async with SessionFactory() as session:
            claimed = await claim_event(session, channel=result.channel, event_id=result.event_id)
            if not claimed:
                return {
                    "toast": {
                        "type": "info",
                        "content": "该确认已处理",
                    }
                }
            try:
                adapter = build_channel(result.channel)
            except ChannelNotConfigured:
                adapter = None
            outcome = await confirm_service.decide_from_card(
                session,
                confirmation_id=result.confirmation_id,
                decision=result.decision,
                action_token=result.action_token,
                operator_user_id=result.user_id,
                adapter=adapter,
            )
        return {
            "toast": {
                "type": str(outcome.get("toast_type") or "info"),
                "content": str(outcome.get("toast") or "已处理"),
            }
        }

    trace_id = getattr(request.state, "trace_id", None)
    from app.db import SessionFactory

    async with SessionFactory() as session:
        claimed = await claim_event(session, channel=result.channel, event_id=result.event_id)
    if not claimed:
        logger.info("the Feishu event %s was already handled", result.event_id)
        return {"ok": True, "duplicate": True}

    background.add_task(_process, result, trace_id)
    return {"ok": True}


async def _process(message: InboundMessage, trace_id: str | None) -> None:
    """Run the conversation of one inbound message."""
    from app.db import SessionFactory

    try:
        adapter = build_channel(message.channel)
    except ChannelNotConfigured:
        logger.warning("the channel %s is not configured", message.channel)
        return

    async with SessionFactory() as session:
        try:
            await handle_inbound(session, adapter, message, trace_id=trace_id)
        except Exception:  # noqa: BLE001 - the background task must not crash
            logger.exception("the channel conversation failed")
            await session.rollback()
            try:
                await adapter.reply(message, "平台这边出了点问题，这次没有跑完。")
            except Exception:  # noqa: BLE001 - the delivery may fail too
                logger.warning("channel %s: the failure notice was not delivered", message.channel)


# --- the management API ----------------------------------------------------


@router.get("/channels", response_model=list[ChannelStatusRecord])
async def list_channels(
    principal: PlatformPrincipal = Depends(require_permission("channels:read")),
) -> list[ChannelStatusRecord]:
    """Report which channels this deployment can talk to."""
    return [ChannelStatusRecord(**item) for item in channel_status()]


@router.get("/channels/chats", response_model=list[ChannelChatRecord])
async def list_chats(
    principal: PlatformPrincipal = Depends(require_permission("channels:read")),
    session: AsyncSession = Depends(get_session),
) -> list[ChannelChatRecord]:
    """The chats the platform has seen, newest first."""
    chats = list(
        await session.scalars(select(ChannelChat).order_by(ChannelChat.last_seen_at.desc()).limit(100))
    )
    bound = {
        (row.channel, row.chat_id)
        for row in await session.scalars(select(ChannelBinding))
    }
    return [
        ChannelChatRecord(
            channel=chat.channel,
            chat_id=chat.chat_id,
            chat_type=chat.chat_type,
            last_user_id=chat.last_user_id,
            last_text=chat.last_text,
            last_seen_at=chat.last_seen_at.isoformat() if chat.last_seen_at else None,
            bound=(chat.channel, chat.chat_id) in bound,
        )
        for chat in chats
    ]


@router.get("/channels/bindings", response_model=list[ChannelBindingRecord])
async def list_bindings(
    principal: PlatformPrincipal = Depends(require_permission("channels:read")),
    session: AsyncSession = Depends(get_session),
) -> list[ChannelBindingRecord]:
    """The bindings of the tenant."""
    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    rows = list(
        await session.scalars(
            select(ChannelBinding)
            .where(ChannelBinding.tenant_id == tenant_id)
            .order_by(ChannelBinding.created_at.desc())
        )
    )
    agents = {
        agent.id: agent
        for agent in await session.scalars(select(Agent).where(Agent.tenant_id == tenant_id))
    }
    return [_binding_record(row, agents.get(row.agent_id)) for row in rows]


@router.post("/channels/bindings", response_model=ChannelBindingRecord, status_code=status.HTTP_201_CREATED)
async def create_binding(
    body: ChannelBindingCreate,
    principal: PlatformPrincipal = Depends(require_permission("channels:write")),
    session: AsyncSession = Depends(get_session),
) -> ChannelBindingRecord:
    """Bind a chat to an agent of the tenant."""
    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)

    agent = await session.scalar(
        select(Agent).where(Agent.tenant_id == tenant_id, Agent.name == body.agent)
    )
    if agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"agent {body.agent!r} not found")
    if agent.status != "published" or not agent.deerflow_agent_name:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"agent {body.agent!r} is not published; publish it before binding a channel",
        )

    for row in await session.scalars(
        select(ChannelBinding).where(
            ChannelBinding.channel == body.channel,
            ChannelBinding.chat_id == body.chat_id,
        )
    ):
        if row.tenant_id != tenant_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="this chat already belongs to another tenant",
            )
        if row.external_user_id == body.external_user_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="this chat is already bound to the same target",
            )

    owner = await session.scalar(
        select(User).where(User.tenant_id == tenant_id, User.external_subject == principal.user_id)
    )

    binding = ChannelBinding(
        tenant_id=tenant_id,
        owner_user_id=owner.id if owner else None,
        channel=body.channel,
        chat_id=body.chat_id,
        external_user_id=body.external_user_id,
        agent_id=agent.id,
    )
    session.add(binding)
    await session.commit()
    await session.refresh(binding)
    return _binding_record(binding, agent)


@router.patch("/channels/bindings/{binding_id}", response_model=ChannelBindingRecord)
async def update_binding(
    binding_id: uuid.UUID,
    body: ChannelBindingUpdate,
    principal: PlatformPrincipal = Depends(require_permission("channels:write")),
    session: AsyncSession = Depends(get_session),
) -> ChannelBindingRecord:
    """Switch a binding on or off."""
    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    binding = await session.get(ChannelBinding, binding_id)
    if binding is None or binding.tenant_id != tenant_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="binding not found")

    binding.enabled = body.enabled
    await session.commit()
    await session.refresh(binding)

    agent = await session.get(Agent, binding.agent_id)
    return _binding_record(binding, agent)


@router.delete("/channels/bindings/{binding_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_binding(
    binding_id: uuid.UUID,
    principal: PlatformPrincipal = Depends(require_permission("channels:write")),
    session: AsyncSession = Depends(get_session),
) -> None:
    """Remove a binding."""
    tenant_id = await resolve_tenant_id(session, principal.tenant_slug)
    binding = await session.get(ChannelBinding, binding_id)
    if binding is None or binding.tenant_id != tenant_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="binding not found")

    await session.delete(binding)
    await session.commit()


def _binding_record(binding: ChannelBinding, agent: Agent | None) -> ChannelBindingRecord:
    return ChannelBindingRecord(
        id=str(binding.id),
        channel=binding.channel,
        chat_id=binding.chat_id,
        external_user_id=binding.external_user_id,
        agent=agent.name if agent else "",
        agent_id=str(binding.agent_id),
        owner_user_id=str(binding.owner_user_id) if binding.owner_user_id else None,
        thread_id=binding.thread_id,
        enabled=binding.enabled,
        last_seen_at=binding.last_seen_at.isoformat() if binding.last_seen_at else None,
        created_at=binding.created_at.isoformat() if binding.created_at else "",
        updated_at=binding.updated_at.isoformat() if binding.updated_at else "",
    )
