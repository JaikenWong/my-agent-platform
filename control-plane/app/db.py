"""Async SQLAlchemy engine and session factory.

Platform data lives in the "platform" schema so it never collides with
DeerFlow's own tables (agents, users, checkpoint tables, ...) which share the
same database.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings

engine = create_async_engine(
    settings.database_url,
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=20,
)

SessionFactory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency yielding a request-scoped session."""
    async with SessionFactory() as session:
        yield session


async def init_schema() -> None:
    """Create the platform schema and its tables if they do not exist.

    The platform owns its own tables in the "platform" schema, separate from
    DeerFlow's tables in the same database. Until an Alembic migration set
    exists this bootstrap keeps local development self-contained; production
    deployments should run migrations instead.
    """
    from app.models import SCHEMA, Base

    async with engine.begin() as conn:
        await conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}"))
        await conn.run_sync(Base.metadata.create_all)

    await _apply_column_migrations()


async def _apply_column_migrations() -> None:
    """Add the columns that were introduced after the first deployment.

    ``create_all`` never alters an existing table, so a column added to a
    model later has to be migrated explicitly. Every statement is
    idempotent, so running it twice changes nothing.
    """
    from app.models import SCHEMA

    statements = [
        f"ALTER TABLE {SCHEMA}.runs ADD COLUMN IF NOT EXISTS a2a_message_id VARCHAR(128)",
        f"CREATE UNIQUE INDEX IF NOT EXISTS uq_a2a_message ON {SCHEMA}.runs "
        "(tenant_id, agent_id, deerflow_user_id, a2a_message_id) WHERE a2a_message_id IS NOT NULL",
        f"ALTER TABLE {SCHEMA}.runs ADD COLUMN IF NOT EXISTS native_target JSONB",
        f"ALTER TABLE {SCHEMA}.agents ADD COLUMN IF NOT EXISTS deerflow_owner_user_id VARCHAR(128)",
        # Skill review (R-2.9). Rows that exist before the review flow were
        # already live, so they are grandfathered as approved for every
        # tenant; the default is dropped so new rows start as drafts.
        f"ALTER TABLE {SCHEMA}.skill_catalog ADD COLUMN IF NOT EXISTS review_state VARCHAR(16) NOT NULL DEFAULT 'approved'",
        f"ALTER TABLE {SCHEMA}.skill_catalog ALTER COLUMN review_state DROP DEFAULT",
        f"ALTER TABLE {SCHEMA}.skill_catalog ADD COLUMN IF NOT EXISTS submitted_by VARCHAR(255)",
        f"ALTER TABLE {SCHEMA}.skill_catalog ADD COLUMN IF NOT EXISTS submitted_at TIMESTAMPTZ",
        f"ALTER TABLE {SCHEMA}.skill_catalog ADD COLUMN IF NOT EXISTS reviewed_by VARCHAR(255)",
        f"ALTER TABLE {SCHEMA}.skill_catalog ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ",
        f"ALTER TABLE {SCHEMA}.skill_catalog ADD COLUMN IF NOT EXISTS review_reason TEXT",
        f"ALTER TABLE {SCHEMA}.skill_catalog ADD COLUMN IF NOT EXISTS rollout_mode VARCHAR(16) NOT NULL DEFAULT 'all'",
        f"ALTER TABLE {SCHEMA}.skill_catalog ALTER COLUMN rollout_mode DROP DEFAULT",
        f"ALTER TABLE {SCHEMA}.skill_catalog ADD COLUMN IF NOT EXISTS rollout_tenants JSONB NOT NULL DEFAULT '[]'::jsonb",
        f"ALTER TABLE {SCHEMA}.pending_confirmations ADD COLUMN IF NOT EXISTS card_error TEXT",
        # Run pause / resume (Feishu confirmation, path B).
        f"ALTER TABLE {SCHEMA}.runs ADD COLUMN IF NOT EXISTS deerflow_run_id VARCHAR(64)",
        f"ALTER TABLE {SCHEMA}.runs ADD COLUMN IF NOT EXISTS paused_at TIMESTAMPTZ",
        f"ALTER TABLE {SCHEMA}.runs ADD COLUMN IF NOT EXISTS resume_command JSONB",
        f"ALTER TABLE {SCHEMA}.runs ADD COLUMN IF NOT EXISTS after_run_id UUID",
        f"ALTER TABLE {SCHEMA}.pending_confirmations "
        "ADD COLUMN IF NOT EXISTS mode VARCHAR(16) NOT NULL DEFAULT 'refuse'",
        f"ALTER TABLE {SCHEMA}.pending_confirmations ADD COLUMN IF NOT EXISTS tool_call_id VARCHAR(128)",
        f"ALTER TABLE {SCHEMA}.pending_confirmations ADD COLUMN IF NOT EXISTS interrupt_id VARCHAR(128)",
        f"ALTER TABLE {SCHEMA}.pending_confirmations ADD COLUMN IF NOT EXISTS handed_off_at TIMESTAMPTZ",
        f"CREATE INDEX IF NOT EXISTS ix_pending_confirmations_run ON {SCHEMA}.pending_confirmations (run_id, status)",
        f"CREATE UNIQUE INDEX IF NOT EXISTS uq_pending_confirmations_run_call "
        f"ON {SCHEMA}.pending_confirmations (run_id, tool_call_id)",
    ]
    async with engine.begin() as conn:
        for statement in statements:
            await conn.execute(text(statement))
