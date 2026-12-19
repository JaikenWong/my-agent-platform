"""The worker that runs the queued agent runs.

The request writes a run and returns; this worker claims it, runs it
against DeerFlow, writes the outcome back, and -- when the run came from
a channel -- sends the answer back to the conversation.

The worker is deliberately boring: one loop, one claim at a time, no
in-memory queue. Everything that matters lives in the database, so a
restarted worker picks up where the old one stopped.

A run is *submitted* to DeerFlow and then *followed*, instead of one blocking
call, because the agent may stop on purpose to ask a person (the Feishu tool
confirmation). Three outcomes of the following:

* finished -> usage is settled, the run succeeds, the answer is delivered;
* paused   -> the run is parked (``paused``: no lease, reservation held, no
  usage written) and the worker is free; a click or the timeout turns it back
  into a queued run that carries the resume command;
* failed   -> as before.

A claimed run that carries a ``resume_command`` continues the same DeerFlow
thread; it does not start a new conversation.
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
from app.services import budget, native
from app.services import confirmations as confirm_service
from app.services import runs as run_service
from app.services.channels import update_binding_thread
from app.services.conversation import (
    ConversationError,
    collect_outcome,
    ensure_thread,
    submit_message,
    submit_resume,
    wait_for_run,
)
from app.services.tenants import resolve_tenant_slug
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
    poll_interval: float | None = None,
) -> None:
    """Take one claimed run as far as it goes: to its end, or to a pause."""
    factory = client_factory or _default_client
    client = factory(run.deerflow_user_id)
    client.trace_id = run.trace_id
    poll = poll_interval if poll_interval is not None else settings.deerflow_poll_interval_seconds

    tenant = await resolve_tenant_slug(session, run.tenant_id)
    reply: str | None = None
    paused = False
    try:
        with log_context(
            trace_id=run.trace_id,
            tenant=tenant,
            agent=run.agent_name,
            run_id=str(run.id),
        ):
            resuming = run.resume_command is not None
            event(
                logger,
                "run.started",
                run=str(run.id),
                agent=run.agent_name,
                lease_owner=run.lease_owner,
                resumed=resuming,
            )
            await run_service.append_event(
                session, run, run_service.EVENT_STARTED, lease_owner=run.lease_owner, resumed=resuming
            )
            budget_key = budget.run_key(run.id)
            thread_id = run.thread_id
            try:
                if resuming:
                    gateway_run_id = await _resume(session, client, run, budget_key=budget_key)
                else:
                    await budget.begin_dispatch(
                        session,
                        tenant_id=run.tenant_id,
                        key=budget_key,
                        thread_id=run.thread_id,
                    )
                    thread_id = await _start(session, client, run)
                    gateway_run_id = run.deerflow_run_id
                observation = await wait_for_run(
                    client,
                    thread_id=thread_id,
                    run_id=str(gateway_run_id),
                    poll_interval=poll,
                    timeout=settings.deerflow_run_timeout_seconds,
                )
                if observation.state == "paused":
                    await _park(session, run, observation, thread_id=thread_id, gateway_run_id=str(gateway_run_id))
                    paused = True
                    return
                outcome = await collect_outcome(client, thread_id=thread_id)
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

    if paused:
        return
    if run.channel_context:
        await deliver_to_channel(run, reply, adapter=adapter)


async def _start(session: AsyncSession, client: DeerFlowClient, run: PlatformRun) -> str:
    """First dispatch of a run: thread, then a run that is not waited for."""
    had_thread = bool(run.thread_id)
    thread_id = await ensure_thread(client, agent_name=run.agent_name, thread_id=run.thread_id)
    # Known from here on: the confirmation check resolves the run by it and the
    # next message of the chat is held behind this run while it is paused.
    await run_service.set_thread(session, run, thread_id=thread_id)
    binding_id = (run.channel_context or {}).get("binding_id")
    if binding_id and not had_thread:
        await update_binding_thread(session, str(binding_id), thread_id)
    gateway_run_id = await submit_message(client, agent_name=run.agent_name, message=run.message, thread_id=thread_id)
    await run_service.set_gateway_run(session, run, deerflow_run_id=gateway_run_id)
    return thread_id


async def _resume(session: AsyncSession, client: DeerFlowClient, run: PlatformRun, *, budget_key: str) -> str:
    """Continue a paused run on its own thread with the decision the person made.

    The reservation is the one the run took at submit time (held through the
    pause), and the usage baseline is the one of the first dispatch: nothing
    is reserved or measured again here.
    """
    command = run.resume_command or {}
    resume = command.get("resume")
    if not run.thread_id or not isinstance(resume, dict) or not resume:
        raise ConversationError(
            "the run was queued to resume but carries no resume command or thread", thread_id=run.thread_id
        )
    await budget.unhold(session, tenant_id=run.tenant_id, key=budget_key)
    gateway_run_id = await submit_resume(client, agent_name=run.agent_name, thread_id=run.thread_id, resume=resume)
    # The approvals are spent the moment the gateway has them.
    await confirm_service.mark_handed_off(session, run_id=run.id, interrupt_ids=list(resume))
    run.resume_command = None
    await run_service.set_gateway_run(session, run, deerflow_run_id=gateway_run_id)
    return gateway_run_id


async def _park(
    session: AsyncSession,
    run: PlatformRun,
    observation,
    *,
    thread_id: str,
    gateway_run_id: str,
) -> None:
    """The agent stopped to ask a person: park the run and free the worker."""
    matched, unknown = await confirm_service.bind_interrupts(session, run=run, interrupts=observation.interrupts)
    if unknown or not matched:
        kinds = sorted({str(item.value.get("kind") or "unknown") for item in observation.interrupts}) or ["none"]
        raise ConversationError(
            "the agent paused on an interrupt the platform cannot answer "
            f"(kind: {', '.join(kinds)}); only platform tool confirmations are resumed here",
            thread_id=thread_id,
        )
    await run_service.mark_paused(
        session,
        run,
        deerflow_run_id=gateway_run_id,
        confirmations=matched,
        reason="waiting for the user's confirmation of a tool call",
    )
    event(
        logger,
        "run.paused",
        run=str(run.id),
        agent=run.agent_name,
        thread_id=thread_id,
        confirmations=matched,
    )
    # The click (or the timeout) may already have happened while the worker was
    # still reading the pause; then the run goes straight back to the queue.
    await confirm_service.resume_run_if_decided(session, run.id)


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


async def sweep_loop(session_factory, *, interval: float | None = None) -> None:
    """Time out overdue confirmations and over-long pauses, on a short cadence.

    Separate from the workers on purpose: a worker is busy for as long as its
    run takes, and a 30-second confirmation must not wait for that. Every
    replica runs one; the writes are conditional, so doing it twice is safe.
    """
    wait = interval if interval is not None else settings.confirmation_sweep_interval_seconds
    while True:
        try:
            async with session_factory() as session:
                handled = await confirm_service.sweep(session)
                await native.sweep(session)
                if handled:
                    logger.info("the confirmation sweep handled %d item(s)", handled)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the sweep must outlive one bad pass
            logger.exception("the confirmation sweep hit an error")
        await asyncio.sleep(wait)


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
