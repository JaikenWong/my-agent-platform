"""Token usage recording.

DeerFlow reports per-thread cumulative token usage. The platform stores one
row per thread holding that cumulative total, so summing the rows for a
tenant yields the tenant's real consumption without double counting
multi-turn conversations.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import UsageRecord


async def record_thread_usage(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID | None,
    thread_id: str,
    input_tokens: int,
    output_tokens: int,
    model: str | None,
) -> None:
    """Upsert the cumulative usage snapshot for one thread."""
    existing = await session.scalar(
        select(UsageRecord).where(UsageRecord.tenant_id == tenant_id, UsageRecord.run_id == thread_id)
    )
    if existing is not None:
        existing.input_tokens = input_tokens
        existing.output_tokens = output_tokens
        existing.model = model
        existing.agent_id = agent_id
        await session.commit()
        return

    session.add(
        UsageRecord(
            tenant_id=tenant_id,
            agent_id=agent_id,
            run_id=thread_id,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
    )
    await session.commit()


async def record_run_usage(
    session: AsyncSession,
    *,
    client,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID | None,
    thread_id: str,
) -> None:
    """Store the cumulative usage of a finished run.

    The token usage is read back from DeerFlow, which keeps the total per
    thread. The snapshot is what the tenant quota is computed from.
    """
    try:
        usage = await client.get_thread_token_usage(thread_id)
    except Exception:  # noqa: BLE001 - accounting must not break a conversation
        return
    if not isinstance(usage, dict):
        return

    by_model = usage.get("by_model") or {}
    await record_thread_usage(
        session,
        tenant_id=tenant_id,
        agent_id=agent_id,
        thread_id=thread_id,
        input_tokens=int(usage.get("total_input_tokens") or 0),
        output_tokens=int(usage.get("total_output_tokens") or 0),
        model=next(iter(by_model), None),
    )
