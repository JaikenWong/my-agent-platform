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
        f"ALTER TABLE {SCHEMA}.agents ADD COLUMN IF NOT EXISTS deerflow_owner_user_id VARCHAR(128)",
        f"ALTER TABLE {SCHEMA}.pending_confirmations ADD COLUMN IF NOT EXISTS card_error TEXT",
    ]
    async with engine.begin() as conn:
        for statement in statements:
            await conn.execute(text(statement))
