"""Tool confirmation (path A): refuse, card, then a new run.

The DeerFlow run does **not** pause mid-tool. The middleware asks this
service whether a tool may proceed; when the agent definition says the
tool needs a click, we refuse, send a Feishu card, and later queue a
follow-up turn after the user decides. An approval is locked to the
args digest and consumed once.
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

from sqlalchemy import select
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

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_EXPIRED = "expired"
STATUS_CONSUMED = "consumed"
STATUS_SEND_FAILED = "send_failed"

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
    """Mark overdue pending rows as expired. Returns how many flipped."""
    moment = now or datetime.now(UTC)
    rows = list(
        await session.scalars(
            select(PendingConfirmation).where(
                PendingConfirmation.status == STATUS_PENDING,
                PendingConfirmation.expires_at <= moment,
            )
        )
    )
    for row in rows:
        row.status = STATUS_EXPIRED
        row.decided_at = moment
    if rows:
        await session.commit()
    return len(rows)


async def check_tool_call(
    session: AsyncSession,
    *,
    user_id: str,
    tool: str,
    args: dict[str, Any],
    trace_id: str | None = None,
    thread_id: str | None = None,
    adapter: ChannelAdapter | None = None,
) -> ConfirmationCheckResponse:
    """Decide allow / await / deny for one tool call from the gateway."""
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
    if pending.expires_at <= now:
        pending.status = STATUS_EXPIRED
        pending.decided_at = now
        await session.commit()
        return {"ok": False, "toast": "确认已超时", "toast_type": "error"}

    normalised = decision.strip().lower()
    if normalised not in ("approve", "reject"):
        return {"ok": False, "toast": "未知操作", "toast_type": "error"}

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
            tenant_id=str(tenant_id),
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
        definition["confirmation"] = policy.model_dump(mode="json")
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
            },
        )
    )
    await session.commit()
    await session.refresh(agent)
    return agent
