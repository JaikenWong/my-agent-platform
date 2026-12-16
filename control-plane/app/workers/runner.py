"""The worker that runs the queued agent runs.

The request writes a run and returns; this worker claims it, runs it
against DeerFlow, writes the outcome back, and -- when the run came from
a channel -- sends the answer back to the conversation.

The worker is deliberately boring: one loop, one claim at a time, no
in-memory queue. Everything that matters lives in the database, so a
restarted worker picks up where the old one stopped.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from collections.abc import Callable

from sqlalchemy.ext.asyncio import AsyncSession

from app.channels.base import ChannelAdapter, ChannelNotConfigured, InboundMessage
from app.channels.registry import build_channel
from app.config import settings
from app.deerflow.client import DeerFlowClient
from app.logs import event, log_context
from app.models import PlatformRun
from app.services import budget
from app.services import runs as run_service
from app.services.channels import update_binding_thread
from app.services.tenants import resolve_tenant_slug
from app.services.conversation import ConversationError, run_conversation
from app.services.tracing import collect_run_trace

logger = logging.getLogger(__name__)

# How often the worker looks for a run whose lease expired.
REAP_EVERY = 30


def worker_identity() -> str:
    """A name that says which worker holds a lease."""
    return f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"


def _default_client(deerflow_user_id: str) -> DeerFlowClient:
    token = os.environ.get("DEER_FLOW_INTERNAL_AUTH_TOKEN", "")
    return DeerFlowClient.for_owner(
        settings.deerflow_base_url,
        internal_token=token,
        owner_user_id=deerflow_user_id,
        timeout=settings.deerflow_timeout_seconds,
        run_timeout=settings.deerflow_run_timeout_seconds,
        service_email=settings.deerflow_service_email,
        service_password=settings.deerflow_service_password,
    )


async def execute_run(
    session: AsyncSession,
    run: PlatformRun,
    *,
    client_factory: Callable[[str], DeerFlowClient] | None = None,
    adapter: ChannelAdapter | None = None,
) -> None:
    """Run one claimed run to completion and write the outcome back."""
    factory = client_factory or _default_client
    client = factory(run.deerflow_user_id)
    client.trace_id = run.trace_id

    tenant = await resolve_tenant_slug(session, run.tenant_id)
    try:
        with log_context(
            trace_id=run.trace_id,
            tenant=tenant,
            agent=run.agent_name,
            run_id=str(run.id),
        ):
            event(logger, "run.started", run=str(run.id), agent=run.agent_name, lease_owner=run.lease_owner)
            await run_service.append_event(
                session, run, run_service.EVENT_STARTED, lease_owner=run.lease_owner
            )
            budget_key = budget.run_key(run.id)
            await budget.begin_dispatch(
                session,
                tenant_id=run.tenant_id,
                key=budget_key,
                thread_id=run.thread_id,
            )
            try:
                outcome = await run_conversation(
                    client,
                    agent_name=run.agent_name,
                    message=run.message,
                    thread_id=run.thread_id,
                )
            except ConversationError as exc:
                logger.warning("run %s failed: %s", run.id, exc)
                event(logger, "run.failed", run=str(run.id), error=str(exc), level=logging.WARNING)
                # Settled in the transaction that marks the run failed: an
                # undispatched failure returns the cap, a dispatched one is
                # charged what it used (or the whole cap when unreadable).
                await budget.settle_conversation(
                    session,
                    client=client,
                    tenant_id=run.tenant_id,
                    agent_id=run.agent_id,
                    key=budget_key,
                    thread_id=exc.thread_id or run.thread_id,
                    dispatched=exc.dispatched,
                    failed=True,
                    reason=str(exc)[:500],
                )
                await run_service.mark_failed(session, run, error=str(exc))
                return

            thread_id = outcome.get("thread_id")
            await budget.settle_conversation(
                session,
                client=client,
                tenant_id=run.tenant_id,
                agent_id=run.agent_id,
                key=budget_key,
                thread_id=thread_id,
            )
            await session.commit()
            if run.trace_id:
                await collect_run_trace(
                    session,
                    client,
                    trace_id=run.trace_id,
                    tenant_id=run.tenant_id,
                    agent_id=run.agent_id,
                    agent_name=run.agent_name,
                    thread_id=thread_id,
                )
                await session.commit()

            reply = outcome.get("reply")
            await run_service.mark_succeeded(session, run, reply=reply, thread_id=thread_id)
            event(
                logger,
                "run.succeeded",
                run=str(run.id),
                thread_id=thread_id,
                reply_chars=len(reply or ""),
            )

            # The next message of the same chat continues in the same thread.
            context = run.channel_context or {}
            binding_id = context.get("binding_id")
            if binding_id and thread_id:
                await update_binding_thread(session, str(binding_id), thread_id)
    finally:
        await client.aclose()

    if run.channel_context:
        await deliver_to_channel(run, reply, adapter=adapter)


async def deliver_to_channel(
    run: PlatformRun,
    reply: str | None,
    *,
    adapter: ChannelAdapter | None = None,
) -> bool:
    """Send the answer back to the conversation the run came from."""
    context = run.channel_context or {}
    channel = context.get("channel")
    if not channel:
        return False

    if adapter is None:
        try:
            adapter = build_channel(channel)
        except ChannelNotConfigured:
            logger.warning("the channel %s is not configured; the answer stays in the run", channel)
            return False

    message = InboundMessage(
        channel=channel,
        event_id=str(context.get("event_id") or ""),
        message_id=str(context.get("message_id") or ""),
        chat_id=str(context.get("chat_id") or ""),
        chat_type=str(context.get("chat_type") or ""),
        user_id=str(context.get("user_id") or ""),
        text=str(context.get("text") or ""),
    )
    try:
        await adapter.reply(message, reply or "（这次运行没有产出内容）")
        return True
    except Exception:  # noqa: BLE001 - a failed delivery must not lose the run
        logger.warning("the channel %s did not take the answer of run %s", channel, run.id, exc_info=True)
        return False


async def worker_loop(
    session_factory,
    *,
    owner: str | None = None,
    poll_interval: float | None = None,
    lease_seconds: int | None = None,
) -> None:
    """Claim runs and execute them until the task is cancelled."""
    name = owner or worker_identity()
    poll = poll_interval if poll_interval is not None else settings.run_poll_interval_seconds
    lease = lease_seconds if lease_seconds is not None else settings.run_lease_seconds
    logger.info("the run worker %s started", name)

    idle = 0
    while True:
        try:
            async with session_factory() as session:
                run = await run_service.claim_next(session, owner=name, lease_seconds=lease)
                if run is not None:
                    await execute_run(session, run)
                    idle = 0
                    continue

                idle += 1
                if idle % REAP_EVERY == 0:
                    reaped = await run_service.reap_expired(session)
                    if reaped:
                        logger.warning("%d run(s) were interrupted because their lease expired", reaped)
                    healed = await budget.reap(session)
                    if healed:
                        logger.warning("%d budget reservation(s) outlived their run and were settled", healed)
                await asyncio.sleep(poll)
        except asyncio.CancelledError:
            logger.info("the run worker %s stopped", name)
            raise
        except Exception:  # noqa: BLE001 - the worker must survive one bad run
            logger.exception("the run worker hit an error")
            await asyncio.sleep(poll)
