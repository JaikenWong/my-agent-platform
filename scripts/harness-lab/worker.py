"""Run fixed lab replays for one existing tenant. Never call a paid model."""

import argparse
import asyncio
import os
import subprocess
import sys
import uuid
from pathlib import Path

import compare
import run
import sandbox

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "control-plane"))

from app.db import SessionFactory, engine
from app.models import LabRunner, Tenant
from app.services import lab
from sqlalchemy import delete, select


def available(names, probe):
    results = []
    for name in dict.fromkeys(names):
        try:
            probe(name)
        except (OSError, ValueError, subprocess.SubprocessError):
            print(f"{name} unavailable, excluded from lab targets", file=sys.stderr)
        else:
            results.append(name)
    return results


async def serve(tenant_slug, targets):
    token = uuid.uuid4()
    async with SessionFactory.begin() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == tenant_slug))
        if not tenant_id:
            raise SystemExit("Tenant not found. Sign in to the control plane before starting this worker.")
        if not await lab.register(session, tenant_id, token, targets):
            raise SystemExit("Another worker holds the tenant slot. Wait until it stops or its lease expires.")

    async def tick(**kwargs):
        async with SessionFactory.begin() as session:
            return await lab.tick(session, tenant_id, token, **kwargs)

    print("Lab worker ready (replay only)", targets, flush=True)
    try:
        while True:
            job = await tick()
            if job is None:
                await asyncio.sleep(2)
                continue
            plan = lab.Plan.model_validate(job.plan)
            for harness, box, case in plan.schedule():
                # compare.evaluate uses one fresh process per trial. The HTTP
                # provider is deliberately absent, even if a key was configured.
                task = asyncio.create_task(asyncio.to_thread(compare.evaluate, harness, box, case, None))
                while not task.done():
                    done, _ = await asyncio.wait([task], timeout=5)
                    if not done:
                        await tick(job_id=job.id)
                if not await tick(job_id=job.id, result=task.result()):
                    break  # cancelled while the current trial was executing
    except lab.LeaseLost:
        raise SystemExit("Lab worker lease expired. No further results will be written.") from None
    finally:
        async with SessionFactory.begin() as session:
            await session.execute(delete(LabRunner).where(LabRunner.tenant_id == tenant_id, LabRunner.token == token))
        await engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--only", action="append", choices=run.HARNESSES)
    parser.add_argument("--sandbox", action="append", choices=sandbox.BACKENDS)
    args = parser.parse_args()
    for key in ("DEEPSEEK_API_KEY", "OPENROUTER_API_KEY", "OPENAI_API_KEY", "PLATFORM_DATABASE_URL"):
        os.environ.pop(key, None)  # the engine is already configured
    targets = {
        "harnesses": available(args.only or run.HARNESSES, run.command),
        "sandboxes": available(args.sandbox or sandbox.BACKENDS, sandbox.prepare),
    }
    if not all(targets.values()):
        parser.error("at least one installed framework and sandbox are required")
    asyncio.run(serve(args.tenant, targets))


if __name__ == "__main__":
    main()
