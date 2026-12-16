"""Shared test setup."""

from __future__ import annotations

import pytest

from app.config import settings


@pytest.fixture(autouse=True)
def _budget_off_unless_a_test_turns_it_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Most tests drive the run queue with fake sessions that know nothing of
    the budget ledger; the ledger has its own tests (``test_budget*.py``)
    that switch it on."""
    monkeypatch.setattr(settings, "daily_token_quota", 0)


@pytest.fixture
async def ledger_db(tmp_path):
    """A real database for the budget ledger tests.

    SQLite stands in for Postgres here: the ledger's arithmetic, state machine
    and idempotency are plain SQL. What SQLite cannot show -- the tenant lock
    under real concurrency -- is covered by ``test_budget_postgres.py``.
    """
    from sqlalchemy.dialects.postgresql import JSONB
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.ext.compiler import compiles

    from app.models import SCHEMA, Base

    @compiles(JSONB, "sqlite")
    def _jsonb_as_json(type_, compiler, **kw):  # noqa: ARG001
        return "JSON"

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'ledger.db'}",
        execution_options={"schema_translate_map": {SCHEMA: None}},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()
