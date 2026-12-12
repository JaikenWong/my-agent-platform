"""The run's own stream: numbered steps, and a watermark to resume from.

This is the second slice of ADR-0008. The queue freed the run from the
request; this frees a *reader* from the connection. The client keeps the
last sequence it saw and asks for everything after it, so a dropped
connection resumes without replaying or losing a step.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from app.models import PlatformRunEvent
from app.services import runs as run_service


class _StreamSession:
    """A session that stores events and answers the two queries they need."""

    def __init__(self, events=None):
        self.events: list[PlatformRunEvent] = list(events or [])
        self.added: list[object] = []
        self.commits = 0
        self.rows: list[object] = []

    async def scalars(self, statement):
        text = str(statement)
        rows = self.events
        # The window is always "seq greater than the watermark".
        marker = "run_events.seq >"
        if marker in text:
            after = _after_from(statement)
            rows = [row for row in rows if row.seq > after]
        return sorted(rows, key=lambda row: row.seq)

    async def scalar(self, statement):
        if "max(" in str(statement).lower():
            seen = [row.seq for row in self.events]
            return max(seen) if seen else None
        return self.rows[0] if self.rows else None

    def add(self, row):
        self.added.append(row)
        if isinstance(row, PlatformRunEvent):
            self.events.append(row)

    async def commit(self):
        self.commits += 1


def _after_from(statement) -> int:
    """Pull the watermark out of the compiled statement's parameters."""
    for value in (statement.compile().params or {}).values():
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return 0


def _run(**overrides) -> SimpleNamespace:
    values = {
        "id": "run-1",
        "agent_name": "agent-x",
        "thread_id": None,
        "status": run_service.RUNNING,
        "reply": None,
        "error": None,
        "lease_owner": "worker-1",
        "lease_expires_at": None,
        "updated_at": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _event(seq: int, kind: str = "run.started", **payload) -> PlatformRunEvent:
    row = PlatformRunEvent(run_id="run-1", seq=seq, kind=kind, payload=payload)
    row.created_at = datetime.now(UTC)
    return row


# --- appending ------------------------------------------------------------


async def test_the_first_step_is_numbered_one() -> None:
    session = _StreamSession()
    row = await run_service.append_event(session, _run(), "run.queued", chars=3)

    assert row.seq == 1
    assert row.kind == "run.queued"
    assert row.payload == {"chars": 3}


async def test_the_numbers_stay_dense_and_in_order() -> None:
    session = _StreamSession()

    await run_service.append_event(session, _run(), "run.queued")
    await run_service.append_event(session, _run(), "run.started")
    await run_service.append_event(session, _run(), "run.succeeded")

    assert [row.seq for row in session.events] == [1, 2, 3]
    assert session.commits == 3


async def test_a_succeeded_step_carries_the_answer() -> None:
    """A client that only follows the stream does not fetch the run again."""
    session = _StreamSession()
    run = _run()

    await run_service.mark_succeeded(session, run, reply="答案", thread_id="th-1")

    step = session.events[-1]
    assert step.kind == "run.succeeded"
    assert step.payload["reply"] == "答案"
    assert step.payload["thread_id"] == "th-1"
    assert run.status == run_service.SUCCEEDED


async def test_a_failed_step_carries_the_reason() -> None:
    session = _StreamSession()
    run = _run()

    await run_service.mark_failed(session, run, error="gateway said 500")

    step = session.events[-1]
    assert step.kind == "run.failed"
    assert step.payload["error"] == "gateway said 500"


async def test_an_interrupted_step_says_it_will_not_be_replayed() -> None:
    session = _StreamSession()
    run = _run(status=run_service.RUNNING)

    await run_service.mark_interrupted(session, run, reason="the lease expired")

    step = session.events[-1]
    assert step.kind == "run.interrupted"
    assert step.payload["reason"] == "the lease expired"
    assert run.status == run_service.INTERRUPTED


async def test_the_state_and_its_step_land_in_the_same_commit() -> None:
    """The stream must never describe a state the row does not have."""
    session = _StreamSession()
    run = _run()

    await run_service.mark_succeeded(session, run, reply="ok", thread_id=None)

    assert session.commits == 1
    assert run.status == run_service.SUCCEEDED
    assert session.events[-1].kind == "run.succeeded"


# --- reading with a watermark --------------------------------------------


async def test_reading_from_zero_returns_everything_in_order() -> None:
    session = _StreamSession([_event(1), _event(2), _event(3)])

    rows = await run_service.list_events(session, "run-1", after=0)

    assert [row.seq for row in rows] == [1, 2, 3]


async def test_a_watermark_skips_what_the_client_already_saw() -> None:
    session = _StreamSession([_event(1), _event(2), _event(3), _event(4)])

    rows = await run_service.list_events(session, "run-1", after=2)

    assert [row.seq for row in rows] == [3, 4]


async def test_the_window_reports_that_another_page_exists() -> None:
    session = _StreamSession([_event(seq) for seq in (1, 2, 3)])

    window, watermark, more = await run_service.event_window(session, "run-1", limit=2)

    assert [row.seq for row in window] == [1, 2]
    assert watermark == 2
    assert more is True


async def test_the_last_page_says_there_is_no_more() -> None:
    session = _StreamSession([_event(seq) for seq in (1, 2)])

    window, watermark, more = await run_service.event_window(session, "run-1", limit=5)

    assert [row.seq for row in window] == [1, 2]
    assert watermark == 2
    assert more is False


async def test_an_empty_page_keeps_the_watermark_the_client_had() -> None:
    """Nothing new is not the same as "start over"."""
    session = _StreamSession([_event(1)])

    window, watermark, more = await run_service.event_window(session, "run-1", after=7)

    assert window == []
    assert watermark == 7
    assert more is False


async def test_an_oversized_page_request_is_cut_to_the_ceiling() -> None:
    """A page cannot be made arbitrarily large by the caller.

    The ceiling also has to keep the probe row: clamping limit + 1 would eat
    it and report "no more" on a page that was simply cut.
    """
    session = _StreamSession([_event(seq) for seq in range(1, 1002)])

    window, watermark, more = await run_service.event_window(session, "run-1", limit=5000)

    assert len(window) == 1000
    assert watermark == 1000
    assert more is True


async def test_reading_the_whole_run_end_to_end() -> None:
    """Three pages, each continuing where the previous one stopped."""
    session = _StreamSession([_event(seq) for seq in range(1, 8)])
    seen: list[int] = []
    cursor = 0

    for _ in range(10):
        window, cursor, more = await run_service.event_window(session, "run-1", after=cursor, limit=3)
        seen.extend(row.seq for row in window)
        if not more:
            break

    assert seen == [1, 2, 3, 4, 5, 6, 7]
