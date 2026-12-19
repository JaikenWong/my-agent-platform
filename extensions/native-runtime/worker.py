"""Dedicated worker for private, versioned DSH/Pi conversations. Disabled by default."""

import argparse
import asyncio
import os
import shutil
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from sqlalchemy import delete, select

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "control-plane"), str(ROOT / "scripts/harness-lab")]

import run
import sandbox
from app.db import SessionFactory, engine
from app.models import NativeRunner, Tenant
from app.services import native
from provider import Turn


async def work(tenant, token, client, roots, configs):
    while True:
        async with SessionFactory() as session:
            claimed = await native.claim(session, tenant, token)
        if claimed is None:
            await asyncio.sleep(0.6)
            continue
        run_id, target, messages = claimed
        turn = Turn(
            target,
            messages,
            root=roots[target["harness"]],
            config=configs[target["sandbox"]],
            client=client,
        )
        task = asyncio.create_task(turn.execute())
        try:
            while not task.done():
                done, _ = await asyncio.wait([task], timeout=8)
                if not done:
                    async with SessionFactory.begin() as session:
                        await native.renew(session, tenant, token, run_id)
            async with SessionFactory() as session:
                await native.finish(session, tenant, token, run_id, task.result())
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


async def serve(args, url, key, socket=None):
    token = uuid.uuid4()
    builds, roots, configs = {}, {}, {"disabled": None}
    for harness in args.only or ("pi", "dsh"):
        builds[harness], command = run.command(harness)
        roots[harness] = command[-1]
    for name in args.sandbox or ():
        configs[name] = sandbox.prepare(name)
    targets = {"harnesses": builds, "model": args.model, "sandboxes": list(configs)}
    if socket:
        targets["billing"] = "local"
    if "docker" in configs:
        targets["sandbox_image"] = configs["docker"]["image"]
    async with SessionFactory.begin() as session:
        tenant = await session.scalar(
            select(Tenant.id).where(Tenant.slug == args.tenant)
        )
        if not tenant:
            raise SystemExit("Tenant not found. Use an existing tenant slug.")
        await native.register(session, tenant, token, targets)
    try:
        print(
            "Native conversation worker online:", list(roots), list(configs), flush=True
        )
        headers = {"Authorization": "Bearer " + key} if key else {}
        async with httpx.AsyncClient(
            base_url=url,
            headers=headers,
            timeout=25,
            trust_env=False,
            transport=httpx.AsyncHTTPTransport(uds=socket) if socket else None,
        ) as client:
            await work(tenant, token, client, roots, configs)
    finally:
        async with SessionFactory.begin() as session:
            await session.execute(
                delete(NativeRunner).where(
                    NativeRunner.tenant_id == tenant, NativeRunner.token == token
                )
            )
        await engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--only", choices=("pi", "dsh"), action="append")
    parser.add_argument("--sandbox", choices=("seatbelt", "docker"), action="append")
    args = parser.parse_args()
    url = os.environ.pop("NATIVE_MODEL_BASE_URL", "").rstrip("/") + "/"
    key = os.environ.pop("NATIVE_MODEL_API_KEY", "")
    socket = os.environ.pop("NATIVE_MODEL_SOCKET", "")
    if socket:
        if url != "/" or key or not Path(socket).is_socket():
            parser.error(
                "NATIVE_MODEL_SOCKET requires a local socket without a URL or API key"
            )
        url = "http://localhost/v1/"
    parsed = urlsplit(url)
    local = parsed.hostname in ("localhost", "127.0.0.1", "::1")
    if not (
        parsed.hostname
        and (parsed.scheme == "https" or (local and parsed.scheme == "http"))
    ) or (parsed.username or parsed.password or parsed.query or parsed.fragment):
        parser.error(
            "NATIVE_MODEL_BASE_URL must be HTTPS or loopback HTTP without credentials or query"
        )
    if not local and not key:
        parser.error("Missing NATIVE_MODEL_API_KEY")
    if not shutil.which("node") or not 1 <= len(args.model.strip()) <= 100:
        parser.error("Node.js and a model name up to 100 characters are required")
    for name in (
        "PLATFORM_DATABASE_URL",
        "DEEPSEEK_API_KEY",
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
    ):
        os.environ.pop(name, None)
    try:
        asyncio.run(serve(args, url, key, socket))
    except native.LeaseLost as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
