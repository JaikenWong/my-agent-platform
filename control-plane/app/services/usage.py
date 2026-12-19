"""Token usage recording.

DeerFlow reports per-thread cumulative token usage. The platform stores one
row per thread holding that cumulative total, so summing the rows for a
tenant yields the tenant's real consumption without double counting
multi-turn conversations.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import UsageRecord


@dataclass(frozen=True, slots=True)
class ThreadUsage:
    """The cumulative token total DeerFlow reports for one thread."""

    input_tokens: int
    output_tokens: int
    model: str | None = None

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens


async def fetch_thread_usage(client, thread_id: str | None) -> ThreadUsage | None:
    """Read the thread's cumulative usage, or ``None`` when it is not readable.

    ``None`` is a real answer for the budget: usage that cannot be read is
    incomplete, and an incomplete settlement keeps the whole reservation.
    """
    if not thread_id:
        return None
    try:
        usage = await client.get_thread_token_usage(thread_id)
    except Exception:  # noqa: BLE001 - accounting must not break a conversation
        return None
    if not isinstance(usage, dict):
        return None
    by_model = usage.get("by_model") or {}
    return ThreadUsage(
        input_tokens=int(usage.get("total_input_tokens") or 0),
        output_tokens=int(usage.get("total_output_tokens") or 0),
        model=next(iter(by_model)) if isinstance(by_model, dict) and len(by_model) == 1 else None,
    )


async def thread_total(session: AsyncSession, *, tenant_id: uuid.UUID, thread_id: str | None) -> int:
    """The cumulative tokens already recorded for a thread (0 when new)."""
    if not thread_id:
        return 0
    row = await session.scalar(
        select(UsageRecord.input_tokens + UsageRecord.output_tokens).where(
            UsageRecord.tenant_id == tenant_id, UsageRecord.run_id == thread_id
        )
    )
    return int(row or 0)


async def record_thread_usage(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID | None,
    thread_id: str,
    input_tokens: int,
    output_tokens: int,
    model: str | None,
    cost: float | None = None,
    commit: bool = True,
) -> None:
    """Upsert the cumulative usage snapshot for one thread.

    With ``commit=False`` the caller owns the transaction, so the snapshot
    and the budget settlement that depends on it land together.
    """
    existing = await session.scalar(
        select(UsageRecord).where(UsageRecord.tenant_id == tenant_id, UsageRecord.run_id == thread_id)
    )
    if existing is not None:
        existing.input_tokens = input_tokens
        existing.output_tokens = output_tokens
        existing.model = model
        existing.cost = cost
        existing.agent_id = agent_id
        if commit:
            await session.commit()
        return

    session.add(
        UsageRecord(
            tenant_id=tenant_id,
            agent_id=agent_id,
            run_id=thread_id,
            model=model,
            cost=cost,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
    )
    if commit:
        await session.commit()


async def record_run_usage(
    session: AsyncSession,
    *,
    client,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID | None,
    thread_id: str | None,
    commit: bool = True,
) -> ThreadUsage | None:
    """Store the cumulative usage of a finished run and return it.

    The token usage is read back from DeerFlow, which keeps the total per
    thread. The snapshot is what the tenant quota is computed from. ``None``
    means the usage could not be read; nothing is stored then.
    """
    usage = await fetch_thread_usage(client, thread_id)
    if usage is None or not thread_id:
        return None
    await record_thread_usage(
        session,
        tenant_id=tenant_id,
        agent_id=agent_id,
        thread_id=thread_id,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        model=usage.model,
        commit=commit,
    )
    return usage
