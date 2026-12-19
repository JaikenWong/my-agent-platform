"""Two or more processes must not admit duplicate jobs for one tenant."""

import asyncio
import os
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import SCHEMA, Base, LabJob, LabRunner, Tenant
from app.routers.lab import submit
from app.security import PlatformPrincipal
from app.services import lab

URL = os.getenv("PLATFORM_TEST_DATABASE_URL")


@pytest.mark.skipif(not URL, reason="requires a dedicated PostgreSQL test database")
async def test_racing_workers_and_job_submissions():
    engine = create_async_engine(URL)
    async with engine.begin() as conn:
        await conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}"))
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant = Tenant(slug="lab-" + uuid.uuid4().hex, name="lab")
    async with factory.begin() as session:
        session.add(tenant)
    principal = PlatformPrincipal(tenant.slug, "owner", "owner", "synthetic")
    targets = {"harnesses": ["pi"], "sandboxes": ["local"]}
    plan = lab.Plan(**targets, case="lookup")

    async def register():
        async with factory.begin() as session:
            return await lab.register(session, tenant.id, uuid.uuid4(), targets)

    async def enqueue():
        async with factory() as session:
            try:
                await submit(plan, principal, session)
            except HTTPException as exc:
                return exc.status_code
            return 202

    try:
        assert sum(await asyncio.gather(*(register() for _ in range(4)))) == 1
        results = await asyncio.gather(*(enqueue() for _ in range(8)))
        assert sorted(results) == [202] + [409] * 7
    finally:
        async with factory.begin() as session:
            await session.execute(delete(LabJob).where(LabJob.tenant_id == tenant.id))
            await session.execute(delete(LabRunner).where(LabRunner.tenant_id == tenant.id))
            await session.execute(delete(Tenant).where(Tenant.id == tenant.id))
        await engine.dispose()
