"""Tool confirmation: the middleware asks, a Feishu card answers.

The gateway middleware asks this service whether a tool may proceed. When
the agent's policy says the tool needs a click there are two ways to hold it:

* **path B, ``resume`` (default)**: the middleware ``interrupt()``s the
  DeerFlow run. The platform run goes ``paused`` (no lease, budget reserved),
  the card is sent, and the click -- or the timeout, which counts as a
  rejection -- becomes the ``resume_command`` of the *same* run
  (``paused -> queued``); the next worker continues the same thread and
  checkpoint, so nothing before the pause is redone.
* **path A, ``refuse``**: the run does not pause. The tool is refused, the
  card is sent, and a follow-up turn is queued after the click. This stays
  as the fallback: per agent (``confirmation.mode``), globally
  (``PLATFORM_CONFIRMATION_DEFAULT_MODE``), and automatically for a
  middleware that cannot interrupt.

Either way an approval is locked to the args digest and spent once, only the
original speaker may click, and a card that cannot be delivered means the
tool is denied (nobody could ever approve it).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.channels.base import ChannelAdapter, InboundMessage
from app.config import settings
from app.logs import event
from app.models import Agent, AgentVersion, AuditLog, PendingConfirmation, PlatformRun
from app.schemas import (
    AgentDefinition,
    ConfirmationCheckResponse,
    ConfirmationConfig,
    ConfirmationPolicy,
)
from app.services import budget
from app.services import runs as run_service

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 30
DEFAULT_PROMPT = "Agent 请求执行需要你确认的工具。批准后将用锁定的参数再跑一轮；超时或拒绝则不会执行。"
DEFAULT_PROMPT_RESUME = "Agent 暂停在一个需要你确认的工具调用上。批准后将用锁定的参数继续执行；拒绝或超时则不会执行。"

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_EXPIRED = "expired"
STATUS_CONSUMED = "consumed"
STATUS_SEND_FAILED = "send_failed"

MODE_RESUME = "resume"
MODE_REFUSE = "refuse"
CAPABILITY_INTERRUPT = "interrupt"
# The ``kind`` of the payload the middleware hands to ``interrupt()``.
INTERRUPT_KIND = "platform_confirm"
DECISION_KIND = "platform_confirm_decision"

RESUME_RESUMED = "resumed"
RESUME_WAITING = "waiting"
RESUME_GONE = "gone"

MAX_CARD_ERROR_CHARS = 500


def args_digest(args: Any) -> str:
    """Stable short digest of tool arguments (same idea as audit middleware)."""
    try:
        payload = json.dumps(args, sort_keys=True, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        payload = repr(args)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def policy_matches(policy: ConfirmationPolicy | None, tool_name: str) -> bool:
    """Whether *tool_name* is covered by the agent's confirmation policy."""
    if policy is None:
        return False
    if tool_name in (policy.tools or []):
        return True
    for prefix in policy.tool_prefixes or []:
        if prefix and tool_name.startswith(prefix):
            return True
    return False


def _parse_policy(definition: dict[str, Any] | AgentDefinition | None) -> ConfirmationPolicy | None:
    if definition is None:
        return None
    if isinstance(definition, AgentDefinition):
        return definition.confirmation
    raw = definition.get("confirmation") if isinstance(definition, dict) else None
    if not raw:
        return None
    try:
        return ConfirmationPolicy.model_validate(raw)
    except Exception:  # noqa: BLE001 - a bad policy must not crash a run
        logger.warning("agent confirmation policy is invalid", exc_info=True)
        return None


async def expire_stale(session: AsyncSession, *, now: datetime | None = None) -> int:
    """Time out the overdue pending rows. Returns how many flipped.

    A path A row only changes status. A path B row is a paused run waiting
    for this answer, so a timeout is a **rejection that is delivered**: the
    row is written ``expired`` and the run is resumed with a reject decision,
    which lets the agent tell the user nothing was executed.
    """
    moment = now or datetime.now(UTC)
    rows = list(
        await session.scalars(
            select(PendingConfirmation).where(
                PendingConfirmation.status == STATUS_PENDING,
                PendingConfirmation.expires_at <= moment,
            )
        )
    )
    flipped = 0
    resumable: list[uuid.UUID] = []
    for row in rows:
        if getattr(row, "mode", MODE_REFUSE) == MODE_RESUME:
            if await _decide_row(session, row, STATUS_EXPIRED, by="timeout", now=moment):
                flipped += 1
                if row.run_id is not None:
                    resumable.append(row.run_id)
            continue
        row.status = STATUS_EXPIRED
        row.decided_at = moment
        flipped += 1
    if any(getattr(row, "mode", MODE_REFUSE) != MODE_RESUME for row in rows):
        await session.commit()
    for run_id in dict.fromkeys(resumable):
        outcome = await resume_run_if_decided(session, run_id)
        logger.info("confirmation timeout for run %s: %s", run_id, outcome)
    return flipped


def effective_mode(policy: ConfirmationPolicy | None, *, capabilities: list[str], tool_call_id: str | None) -> str:
    """Which path holds this call.

    Path B needs a middleware that can interrupt (it says so in
    ``capabilities``) and the model's tool call id (the idempotency key of
    the replay). Anything else is held the path A way, never dropped.
    """
    wanted = (policy.mode if policy is not None and policy.mode else None) or settings.confirmation_default_mode
    if wanted == MODE_RESUME and CAPABILITY_INTERRUPT in capabilities and tool_call_id:
        return MODE_RESUME
    return MODE_REFUSE


async def check_tool_call(
    session: AsyncSession,
    *,
    user_id: str,
    tool: str,
    args: dict[str, Any],
    trace_id: str | None = None,
    thread_id: str | None = None,
    tool_call_id: str | None = None,
    capabilities: list[str] | None = None,
    adapter: ChannelAdapter | None = None,
) -> ConfirmationCheckResponse:
    """Decide allow / interrupt / await / deny for one tool call from the gateway.

    Path B calls this again when the paused run is resumed (the node replays),
    so for the same ``(run, tool_call_id)`` the answer is derived from the row
    that already exists and nothing is sent twice.
    """
    await expire_stale(session)
    digest = args_digest(args)

    run = await _resolve_run(session, user_id=user_id, trace_id=trace_id, thread_id=thread_id)
    if run is None or not run.channel_context:
        # Console / non-channel runs have no Feishu card target — do not block.
        return ConfirmationCheckResponse(action="allow", args_digest=digest)

    agent = await session.get(Agent, run.agent_id)
    if agent is None:
        return ConfirmationCheckResponse(action="allow", args_digest=digest)

    policy = _parse_policy(agent.definition if isinstance(agent.definition, dict) else None)
    if not policy_matches(policy, tool):
        return ConfirmationCheckResponse(action="allow", args_digest=digest)

    if effective_mode(policy, capabilities=capabilities or [], tool_call_id=tool_call_id) == MODE_RESUME:
        return await _check_resumable(
            session,
            run=run,
            agent=agent,
            policy=policy,
            user_id=user_id,
            tool=tool,
            args=args,
            digest=digest,
            tool_call_id=str(tool_call_id),
            thread_id=thread_id,
            adapter=adapter,
        )

    # An unused approval with the same locked digest lets this call through once.
    approved = await _find_reusable_approval(
        session,
        agent_id=agent.id,
        tool_name=tool,
        digest=digest,
        external_user_id=str((run.channel_context or {}).get("user_id") or ""),
    )
    if approved is not None:
        approved.status = STATUS_CONSUMED
        approved.decided_at = datetime.now(UTC)
        await session.commit()
        event(
            logger,
            "confirmation.consumed",
            confirmation=str(approved.id),
            tool=tool,
            run=str(run.id),
        )
        return ConfirmationCheckResponse(
            action="allow",
            confirmation_id=str(approved.id),
            args_digest=digest,
            message="confirmation consumed; tool may proceed",
        )

    context = run.channel_context or {}
    external_user_id = str(context.get("user_id") or "")
    if not external_user_id:
        return ConfirmationCheckResponse(
            action="deny",
            args_digest=digest,
            message="confirmation required but the channel user is unknown; the tool was refused",
        )

    timeout = int(policy.timeout_seconds if policy and policy.timeout_seconds else DEFAULT_TIMEOUT_SECONDS)
    prompt = (policy.prompt if policy and policy.prompt else DEFAULT_PROMPT).strip()
    now = datetime.now(UTC)
    binding_id = _as_uuid(context.get("binding_id"))
    pending = PendingConfirmation(
        tenant_id=run.tenant_id,
        agent_id=agent.id,
        agent_name=agent.name,
        run_id=run.id,
        binding_id=binding_id,
        thread_id=run.thread_id or thread_id,
        deerflow_user_id=user_id,
        external_user_id=external_user_id,
        channel=str(context.get("channel") or "feishu"),
        chat_id=str(context.get("chat_id") or ""),
        source_message_id=str(context.get("message_id") or ""),
        tool_name=tool,
        tool_args=args if isinstance(args, dict) else {"value": args},
        args_digest=digest,
        action_token=secrets.token_urlsafe(24),
        status=STATUS_PENDING,
        prompt=prompt,
        expires_at=now + timedelta(seconds=timeout),
    )
    session.add(pending)
    await session.commit()
    await session.refresh(pending)

    delivery = await _send_confirm_card(adapter, pending=pending, timeout_seconds=timeout)
    if not delivery.ok:
        return await _deny_undeliverable(session, pending=pending, tool=tool, run=run, reason=delivery.error)
    if delivery.card_id:
        pending.card_message_id = delivery.card_id
        await session.commit()

    await _audit(
        session,
        tenant_id=run.tenant_id,
        action="confirmation.requested",
        resource_id=str(pending.id),
        detail={"tool": tool, "args_digest": digest, "run_id": str(run.id)},
    )

    event(
        logger,
        "confirmation.requested",
        confirmation=str(pending.id),
        tool=tool,
        run=str(run.id),
        expires_at=pending.expires_at.isoformat(),
    )

    wait_message = (
        f"Tool {tool!r} requires user confirmation in Feishu. "
        f"A card was sent; wait for approve/reject (timeout {timeout}s). "
        f"Do not retry with different arguments. confirmation_id={pending.id} digest={digest}."
    )
    return ConfirmationCheckResponse(
        action="await_confirmation",
        confirmation_id=str(pending.id),
        args_digest=digest,
        message=wait_message,
    )


async def _check_resumable(
    session: AsyncSession,
    *,
    run: PlatformRun,
    agent: Agent,
    policy: ConfirmationPolicy | None,
    user_id: str,
    tool: str,
    args: dict[str, Any],
    digest: str,
    tool_call_id: str,
    thread_id: str | None,
    adapter: ChannelAdapter | None,
) -> ConfirmationCheckResponse:
    """Path B: open (or find) the confirmation of this tool call and ask for an interrupt."""
    existing = await _find_call(session, run_id=run.id, tool_call_id=tool_call_id)
    if existing is not None:
        return _replay_verdict(existing, digest=digest, tool=tool)

    context = run.channel_context or {}
    external_user_id = str(context.get("user_id") or "")
    if not external_user_id:
        return ConfirmationCheckResponse(
            action="deny",
            args_digest=digest,
            message="confirmation required but the channel user is unknown; the tool was refused",
        )

    timeout = int(policy.timeout_seconds if policy and policy.timeout_seconds else DEFAULT_TIMEOUT_SECONDS)
    prompt = (policy.prompt if policy and policy.prompt else DEFAULT_PROMPT_RESUME).strip()
    now = datetime.now(UTC)
    pending = PendingConfirmation(
        tenant_id=run.tenant_id,
        agent_id=agent.id,
        agent_name=agent.name,
        run_id=run.id,
        binding_id=_as_uuid(context.get("binding_id")),
        thread_id=run.thread_id or thread_id,
        deerflow_user_id=user_id,
        external_user_id=external_user_id,
        channel=str(context.get("channel") or "feishu"),
        chat_id=str(context.get("chat_id") or ""),
        source_message_id=str(context.get("message_id") or ""),
        tool_name=tool,
        tool_args=args if isinstance(args, dict) else {"value": args},
        args_digest=digest,
        action_token=secrets.token_urlsafe(24),
        status=STATUS_PENDING,
        prompt=prompt,
        expires_at=now + timedelta(seconds=timeout),
        mode=MODE_RESUME,
        tool_call_id=tool_call_id,
    )
    session.add(pending)
    try:
        await session.commit()
    except IntegrityError:
        # Two replays of the same call raced (a restarted node): the first one wins,
        # the second answers from its row and sends no second card.
        await session.rollback()
        existing = await _find_call(session, run_id=run.id, tool_call_id=tool_call_id)
        if existing is None:
            raise
        return _replay_verdict(existing, digest=digest, tool=tool)
    await session.refresh(pending)

    delivery = await _send_confirm_card(adapter, pending=pending, timeout_seconds=timeout)
    if not delivery.ok:
        return await _deny_undeliverable(session, pending=pending, tool=tool, run=run, reason=delivery.error)
    if delivery.card_id:
        pending.card_message_id = delivery.card_id
        await session.commit()

    await _audit(
        session,
        tenant_id=run.tenant_id,
        action="confirmation.requested",
        resource_id=str(pending.id),
        detail={"tool": tool, "args_digest": digest, "run_id": str(run.id), "mode": MODE_RESUME},
    )
    event(
        logger,
        "confirmation.requested",
        confirmation=str(pending.id),
        tool=tool,
        run=str(run.id),
        mode=MODE_RESUME,
        expires_at=pending.expires_at.isoformat(),
    )
    return ConfirmationCheckResponse(
        action="interrupt",
        confirmation_id=str(pending.id),
        args_digest=digest,
        expires_at=pending.expires_at.isoformat(),
        message=f"Tool {tool!r} is waiting for the user's confirmation in {pending.channel} (timeout {timeout}s).",
    )


def _replay_verdict(row: PendingConfirmation, *, digest: str, tool: str) -> ConfirmationCheckResponse:
    """The answer for a call that already has a confirmation row.

    A resumed run replays the node, so the check comes again with the same
    tool call id. The row decides: no new card, no new row, and arguments that
    differ from the ones the user was shown are refused outright.
    """
    if row.args_digest != digest:
        return ConfirmationCheckResponse(
            action="deny",
            confirmation_id=str(row.id),
            args_digest=digest,
            message=(
                f"Tool {tool!r} was refused by the platform: its arguments are not the ones the user was "
                f"asked to confirm (confirmed digest {row.args_digest}, now {digest}). Nothing was executed."
            ),
        )
    if row.status == STATUS_SEND_FAILED:
        return ConfirmationCheckResponse(
            action="deny",
            confirmation_id=str(row.id),
            args_digest=digest,
            message=(
                f"Tool {tool!r} was refused by the platform: the confirmation card could not be delivered "
                f"({row.card_error or 'unknown error'}), so the user had no way to approve it. Nothing was executed."
            ),
        )
    return ConfirmationCheckResponse(
        action="interrupt",
        confirmation_id=str(row.id),
        args_digest=digest,
        expires_at=row.expires_at.isoformat() if row.expires_at else None,
        message=f"Tool {tool!r} is waiting for the user's confirmation.",
    )


async def _find_call(session: AsyncSession, *, run_id: uuid.UUID, tool_call_id: str) -> PendingConfirmation | None:
    return await session.scalar(
        select(PendingConfirmation)
        .where(PendingConfirmation.run_id == run_id, PendingConfirmation.tool_call_id == tool_call_id)
        .execution_options(populate_existing=True)
        .limit(1)
    )


async def _decide_row(
    session: AsyncSession,
    row: PendingConfirmation,
    status: str,
    *,
    by: str,
    now: datetime | None = None,
) -> bool:
    """Write a decision once.

    ``WHERE status = 'pending'`` makes the click, the timeout sweep and a
    second replica's sweep compete for one winner; the losers see ``False``
    and leave the row (and the run) alone. Without it a click landing at the
    moment of the timeout could turn an expiry into an approval, or the
    reverse.
    """
    moment = now or datetime.now(UTC)
    result = await session.execute(
        update(PendingConfirmation)
        .where(PendingConfirmation.id == row.id, PendingConfirmation.status == STATUS_PENDING)
        .values(status=status, decided_at=moment, decided_by=by)
        .returning(PendingConfirmation.id)
    )
    won = result.scalar_one_or_none() is not None
    await session.commit()
    if won:
        row.status = status
        row.decided_at = moment
        row.decided_by = by
    else:
        await session.refresh(row)
    return won


async def _pause_rows(session: AsyncSession, run_id: uuid.UUID) -> list[PendingConfirmation]:
    """The confirmations the run is paused on right now (interrupt seen, not yet handed over)."""
    return list(
        await session.scalars(
            select(PendingConfirmation)
            .where(
                PendingConfirmation.run_id == run_id,
                PendingConfirmation.mode == MODE_RESUME,
                PendingConfirmation.interrupt_id.is_not(None),
                PendingConfirmation.handed_off_at.is_(None),
            )
            .order_by(PendingConfirmation.created_at)
            .execution_options(populate_existing=True)
        )
    )


def _timeout_of(row: PendingConfirmation) -> int:
    try:
        return max(int((row.expires_at - row.created_at).total_seconds()), 1)
    except (TypeError, AttributeError):
        return DEFAULT_TIMEOUT_SECONDS


def decision_payload(row: PendingConfirmation) -> dict[str, Any]:
    """What ``interrupt()`` returns inside the middleware.

    ``message`` says who refused and why; the middleware puts it in the tool's
    answer so the model (and through it the user) reads the real reason.
    """
    approved = row.status == STATUS_APPROVED
    tool = row.tool_name
    if approved:
        message = f"Tool {tool!r} was approved by {row.decided_by or 'the user'}."
    elif row.status == STATUS_EXPIRED:
        message = (
            f"Tool {tool!r} was NOT executed: nobody confirmed it in {row.channel} within {_timeout_of(row)}s, "
            "so the platform rejected it automatically. Tell the user the operation was cancelled; "
            "do not retry it unless the user asks again."
        )
    else:
        message = (
            f"Tool {tool!r} was NOT executed: {row.decided_by or 'the user'} rejected it in {row.channel}. "
            "Tell the user the operation was cancelled; do not retry it unless the user asks again."
        )
    return {
        "kind": DECISION_KIND,
        "confirmation_id": str(row.id),
        "tool_call_id": row.tool_call_id,
        "decision": "approve" if approved else "reject",
        "args_digest": row.args_digest,
        "decided_by": row.decided_by,
        "message": message,
    }


async def bind_interrupts(
    session: AsyncSession,
    *,
    run: PlatformRun,
    interrupts: list[Any],
) -> tuple[list[str], list[Any]]:
    """Attach the gateway's interrupt ids to the confirmations they belong to.

    Returns ``(confirmation ids matched, interrupts nobody here owns)``. An
    interrupt the platform did not raise cannot be answered by the platform,
    so the caller must not leave the run paused on it.
    """
    matched: list[str] = []
    unknown: list[Any] = []
    for item in interrupts:
        value = item.value if isinstance(item.value, dict) else {}
        confirmation_id = _as_uuid(value.get("confirmation_id"))
        row = None
        if value.get("kind") == INTERRUPT_KIND and confirmation_id is not None and item.id:
            row = await session.scalar(
                select(PendingConfirmation)
                .where(PendingConfirmation.id == confirmation_id, PendingConfirmation.run_id == run.id)
                .execution_options(populate_existing=True)
            )
        if row is None:
            unknown.append(item)
            continue
        row.interrupt_id = item.id
        matched.append(str(row.id))
    await session.commit()
    return matched, unknown


async def resume_run_if_decided(session: AsyncSession, run_id: uuid.UUID) -> str:
    """Turn the decisions of a paused run into its resume command, when all are in.

    Called from three places that can each be first: the click handler, the
    timeout sweep, and the worker right after it parked the run (the click
    may have come before the pause was recorded). Whoever calls it last finds
    everything decided; ``queue_resume`` lets only one of them win.
    """
    run = await session.scalar(
        select(PlatformRun).where(PlatformRun.id == run_id).execution_options(populate_existing=True)
    )
    if run is None or run.status in run_service.TERMINAL:
        return RESUME_GONE
    if run.status != run_service.PAUSED:
        return RESUME_WAITING
    rows = await _pause_rows(session, run_id)
    if not rows or any(row.status == STATUS_PENDING for row in rows):
        return RESUME_WAITING
    command = {"resume": {str(row.interrupt_id): decision_payload(row) for row in rows}}
    if await run_service.queue_resume(session, run_id, command=command, reason="confirmation decided"):
        return RESUME_RESUMED
    return RESUME_WAITING


async def mark_handed_off(session: AsyncSession, *, run_id: uuid.UUID, interrupt_ids: list[str]) -> None:
    """The decision is with the gateway now: an approval is spent exactly here."""
    if not interrupt_ids:
        return
    now = datetime.now(UTC)
    rows = list(
        await session.scalars(
            select(PendingConfirmation).where(
                PendingConfirmation.run_id == run_id,
                PendingConfirmation.interrupt_id.in_(interrupt_ids),
                PendingConfirmation.handed_off_at.is_(None),
            )
        )
    )
    for row in rows:
        row.handed_off_at = now
        if row.status == STATUS_APPROVED:
            row.status = STATUS_CONSUMED
    await session.commit()
    for row in rows:
        event(logger, "confirmation.handed_off", confirmation=str(row.id), tool=row.tool_name, run=str(run_id))


async def sweep(session: AsyncSession, *, now: datetime | None = None) -> int:
    """Housekeeping for path B, run by every worker on a short cadence.

    1. overdue confirmations are rejected and their runs resumed
       (``expire_stale``);
    2. a run paused for longer than ``confirmation_pause_max_seconds`` has
       whatever is still open rejected; one that cannot be resumed at all
       (no confirmation row to answer) is failed with a readable reason
       instead of staying paused forever.
    """
    moment = now or datetime.now(UTC)
    handled = await expire_stale(session, now=moment)

    cutoff = moment - timedelta(seconds=settings.confirmation_pause_max_seconds)
    stuck = list(
        await session.scalars(
            select(PlatformRun).where(
                PlatformRun.status == run_service.PAUSED,
                PlatformRun.paused_at.is_not(None),
                PlatformRun.paused_at < cutoff,
            )
        )
    )
    for run in stuck:
        for row in await _pause_rows(session, run.id):
            if row.status == STATUS_PENDING:
                await _decide_row(session, row, STATUS_EXPIRED, by="pause-limit", now=moment)
        outcome = await resume_run_if_decided(session, run.id)
        if outcome != RESUME_RESUMED:
            await run_service.fail_paused(
                session,
                run.id,
                error=(
                    f"the run was paused for more than {settings.confirmation_pause_max_seconds}s and had no "
                    "confirmation left to answer, so the platform stopped it"
                ),
            )
        handled += 1
    return handled


async def decide_from_card(
    session: AsyncSession,
    *,
    confirmation_id: str,
    decision: str,
    action_token: str,
    operator_user_id: str,
    adapter: ChannelAdapter | None = None,
) -> dict[str, Any]:
    """Apply an approve/reject click from a Feishu card."""
    await expire_stale(session)

    try:
        cid = uuid.UUID(confirmation_id)
    except ValueError:
        return {"ok": False, "toast": "无效的确认请求", "toast_type": "error"}

    pending = await session.get(PendingConfirmation, cid)
    if pending is None:
        return {"ok": False, "toast": "确认请求不存在", "toast_type": "error"}

    if not secrets.compare_digest(pending.action_token, action_token):
        return {"ok": False, "toast": "确认令牌无效", "toast_type": "error"}

    if pending.external_user_id != operator_user_id:
        return {"ok": False, "toast": "只有原发言人可以确认", "toast_type": "error"}

    now = datetime.now(UTC)
    if pending.status != STATUS_PENDING:
        return {
            "ok": False,
            "toast": f"该请求已处理（{pending.status}）",
            "toast_type": "info",
        }
    is_resumable = getattr(pending, "mode", MODE_REFUSE) == MODE_RESUME
    if _utc(pending.expires_at) <= now:
        if is_resumable:
            if await _decide_row(session, pending, STATUS_EXPIRED, by="timeout", now=now) and pending.run_id:
                await resume_run_if_decided(session, pending.run_id)
        else:
            pending.status = STATUS_EXPIRED
            pending.decided_at = now
            await session.commit()
        return {"ok": False, "toast": "确认已超时", "toast_type": "error"}

    normalised = decision.strip().lower()
    if normalised not in ("approve", "reject"):
        return {"ok": False, "toast": "未知操作", "toast_type": "error"}

    if is_resumable:
        return await _decide_resumable(
            session, pending=pending, decision=normalised, operator_user_id=operator_user_id, adapter=adapter
        )

    pending.status = STATUS_APPROVED if normalised == "approve" else STATUS_REJECTED
    pending.decided_at = now
    pending.decided_by = operator_user_id
    await session.commit()

    refused: str | None = None
    try:
        follow_up = await _queue_follow_up(session, pending=pending, decision=normalised)
    except budget.BudgetError as exc:
        # The decision stands; only the extra turn is refused, and the notice
        # below says so instead of promising a run that will not happen.
        follow_up = None
        refused = str(exc)
        logger.warning("confirmation %s: the follow-up run was refused: %s", pending.id, exc)
        event(
            logger,
            "confirmation.follow_up_refused",
            level=logging.WARNING,
            confirmation=str(pending.id),
            reason=refused,
        )
    if follow_up is not None:
        pending.follow_up_run_id = follow_up.id
        await session.commit()

    await _audit(
        session,
        tenant_id=pending.tenant_id,
        action=f"confirmation.{normalised}d",
        resource_id=str(pending.id),
        detail={
            "tool": pending.tool_name,
            "args_digest": pending.args_digest,
            "operator": operator_user_id,
            "follow_up_run_id": str(follow_up.id) if follow_up else None,
            "follow_up_refused": refused,
        },
    )
    event(
        logger,
        f"confirmation.{normalised}d",
        confirmation=str(pending.id),
        tool=pending.tool_name,
        operator=operator_user_id,
    )

    # Best-effort notice in the chat when we have an adapter (card toast is primary).
    if adapter is not None and pending.source_message_id:
        if refused:
            notice = f"已记录你对工具 {pending.tool_name} 的决定，但后续一轮没有被执行：{refused}"
        elif normalised == "approve":
            notice = f"已批准执行工具 {pending.tool_name}（参数已锁定，将再跑一轮）。"
        else:
            notice = f"已拒绝执行工具 {pending.tool_name}。Agent 会继续说明原因。"
        try:
            message = InboundMessage(
                channel=pending.channel,
                event_id=f"confirm-{pending.id}",
                message_id=pending.source_message_id,
                chat_id=pending.chat_id,
                chat_type="",
                user_id=pending.external_user_id,
                text="",
            )
            await adapter.reply(message, notice)
        except Exception:  # noqa: BLE001
            logger.warning("confirmation notice reply failed", exc_info=True)

    toast = "已批准，将再跑一轮" if normalised == "approve" else "已拒绝"
    if refused:
        toast = "已记录决定，但预算检查未通过，后续一轮未执行"
    return {
        "ok": True,
        "toast": toast,
        "toast_type": "warning" if refused else "success",
        "status": pending.status,
    }


async def _decide_resumable(
    session: AsyncSession,
    *,
    pending: PendingConfirmation,
    decision: str,
    operator_user_id: str,
    adapter: ChannelAdapter | None,
) -> dict[str, Any]:
    """Path B click: write the decision and let the paused run continue.

    No follow-up run and no budget check here: the run keeps the reservation
    it took when it was queued, and it is the same run that goes on.
    """
    status = STATUS_APPROVED if decision == "approve" else STATUS_REJECTED
    if not await _decide_row(session, pending, status, by=operator_user_id):
        return {"ok": False, "toast": f"该请求已处理（{pending.status}）", "toast_type": "info"}

    outcome = RESUME_GONE
    if pending.run_id is not None:
        outcome = await resume_run_if_decided(session, pending.run_id)

    await _audit(
        session,
        tenant_id=pending.tenant_id,
        action=f"confirmation.{decision}d",
        resource_id=str(pending.id),
        detail={
            "tool": pending.tool_name,
            "args_digest": pending.args_digest,
            "operator": operator_user_id,
            "mode": MODE_RESUME,
            "run_id": str(pending.run_id) if pending.run_id else None,
            "resume": outcome,
        },
    )
    event(
        logger,
        f"confirmation.{decision}d",
        confirmation=str(pending.id),
        tool=pending.tool_name,
        operator=operator_user_id,
        mode=MODE_RESUME,
        resume=outcome,
    )

    if outcome == RESUME_GONE:
        notice = f"已记录你对工具 {pending.tool_name} 的决定，但对应的运行已经结束，没有可继续的操作。"
        toast, toast_type = "已记录决定，但该运行已结束", "warning"
    elif decision == "approve":
        notice = f"已批准执行工具 {pending.tool_name}（参数已锁定），Agent 正在继续。"
        toast, toast_type = "已批准，Agent 继续执行", "success"
    else:
        notice = f"已拒绝执行工具 {pending.tool_name}。Agent 会继续并说明原因。"
        toast, toast_type = "已拒绝", "success"

    if adapter is not None and pending.source_message_id:
        try:
            await adapter.reply(
                InboundMessage(
                    channel=pending.channel,
                    event_id=f"confirm-{pending.id}",
                    message_id=pending.source_message_id,
                    chat_id=pending.chat_id,
                    chat_type="",
                    user_id=pending.external_user_id,
                    text="",
                ),
                notice,
            )
        except Exception:  # noqa: BLE001
            logger.warning("confirmation notice reply failed", exc_info=True)
    return {"ok": True, "toast": toast, "toast_type": toast_type, "status": pending.status}


async def _queue_follow_up(
    session: AsyncSession,
    *,
    pending: PendingConfirmation,
    decision: str,
) -> PlatformRun | None:
    """Queue the next turn after a card decision."""
    agent = await session.get(Agent, pending.agent_id)
    if agent is None or agent.status != "published" or not agent.deerflow_agent_name:
        logger.warning("confirmation %s: agent unavailable for follow-up", pending.id)
        return None

    if decision == "approve":
        message = (
            f"用户已批准执行工具 {pending.tool_name}。"
            f"请使用与批准时完全相同的参数重新调用该工具（args_digest={pending.args_digest}）。"
            "不要改参数；若无法用相同参数调用，请向用户说明。"
        )
    else:
        message = (
            f"用户拒绝了工具 {pending.tool_name} 的执行请求（args_digest={pending.args_digest}）。"
            "请向用户说明操作已被拒绝，并继续对话；不要再次调用该工具，除非用户明确要求。"
        )

    context = {
        "channel": pending.channel,
        "event_id": f"confirm-{decision}-{pending.id}",
        "message_id": pending.source_message_id,
        "chat_id": pending.chat_id,
        "chat_type": "",
        "user_id": pending.external_user_id,
        "text": message,
        "binding_id": str(pending.binding_id) if pending.binding_id else None,
        "confirmation_id": str(pending.id),
        "confirmation_decision": decision,
    }
    return await run_service.submit(
        session,
        tenant_id=pending.tenant_id,
        agent=agent,
        deerflow_user_id=pending.deerflow_user_id,
        message=message,
        thread_id=pending.thread_id,
        channel_context=context,
    )


async def _find_reusable_approval(
    session: AsyncSession,
    *,
    agent_id: uuid.UUID,
    tool_name: str,
    digest: str,
    external_user_id: str,
) -> PendingConfirmation | None:
    rows = list(
        await session.scalars(
            select(PendingConfirmation)
            .where(
                PendingConfirmation.agent_id == agent_id,
                PendingConfirmation.tool_name == tool_name,
                PendingConfirmation.args_digest == digest,
                PendingConfirmation.status == STATUS_APPROVED,
            )
            .order_by(PendingConfirmation.decided_at.desc())
            .limit(5)
        )
    )
    for row in rows:
        if external_user_id and row.external_user_id != external_user_id:
            continue
        return row
    return None


async def _resolve_run(
    session: AsyncSession,
    *,
    user_id: str,
    trace_id: str | None,
    thread_id: str | None,
) -> PlatformRun | None:
    if trace_id:
        row = await session.scalar(
            select(PlatformRun)
            .where(PlatformRun.trace_id == trace_id)
            .order_by(PlatformRun.created_at.desc())
            .limit(1)
        )
        if row is not None:
            return row

    query = select(PlatformRun).where(
        PlatformRun.deerflow_user_id == user_id,
        PlatformRun.status == "running",
    )
    if thread_id:
        query = query.where(PlatformRun.thread_id == thread_id)
    return await session.scalar(query.order_by(PlatformRun.created_at.desc()).limit(1))


class _CardDelivery:
    """Outcome of trying to put the card in front of the user."""

    __slots__ = ("card_id", "error")

    def __init__(self, card_id: str | None = None, error: str | None = None) -> None:
        self.card_id = card_id
        self.error = error

    @property
    def ok(self) -> bool:
        return self.error is None


def _clip_error(reason: str) -> str:
    text = " ".join(reason.split())
    if len(text) > MAX_CARD_ERROR_CHARS:
        return text[: MAX_CARD_ERROR_CHARS - 1] + "…"
    return text


async def _deny_undeliverable(
    session: AsyncSession,
    *,
    pending: PendingConfirmation,
    tool: str,
    run: PlatformRun,
    reason: str | None,
) -> ConfirmationCheckResponse:
    """The card never reached the user: nobody can approve, so the tool is denied.

    The row is kept (status ``send_failed`` + ``card_error``) so an operator
    can see why from the confirmation history, and a click on a card that
    arrives late finds a decided row instead of a live one.
    """
    detail = _clip_error(reason or "unknown delivery error")
    now = datetime.now(UTC)
    pending.status = STATUS_SEND_FAILED
    pending.card_error = detail
    pending.decided_at = now
    await session.commit()

    await _audit(
        session,
        tenant_id=run.tenant_id,
        action="confirmation.send_failed",
        resource_id=str(pending.id),
        detail={"tool": tool, "args_digest": pending.args_digest, "run_id": str(run.id), "error": detail},
    )
    event(
        logger,
        "confirmation.send_failed",
        confirmation=str(pending.id),
        tool=tool,
        run=str(run.id),
        error=detail,
    )
    logger.warning("confirmation %s: card not delivered, tool %r denied: %s", pending.id, tool, detail)

    return ConfirmationCheckResponse(
        action="deny",
        confirmation_id=str(pending.id),
        args_digest=pending.args_digest,
        message=(
            f"Tool {tool!r} was refused by the platform: it needs the user's confirmation in "
            f"{pending.channel}, but the confirmation card could not be delivered ({detail}), "
            "so the user had no way to approve it. Nothing was executed. "
            "Tell the user the confirmation could not be sent; do not retry this tool call."
        ),
    )


async def _send_confirm_card(
    adapter: ChannelAdapter | None,
    *,
    pending: PendingConfirmation,
    timeout_seconds: int,
) -> _CardDelivery:
    """Send the card without ever raising or waiting longer than the card timeout."""
    if adapter is None:
        try:
            from app.channels.registry import build_channel

            adapter = build_channel(pending.channel)
        except Exception as exc:  # noqa: BLE001
            logger.warning("confirmation card: channel %s unavailable", pending.channel, exc_info=True)
            return _CardDelivery(error=f"channel {pending.channel!r} is not available: {exc}")

    send = getattr(adapter, "send_confirmation_card", None)
    if send is None:
        logger.warning("confirmation card: adapter %s cannot send interactive cards", pending.channel)
        return _CardDelivery(error=f"channel {pending.channel!r} cannot send interactive cards")

    args_preview = json.dumps(pending.tool_args, ensure_ascii=False, default=str)
    if len(args_preview) > 500:
        args_preview = args_preview[:500] + "…"

    limit = float(settings.confirmation_card_timeout_seconds)
    try:
        card_id = await asyncio.wait_for(
            send(
                chat_id=pending.chat_id,
                reply_to_message_id=pending.source_message_id or None,
                confirmation_id=str(pending.id),
                action_token=pending.action_token,
                tool_name=pending.tool_name,
                args_preview=args_preview,
                args_digest=pending.args_digest,
                prompt=pending.prompt,
                timeout_seconds=timeout_seconds,
            ),
            timeout=limit,
        )
    except TimeoutError:
        logger.warning("confirmation card send timed out for %s after %ss", pending.id, limit)
        return _CardDelivery(error=f"the {pending.channel} API did not accept the card within {limit:g}s")
    except Exception as exc:  # noqa: BLE001
        logger.warning("confirmation card send failed for %s", pending.id, exc_info=True)
        return _CardDelivery(error=str(exc) or type(exc).__name__)
    return _CardDelivery(card_id=card_id or None)


def _utc(moment: datetime) -> datetime:
    """A stored timestamp as an aware UTC value (SQLite hands back naive ones)."""
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _as_uuid(value: Any) -> uuid.UUID | None:
    if value is None:
        return None
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


async def _audit(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    action: str,
    resource_id: str,
    detail: dict[str, Any],
) -> None:
    session.add(
        AuditLog(
            tenant_id=tenant_id,
            actor_id=None,
            action=action,
            resource_type="pending_confirmation",
            resource_id=resource_id,
            detail=detail,
        )
    )
    await session.commit()


def default_config() -> tuple[int, str]:
    return DEFAULT_TIMEOUT_SECONDS, DEFAULT_PROMPT


def read_config(agent: Agent) -> ConfirmationConfig:
    """The stored policy of *agent* plus the defaults the console shows next to it."""
    policy = _parse_policy(agent.definition if isinstance(agent.definition, dict) else None)
    return ConfirmationConfig(
        agent=agent.name,
        version=agent.version or 1,
        confirmation=policy,
        default_timeout_seconds=DEFAULT_TIMEOUT_SECONDS,
        default_prompt=DEFAULT_PROMPT,
        default_mode=settings.confirmation_default_mode,
    )


async def update_policy(
    session: AsyncSession,
    *,
    agent: Agent,
    policy: ConfirmationPolicy | None,
    actor_id: str | None = None,
) -> Agent:
    """Store a new confirmation policy on the agent (``None`` switches it off).

    The policy is platform-owned and never projected to DeerFlow; the check
    endpoint reads it from the database on every call, so no republish is
    needed and every control-plane replica sees the change at once. The
    change still gets its own version row so the history shows who-changed-what.
    """
    definition = dict(agent.definition or {})
    if policy is None:
        definition.pop("confirmation", None)
    else:
        definition["confirmation"] = policy.model_dump(mode="json", exclude_none=True)
    # Reject a definition that no longer validates before writing anything.
    AgentDefinition.model_validate(definition)

    agent.definition = definition
    agent.version = (agent.version or 1) + 1
    session.add(
        AgentVersion(agent_id=agent.id, version=agent.version, definition=definition, created_by=None)
    )
    session.add(
        AuditLog(
            tenant_id=str(agent.tenant_id),
            actor_id=actor_id,
            action="agent.confirmation_updated",
            resource_type="agent",
            resource_id=str(agent.id),
            detail={
                "name": agent.name,
                "version": agent.version,
                "enabled": policy is not None,
                "tools": list(policy.tools) if policy else [],
                "tool_prefixes": list(policy.tool_prefixes) if policy else [],
                "timeout_seconds": policy.timeout_seconds if policy else None,
                "mode": policy.mode if policy else None,
            },
        )
    )
    await session.commit()
    await session.refresh(agent)
    return agent
