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
