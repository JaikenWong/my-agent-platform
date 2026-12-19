"""Tenant-scoped lab queue. No user commands, API keys or production agents."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import LabJob, LabRunner, Tenant

ACTIVE = ("queued", "running")
LEASE = timedelta(seconds=45)


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    harnesses: list[Literal["deerflow", "dsh", "pi"]] = Field(min_length=1, max_length=3)
    sandboxes: list[Literal["local", "seatbelt", "docker"]] = Field(min_length=1, max_length=3)
    model: Literal["replay", "gpt-oss-20b"] = "replay"
    case: Literal["lookup", "missing", "clarify", "deny"]
    repeat: int = Field(default=1, ge=1, le=3)

    @field_validator("harnesses", "sandboxes")
    @classmethod
    def unique(cls, items: list[str]) -> list[str]:
        if len(set(items)) != len(items):
            raise ValueError("duplicate lab targets")
        return items

    def schedule(self):
        for i in range(self.repeat):
            offset = i % len(self.harnesses)
            for box in self.sandboxes:
                for harness in self.harnesses[offset:] + self.harnesses[:offset]:
                    yield harness, box, self.case

    def supported(self, runner: LabRunner) -> bool:
        if self.model != "replay" and runner.targets.get("local_model") != self.model:
            return False
        return set(self.harnesses) <= set(runner.targets["harnesses"]) and set(self.sandboxes) <= set(
            runner.targets["sandboxes"]
        )


async def online(session: AsyncSession, tenant_id: uuid.UUID, *, lock: bool = False) -> LabRunner | None:
    stmt = select(LabRunner).where(LabRunner.tenant_id == tenant_id, LabRunner.expires_at > func.now())
    return await session.scalar(stmt.with_for_update() if lock else stmt)


async def register(session, tenant_id, token, targets) -> bool:
    # Serialise even the initial insert when no slot exists yet.
    await session.scalar(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update())
    if await online(session, tenant_id, lock=True):
        return False
    now = await session.scalar(select(func.now()))
    await session.merge(LabRunner(tenant_id=tenant_id, token=token, targets=targets, expires_at=now + LEASE))
    # Losing a slot never replays a trial, even on a different machine.
    await session.execute(
        update(LabJob)
        .where(LabJob.tenant_id == tenant_id, LabJob.status.in_(ACTIVE))
        .values(status="interrupted", finished_at=now)
    )
    return True


class LeaseLost(Exception):
    pass


async def tick(session, tenant_id, token, *, job_id=None, result=None, targets=None) -> LabJob | None:
    """Renew, claim or append a result atomically. Never hold a lock during execution."""
    runner = await online(session, tenant_id, lock=True)
    if not runner or runner.token != token:
        raise LeaseLost
    now = await session.scalar(select(func.now()))
    runner.expires_at = now + LEASE
    if targets is not None:
        runner.targets = targets
    stmt = select(LabJob).where(LabJob.tenant_id == tenant_id).with_for_update()
    if job_id is None:
        job = await session.scalar(stmt.where(LabJob.status == "queued").order_by(LabJob.created_at).limit(1))
        if job:
            if not Plan.model_validate(job.plan).supported(runner):
                job.status = "interrupted"
                job.finished_at = now
                return None
            job.status = "running"
        return job
    job = await session.scalar(stmt.where(LabJob.id == job_id, LabJob.status == "running"))
    if job is None or result is None:
        return job
    plan = Plan.model_validate(job.plan)
    expected = list(plan.schedule())
    if (result["harness"], result["sandbox"], result["case"]) != expected[len(job.trials)]:
        raise ValueError("trial does not match the next scheduled combination")
    job.trials = [*job.trials, result]
    if len(job.trials) == len(expected):
        job.status = "succeeded" if all(t["passed"] for t in job.trials) else "failed"
        job.finished_at = now
    return job


def record(job: LabJob, *, connected: bool, detail: bool = False) -> dict:
    state = job.status
    if state in ACTIVE and not connected:
        state = "interrupted"
    plan = Plan.model_validate(job.plan)
    data = {
        "id": str(job.id),
        "actor": job.actor,
        "plan": plan.model_dump(),
        "status": state,
        "created_at": job.created_at,
        "finished_at": job.finished_at,
        "completed": len(job.trials),
        "total": len(list(plan.schedule())),
        "passed": sum(1 for t in job.trials if t["passed"]),
    }
    if detail:
        data["report"] = {"schema": 2, "model": plan.model, "time": job.created_at, "trials": job.trials}
        if plan.model == "gpt-oss-20b":
            data["report"]["billing"] = "local"
    return data
