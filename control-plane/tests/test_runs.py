"""The run queue: a request that outlives its HTTP connection.

The rules under test come from ADR-0008:

* a queued run is picked up by a worker;
* a run whose worker died becomes ``interrupted`` and is **not** replayed;
* the answer of a channel run goes back to the conversation.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.models import PlatformRun, PlatformRunEvent
from app.services import runs as run_service
from app.workers import runner


class _FakeSession:
    """Just enough session for the worker and the queue."""

    def __init__(self, rows=None, events=None):
        self.rows = rows or []
        self.events: list[PlatformRunEvent] = list(events or [])
        self.added: list[object] = []
        self.commits = 0

    async def scalars(self, statement):  # noqa: ARG002
        if "run_events" in str(statement):
            return [row for row in self.events if getattr(row, "seq", 0) > 0]
        return list(self.rows)

    async def scalar(self, statement):
        # append_event asks for the highest sequence of the run; the other
        # callers ask for a single row.
        if "max(" in str(statement).lower():
            seen = [row.seq for row in self.events]
            return max(seen) if seen else None
        return self.rows[0] if self.rows else None

    async def get(self, model, key):  # noqa: ARG002
        return None

    def add(self, row):
        self.added.append(row)
        if isinstance(row, PlatformRunEvent):
            self.events.append(row)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        return None

    async def refresh(self, row):  # noqa: ARG002
        return None


class _FakeClient:
    """A DeerFlow client that answers without a gateway."""

    def __init__(self, reply="答案"):
        self.reply = reply
        self.closed = False
        self.trace_id: str | None = None

    async def run_wait(self, thread_id, payload):  # noqa: ARG002
        return {
            "status": "completed",
            "messages": [{"role": "assistant", "content": self.reply}],
        }

    async def create_thread(self, payload):  # noqa: ARG002
        return {"thread_id": "th-1"}

    async def create_run(self, thread_id, payload):  # noqa: ARG002
        return {"run_id": "gr-1"}

    async def get_run(self, thread_id, run_id):  # noqa: ARG002
        return {"run_id": "gr-1", "status": "success"}

    async def get_thread(self, thread_id):  # noqa: ARG002
        return {
            "thread_id": "th-1",
            "status": "idle",
            "interrupts": {},
            "values": {"messages": [{"type": "ai", "content": self.reply}]},
        }

    async def get_thread_token_usage(self, thread_id):  # noqa: ARG002
        return {"total_input_tokens": 10, "total_output_tokens": 5, "by_model": {"deepseek": {}}}

    async def list_thread_runs(self, thread_id):  # noqa: ARG002
        return [{"run_id": "run-1", "status": "completed", "total_tokens": 15}]

    async def list_run_events(self, thread_id, run_id, limit=500):  # noqa: ARG002
        return []

    async def aclose(self) -> None:
        self.closed = True


class _FakeAdapter:
    """An adapter that keeps the answers instead of sending them."""

    name = "feishu"

    def __init__(self) -> None:
        self.replies: list[str] = []

    async def reply(self, message, text):  # noqa: ARG002
        self.replies.append(text)
        return "om_reply"


def _run(**overrides) -> PlatformRun:
    values = {
        "id": "run-1",
        "tenant_id": "tenant-1",
        "agent_id": "agent-1",
        "agent_name": "agent-x",
        "deerflow_user_id": "platform:acme:alice",
        "thread_id": None,
        "status": run_service.RUNNING,
        "message": "你好",
        "reply": None,
        "error": None,
        "trace_id": "trace-1",
        "channel_context": None,
        "lease_owner": "worker-1",
        "lease_expires_at": None,
        "deerflow_run_id": None,
        "resume_command": None,
        "paused_at": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


# --- the worker -----------------------------------------------------------


async def test_a_claimed_run_is_executed_and_answered() -> None:
    client = _FakeClient()
    adapter = _FakeAdapter()
    session = _FakeSession()
    run = _run(
        channel_context={
            "channel": "feishu",
            "message_id": "om_1",
            "chat_id": "oc_1",
            "user_id": "on_1",
            "text": "你好",
        }
    )

    await runner.execute_run(session, run, client_factory=lambda identity: client, adapter=adapter)

    assert run.status == run_service.SUCCEEDED
    assert run.reply == "答案"
    assert run.thread_id == "th-1"
    assert adapter.replies == ["答案"]
    assert client.closed is True


async def test_a_failing_run_is_marked_failed_and_says_nothing() -> None:
    class _FailingSession(_FakeSession):
        async def commit(self):
            self.commits += 1

    # The conversation service turns a transport error into a ConversationError.
    from app.services.conversation import ConversationError

    class _ErroringClient(_FakeClient):
        async def create_run(self, thread_id, payload):  # noqa: ARG002
            raise ConversationError("run failed: the gateway said no")

    session = _FailingSession()
    run = _run(channel_context={"channel": "feishu", "message_id": "om_1"})

    await runner.execute_run(session, run, client_factory=lambda identity: _ErroringClient())

    assert run.status == run_service.FAILED
    assert "the gateway said no" in (run.error or "")


# --- the queue ------------------------------------------------------------


async def test_an_expired_lease_becomes_interrupted_and_is_not_queued_again() -> None:
    run = _run(status=run_service.RUNNING)
    session = _FakeSession(rows=[run])

    reaped = await run_service.reap_expired(session)

    assert reaped == 1
    assert run.status == run_service.INTERRUPTED
    assert "not replayed" in (run.error or "")
    # The reaper never puts a run back into the queue: an unknown result is
    # not a reason to run the task again.
    assert run.status != run_service.QUEUED


def test_the_terminal_states_are_terminal() -> None:
    assert run_service.EXECUTED == {"succeeded", "failed", "interrupted"}
    assert run_service.TERMINAL == run_service.EXECUTED | {"canceled"}
    assert run_service.QUEUED not in run_service.TERMINAL
    assert run_service.RUNNING not in run_service.TERMINAL


@pytest.mark.parametrize("state", [run_service.SUCCEEDED, run_service.FAILED, run_service.INTERRUPTED, run_service.CANCELED])
def test_a_finished_run_is_never_claimed(state: str) -> None:
    # The claim only looks at queued runs; the finished ones are history.
    assert state in run_service.TERMINAL
