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
