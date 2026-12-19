"""Path B against a **real** DeerFlow Gateway (opt-in).

The control plane code under test is the real one (``execute_run``, the
confirmation service and router, the run state machine, the budget ledger on
SQLite). The Gateway is a real upstream app started by
``extensions/platform-middlewares/e2e/gateway_server.py`` in an upstream
checkout's venv, with the real ``PlatformConfirmMiddleware`` and a scripted
model, and the two talk over HTTP. Nothing upstream is modified.

Run with::

    make gateway-confirm-e2e DEERFLOW_SRC=/path/to/deer-flow

Skipped unless ``DEERFLOW_SRC`` points at a checkout whose ``backend/.venv`` has
been synced (``uv sync``) and has this repository's ``platform-middlewares``
installed.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import socket
import subprocess
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import uvicorn
from fastapi import FastAPI
from sqlalchemy import select

from app.config import settings
from app.db import get_session
from app.deerflow.client import DeerFlowClient
from app.models import Agent, BudgetReservation, PendingConfirmation, PlatformRun, PlatformRunEvent, Tenant
from app.routers import confirmations as confirmations_router
from app.services import budget
from app.services import confirmations as confirm_service
from app.services import runs as run_service
from app.workers import runner

SRC = os.environ.get("DEERFLOW_SRC", "")
pytestmark = pytest.mark.skipif(
    not SRC or not (Path(SRC) / "backend" / ".venv").is_dir(),
    reason="set DEERFLOW_SRC to a synced upstream DeerFlow checkout to run the Gateway E2E",
)

TOKEN = "e2e-internal-token"
OWNER = "e2e-owner"
REPO = Path(__file__).resolve().parents[3]
SERVER_FILE = REPO / "extensions" / "platform-middlewares" / "e2e" / "gateway_server.py"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _Card:
    def __init__(self, **kwargs) -> None:
        self.__dict__.update(kwargs)


class _Adapter:
    """Records cards and replies instead of calling Feishu."""

    name = "feishu"

    def __init__(self) -> None:
        self.cards: list[_Card] = []
        self.replies: list[str] = []

    async def send_confirmation_card(self, **kwargs):
        self.cards.append(_Card(**kwargs))
        return f"card-{len(self.cards)}"

    async def reply(self, message, text):  # noqa: ARG002
        self.replies.append(text)
        return "om_reply"


@pytest.fixture
async def stack(ledger_db, tmp_path, monkeypatch):
    """Control plane (check endpoint) + a real Gateway, both on loopback."""
    monkeypatch.setattr(settings, "daily_token_quota", 100_000)
    monkeypatch.setattr(settings, "run_token_reserve", 5_000)
    monkeypatch.setattr(settings, "confirmation_default_mode", "resume")

    adapter = _Adapter()
    monkeypatch.setattr("app.channels.registry.build_channel", lambda name: adapter)

    app = FastAPI()
    app.include_router(confirmations_router.router)

    async def _session():
        async with ledger_db() as session:
            yield session

    app.dependency_overrides[get_session] = _session
    cp_port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=cp_port, log_level="warning"))
    serving = asyncio.create_task(server.serve())
    for _ in range(100):
        if server.started:
            break
        await asyncio.sleep(0.05)
    assert server.started

    processes: list[subprocess.Popen] = []

    async def start_gateway(model: str) -> str:
        backend = Path(SRC) / "backend"
        target = backend / "tests" / "test_platform_gateway_server.py"
        shutil.copy(SERVER_FILE, target)
        port_file = tmp_path / f"port-{model}"
        stop_file = tmp_path / f"stop-{model}"
        env = {
            **os.environ,
            # The upstream virtualenv need not install this checkout's middleware.
            "PYTHONPATH": str(SERVER_FILE.parents[1]),
            "E2E_PORT_FILE": str(port_file),
            "E2E_STOP_FILE": str(stop_file),
            "E2E_MODEL": model,
            "PLATFORM_CONTROL_PLANE_URL": f"http://127.0.0.1:{cp_port}",
            "DEER_FLOW_INTERNAL_AUTH_TOKEN": TOKEN,
            "PATH": f"{Path.home() / '.local' / 'bin'}:{os.environ['PATH']}",
        }
        log = open(tmp_path / f"gateway-{model}.log", "wb")  # noqa: SIM115
        proc = subprocess.Popen(
            ["uv", "run", "pytest", "tests/test_platform_gateway_server.py", "-q", "-x", "-s", "-k", "full"],
            cwd=backend,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        processes.append(proc)
        processes.append(stop_file)  # type: ignore[arg-type]
        deadline = time.monotonic() + 180
        while not port_file.exists():
            if proc.poll() is not None:
                raise AssertionError(f"the Gateway exited early:\n{(tmp_path / f'gateway-{model}.log').read_text()}")
            if time.monotonic() > deadline:
                raise AssertionError("the Gateway did not come up in time")
            await asyncio.sleep(0.3)
        return f"http://127.0.0.1:{port_file.read_text().strip()}"

    yield {"start_gateway": start_gateway, "adapter": adapter, "factory": ledger_db}

    for item in processes:
        if isinstance(item, Path):
            item.write_text("stop")
    for item in processes:
        if isinstance(item, subprocess.Popen):
            try:
                item.wait(timeout=30)
            except subprocess.TimeoutExpired:
                item.kill()
    server.should_exit = True
    await serving
    target = Path(SRC) / "backend" / "tests" / "test_platform_gateway_server.py"
    target.unlink(missing_ok=True)


async def _seed(factory, *, confirmation: dict | None = None):
    async with factory() as session:
        tenant = Tenant(slug="acme", name="acme")
        session.add(tenant)
        await session.commit()
        agent = Agent(
            tenant_id=tenant.id,
            name="lead_agent",
            definition={
                "schema_version": "1.0",
                "name": "lead-agent",
                "system_prompt": "x",
                "confirmation": confirmation or {"tools": ["write_file"], "timeout_seconds": 30},
            },
            deerflow_agent_name="lead_agent",
            status="published",
        )
        session.add(agent)
        await session.commit()
        return tenant.id, agent


async def _queue(factory, tenant_id, agent, *, text="please write the file", trace="e2e-trace") -> uuid.UUID:
    async with factory() as session:
        run = await run_service.submit(
            session,
            tenant_id=tenant_id,
            agent=agent,
            deerflow_user_id=OWNER,
            message=text,
            trace_id=trace,
            channel_context={
                "channel": "feishu",
                "event_id": f"ev-{uuid.uuid4()}",
                "message_id": "om_1",
                "chat_id": "oc_1",
                "chat_type": "p2p",
                "user_id": "on_alice",
                "text": text,
            },
        )
        return run.id


def _client_factory(base_url):
    def build(_owner):
        return DeerFlowClient.for_owner(
            base_url,
            internal_token=TOKEN,
            owner_user_id=OWNER,
            timeout=30,
            run_timeout=60,
            service_email="platform-service@example.com",
            service_password="very-strong-password-123",
        )

    return build


async def _drive(factory, base_url, adapter) -> uuid.UUID | None:
    """A worker: claim the oldest claimable run and take it as far as it goes."""
    async with factory() as session:
        run = await session.scalar(
            select(PlatformRun).where(run_service.claimable()).order_by(PlatformRun.created_at)
        )
        if run is None:
            return None
        run.status = run_service.RUNNING
        run.lease_owner = "e2e-worker"
        await session.commit()
        await runner.execute_run(
            session, run, client_factory=_client_factory(base_url), adapter=adapter, poll_interval=0.1
        )
        return run.id


async def _run(factory, run_id) -> PlatformRun:
    async with factory() as session:
        return await session.scalar(
            select(PlatformRun).where(PlatformRun.id == run_id).execution_options(populate_existing=True)
        )


async def _rows(factory, run_id) -> list[PendingConfirmation]:
    async with factory() as session:
        return list(
            await session.scalars(
                select(PendingConfirmation)
                .where(PendingConfirmation.run_id == run_id)
                .order_by(PendingConfirmation.created_at)
            )
        )


async def _click(factory, row, decision, adapter, *, user="on_alice"):
    async with factory() as session:
        return await confirm_service.decide_from_card(
            session,
            confirmation_id=str(row.id),
            decision=decision,
            action_token=row.action_token,
            operator_user_id=user,
            adapter=adapter,
        )


async def _events(factory, run_id) -> list[str]:
    async with factory() as session:
        rows = await session.scalars(
            select(PlatformRunEvent).where(PlatformRunEvent.run_id == run_id).order_by(PlatformRunEvent.seq)
        )
        return [row.kind for row in rows]


async def _reservation(factory, tenant_id, run_id) -> BudgetReservation:
    async with factory() as session:
        return await budget._by_key(session, tenant_id, budget.run_key(run_id))


async def _tool_messages(base_url, thread_id) -> list[str]:
    client = _client_factory(base_url)(OWNER)
    try:
        thread = await client.get_thread(thread_id)
    finally:
        await client.aclose()
    return [str(m.get("content")) for m in thread["values"]["messages"] if m.get("type") == "tool"]


async def test_pause_approve_resume_same_run(stack) -> None:
    factory, adapter = stack["factory"], stack["adapter"]
    base_url = await stack["start_gateway"]("single")
    tenant_id, agent = await _seed(factory)
    run_id = await _queue(factory, tenant_id, agent)

    await _drive(factory, base_url, adapter)

    paused = await _run(factory, run_id)
    assert paused.status == run_service.PAUSED
    assert paused.lease_owner is None and paused.paused_at is not None
    assert paused.thread_id and paused.deerflow_run_id
    assert adapter.replies == [], "a paused run must not send its half-done state as an answer"
    (row,) = await _rows(factory, run_id)
    assert (row.mode, row.status, row.tool_call_id) == ("resume", "pending", "call_hitl_1")
    assert row.interrupt_id, "the worker binds the gateway's interrupt id to the confirmation"
    assert len(adapter.cards) == 1
    held = await _reservation(factory, tenant_id, run_id)
    assert (held.state, held.outcome) == (budget.RESERVED, budget.OUTCOME_PAUSED)

    outcome = await _click(factory, row, "approve", adapter)
    assert outcome["ok"] is True, outcome
    queued = await _run(factory, run_id)
    assert queued.status == run_service.QUEUED and queued.resume_command
    assert list(queued.resume_command["resume"]) == [row.interrupt_id]

    await _drive(factory, base_url, adapter)

    done = await _run(factory, run_id)
    assert done.status == run_service.SUCCEEDED, done.error
    assert done.thread_id == paused.thread_id, "the same conversation, not a new one"
    assert done.reply == "final answer"
    assert adapter.replies[-1] == "final answer"
    assert "Agent 正在继续" in adapter.replies[0]
    assert "OK" in await _tool_messages(base_url, done.thread_id)
    (row,) = await _rows(factory, run_id)
    assert row.status == "consumed" and row.handed_off_at is not None
    assert len(adapter.cards) == 1, "the replayed check must not send a second card"
    kinds = await _events(factory, run_id)
    assert kinds == ["run.queued", "run.started", "run.paused", "run.resumed", "run.started", "run.succeeded"]
    settled = await _reservation(factory, tenant_id, run_id)
    assert settled.state == budget.SETTLED


async def test_reject_resumes_with_the_reason_and_runs_nothing(stack) -> None:
    factory, adapter = stack["factory"], stack["adapter"]
    base_url = await stack["start_gateway"]("single")
    tenant_id, agent = await _seed(factory)
    run_id = await _queue(factory, tenant_id, agent)
    await _drive(factory, base_url, adapter)
    (row,) = await _rows(factory, run_id)

    await _click(factory, row, "reject", adapter)
    await _drive(factory, base_url, adapter)

    done = await _run(factory, run_id)
    assert done.status == run_service.SUCCEEDED
    messages = await _tool_messages(base_url, done.thread_id)
    assert len(messages) == 1 and "NOT executed" in messages[0] and "on_alice rejected it" in messages[0]
    assert "OK" not in messages


async def test_timeout_is_a_delivered_rejection(stack) -> None:
    factory, adapter = stack["factory"], stack["adapter"]
    base_url = await stack["start_gateway"]("single")
    tenant_id, agent = await _seed(factory)
    run_id = await _queue(factory, tenant_id, agent)
    await _drive(factory, base_url, adapter)
    (row,) = await _rows(factory, run_id)

    async with factory() as session:
        stale = await session.get(PendingConfirmation, row.id)
        stale.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    async with factory() as session:
        assert await confirm_service.sweep(session) == 1
    assert (await _run(factory, run_id)).status == run_service.QUEUED

    late = await _click(factory, row, "approve", adapter)
    assert late["ok"] is False

    await _drive(factory, base_url, adapter)
    done = await _run(factory, run_id)
    assert done.status == run_service.SUCCEEDED
    (final,) = await _rows(factory, run_id)
    assert final.status == "expired" and final.decided_by == "timeout"
    (message,) = await _tool_messages(base_url, done.thread_id)
    assert "NOT executed" in message and "rejected it automatically" in message


async def test_only_the_original_speaker_can_click(stack) -> None:
    factory, adapter = stack["factory"], stack["adapter"]
    base_url = await stack["start_gateway"]("single")
    tenant_id, agent = await _seed(factory)
    run_id = await _queue(factory, tenant_id, agent)
    await _drive(factory, base_url, adapter)
    (row,) = await _rows(factory, run_id)

    stranger = await _click(factory, row, "approve", adapter, user="on_mallory")
    assert stranger["ok"] is False
    assert (await _run(factory, run_id)).status == run_service.PAUSED


async def test_parallel_tool_calls_pause_on_two_interrupts_and_resume_together(stack) -> None:
    factory, adapter = stack["factory"], stack["adapter"]
    base_url = await stack["start_gateway"]("two_target")
    tenant_id, agent = await _seed(factory)
    run_id = await _queue(factory, tenant_id, agent)

    await _drive(factory, base_url, adapter)

    assert (await _run(factory, run_id)).status == run_service.PAUSED
    rows = await _rows(factory, run_id)
    assert sorted(r.tool_call_id for r in rows) == ["call_hitl_1", "call_hitl_2"]
    assert len({r.interrupt_id for r in rows}) == 2 and all(r.interrupt_id for r in rows)
    assert len(adapter.cards) == 2

    first, second = sorted(rows, key=lambda r: r.tool_call_id)
    await _click(factory, first, "approve", adapter)
    assert (await _run(factory, run_id)).status == run_service.PAUSED, "one answer of two does not resume"
    await _click(factory, second, "reject", adapter)
    assert (await _run(factory, run_id)).status == run_service.QUEUED

    await _drive(factory, base_url, adapter)
    done = await _run(factory, run_id)
    assert done.status == run_service.SUCCEEDED, done.error
    messages = await _tool_messages(base_url, done.thread_id)
    assert sorted("OK" if m == "OK" else "rejected" for m in messages) == ["OK", "rejected"]
    assert len(adapter.cards) == 2


async def test_two_pauses_in_one_run(stack) -> None:
    factory, adapter = stack["factory"], stack["adapter"]
    base_url = await stack["start_gateway"]("two_step")
    tenant_id, agent = await _seed(factory)
    run_id = await _queue(factory, tenant_id, agent)

    await _drive(factory, base_url, adapter)
    (first,) = await _rows(factory, run_id)
    await _click(factory, first, "approve", adapter)
    await _drive(factory, base_url, adapter)
    assert (await _run(factory, run_id)).status == run_service.PAUSED, "the second tool call pauses again"
    rows = await _rows(factory, run_id)
    assert [r.tool_call_id for r in rows] == ["call_hitl_1", "call_hitl_2"]
    second = rows[1]
    assert second.interrupt_id and second.interrupt_id != first.interrupt_id
    await _click(factory, second, "approve", adapter)
    await _drive(factory, base_url, adapter)

    done = await _run(factory, run_id)
    assert done.status == run_service.SUCCEEDED, done.error
    assert (await _tool_messages(base_url, done.thread_id)).count("OK") == 2
    assert len(adapter.cards) == 2
    kinds = await _events(factory, run_id)
    assert kinds.count("run.paused") == 2 and kinds.count("run.resumed") == 2


async def test_a_message_of_the_same_conversation_waits_behind_the_pause(stack) -> None:
    factory, adapter = stack["factory"], stack["adapter"]
    base_url = await stack["start_gateway"]("single")
    tenant_id, agent = await _seed(factory)
    run_id = await _queue(factory, tenant_id, agent)
    await _drive(factory, base_url, adapter)
    paused = await _run(factory, run_id)

    async with factory() as session:
        blocker = await run_service.blocking_run(session, tenant_id=tenant_id, thread_id=paused.thread_id)
        assert blocker is not None and blocker.id == run_id
        later = await run_service.submit(
            session,
            tenant_id=tenant_id,
            agent=agent,
            deerflow_user_id=OWNER,
            message="hello again",
            thread_id=paused.thread_id,
            after_run_id=blocker.id,
        )
    assert await _drive(factory, base_url, adapter) is None, "the second message waits while the first is paused"

    (row,) = await _rows(factory, run_id)
    await _click(factory, row, "approve", adapter)
    assert await _drive(factory, base_url, adapter) == run_id
    assert (await _run(factory, run_id)).status == run_service.SUCCEEDED
    async with factory() as session:
        claimable = list(await session.scalars(select(PlatformRun.id).where(run_service.claimable())))
    assert claimable == [later.id]
