"""Conversation orchestration.

The platform owns the tenant's agent catalogue; DeerFlow owns execution.
This service turns a chat request into the DeerFlow thread + run pair and
extracts the assistant's answer from the final checkpoint.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.deerflow.client import DeerFlowClient, DeerFlowError

logger = logging.getLogger(__name__)

# A refusal at the HTTP stage: the gateway answered before it worked for the
# run, so nothing was spent and the reservation can be returned in full. A
# 5xx, 408/409, a timeout or a connection that broke mid-way is *not* here:
# the runtime may have been working.
REJECTED_BEFORE_DISPATCH = frozenset({400, 401, 403, 404, 405, 413, 415, 422, 429})


class ConversationError(RuntimeError):
    """A conversation could not be completed.

    ``thread_id`` is kept on the error when the thread already existed, so a
    failed run can still be traced back to its runtime events.

    ``dispatched`` says whether the runtime may have worked for the run. It
    decides the budget settlement: an undispatched run costs nothing, a
    dispatched one is settled at its actual (or, unreadable, full) usage.
    """

    def __init__(self, message: str, *, thread_id: str | None = None, dispatched: bool = True) -> None:
        super().__init__(message)
        self.thread_id = thread_id
        self.dispatched = dispatched


def extract_text(content: Any) -> str:
    """Flatten a message content value into plain text.

    DeerFlow message content is either a string or a list of content blocks
    (for example {"type": "text", "text": "..."}).
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return str(content)


def extract_reply(state: dict[str, Any]) -> str | None:
    """Return the last assistant message from a final checkpoint state.

    An assistant message that only carries a tool call has no text of its
    own: the answer the user should see is then the tool's output (for a
    clarification tool that is the question the model asks). So the text of
    the last assistant message wins, and the last tool output is the
    fallback.
    """
    messages = state.get("messages")
    if not isinstance(messages, list):
        return None

    fallback: str | None = None
    for message in reversed(messages):
        if not isinstance(message, dict):
            continue
        role = message.get("role") or message.get("type")
        if role in ("ai", "assistant"):
            text = extract_text(message.get("content"))
            if text.strip():
                return text
            continue
        if role == "tool" and fallback is None:
            text = extract_text(message.get("content"))
            if text.strip():
                fallback = text
    return fallback


async def run_conversation(
    client: DeerFlowClient,
    *,
    agent_name: str,
    message: str,
    thread_id: str | None = None,
) -> dict[str, Any]:
    """Create (or reuse) a thread, run the agent, and return the outcome.

    The agent is selected through DeerFlow's assistant_id, which is how a
    custom agent is named on a run.
    """
    if not message.strip():
        raise ConversationError("message must not be empty", dispatched=False)

    resolved_thread_id = thread_id
    if not resolved_thread_id:
        try:
            thread = await client.create_thread({"metadata": {"platform_agent": agent_name}})
        except DeerFlowError as exc:
            raise ConversationError(f"could not create a thread: {exc}", dispatched=False) from exc
        resolved_thread_id = thread.get("thread_id") or thread.get("id")
        if not resolved_thread_id:
            raise ConversationError("DeerFlow did not return a thread id", dispatched=False)

    payload = {
        "assistant_id": agent_name,
        "input": {"messages": [{"role": "user", "content": message}]},
        "config": {"configurable": {"thread_id": resolved_thread_id}},
    }

    try:
        state = await client.run_wait(resolved_thread_id, payload)
    except DeerFlowError as exc:
        raise ConversationError(
            f"run failed: {exc}",
            thread_id=resolved_thread_id,
            dispatched=exc.status_code not in REJECTED_BEFORE_DISPATCH,
        ) from exc

    # ``/runs/wait`` answers a run that stopped at an interrupt exactly like a
    # finished one (the channel values, no status). Reading the last tool output
    # as the answer would send a half-done task to the user as its result, so
    # the thread is asked whether it is waiting for somebody.
    await _refuse_paused(client, resolved_thread_id)

    status = state.get("status") or "completed"
    error = state.get("error")
    reply = extract_reply(state)

    if status == "error" and not reply:
        raise ConversationError(
            f"run failed: {error or 'unknown error'}", thread_id=resolved_thread_id
        )

    return {
        "thread_id": resolved_thread_id,
        "status": status,
        "reply": reply,
        "error": error,
    }


async def _refuse_paused(client: DeerFlowClient, thread_id: str) -> None:
    try:
        thread = await client.get_thread(thread_id)
    except DeerFlowError:
        logger.warning("could not read thread %s to check for an open interrupt", thread_id, exc_info=True)
        return
    if open_interrupts(thread):
        raise ConversationError(
            "the agent paused to ask for a confirmation, and a synchronous chat has nobody to ask; "
            "start the conversation through a channel run instead",
            thread_id=thread_id,
        )


# --- Pause-aware execution (the queue worker) -------------------------------

# Run statuses of the gateway (``deerflow.runtime.runs.schemas.RunStatus``).
_GATEWAY_RUNNING = frozenset({"pending", "running"})
_GATEWAY_PAUSED = "waiting_for_input"
_GATEWAY_SUCCESS = "success"
# Consecutive failed polls tolerated before the run is given up on.
MAX_POLL_ERRORS = 5


@dataclass(frozen=True, slots=True)
class OpenInterrupt:
    """One thing the thread is waiting on, as the gateway reports it."""

    id: str
    value: dict[str, Any]


@dataclass(slots=True)
class Observation:
    """Where a gateway run stands after a poll.

    ``state`` is ``completed`` or ``paused``; a run that failed raises
    ``ConversationError`` instead, so the caller has one error path.
    """

    state: str
    gateway_status: str
    interrupts: list[OpenInterrupt] = field(default_factory=list)


def open_interrupts(thread: dict[str, Any]) -> list[OpenInterrupt]:
    """The interrupts a thread is waiting on.

    The gateway groups them by task (``{"<task>": [{"id", "value"}]}``); a
    flat list is accepted too, so a small change of the upstream shape does not
    silently turn a pause into a success.
    """
    raw = thread.get("interrupts")
    items: list[Any] = []
    if isinstance(raw, dict):
        for group in raw.values():
            items.extend(group if isinstance(group, list) else [group])
    elif isinstance(raw, list):
        items = raw
    found: list[OpenInterrupt] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        value = item.get("value")
        found.append(OpenInterrupt(id=str(item.get("id") or ""), value=value if isinstance(value, dict) else {}))
    return found


async def ensure_thread(client: DeerFlowClient, *, agent_name: str, thread_id: str | None) -> str:
    """Reuse the conversation's thread or create one."""
    if thread_id:
        return thread_id
    try:
        thread = await client.create_thread({"metadata": {"platform_agent": agent_name}})
    except DeerFlowError as exc:
        raise ConversationError(f"could not create a thread: {exc}", dispatched=False) from exc
    created = thread.get("thread_id") or thread.get("id")
    if not created:
        raise ConversationError("DeerFlow did not return a thread id", dispatched=False)
    return str(created)


def _run_id_of(created: dict[str, Any], thread_id: str) -> str:
    run_id = created.get("run_id") or created.get("id")
    if not run_id:
        raise ConversationError("DeerFlow did not return a run id", thread_id=thread_id)
    return str(run_id)


async def submit_message(client: DeerFlowClient, *, agent_name: str, message: str, thread_id: str) -> str:
    """Start the agent on a thread without waiting; returns the gateway run id."""
    if not message.strip():
        raise ConversationError("message must not be empty", thread_id=thread_id, dispatched=False)
    payload = {
        "assistant_id": agent_name,
        "input": {"messages": [{"role": "user", "content": message}]},
        "config": {"configurable": {"thread_id": thread_id}},
    }
    try:
        created = await client.create_run(thread_id, payload)
    except DeerFlowError as exc:
        raise ConversationError(
            f"run failed: {exc}",
            thread_id=thread_id,
            dispatched=exc.status_code not in REJECTED_BEFORE_DISPATCH,
        ) from exc
    return _run_id_of(created, thread_id)


async def submit_resume(
    client: DeerFlowClient, *, agent_name: str, thread_id: str, resume: dict[str, Any]
) -> str:
    """Continue the paused thread; returns the (new) gateway run id."""
    try:
        created = await client.resume_run(thread_id, assistant_id=agent_name, resume=resume)
    except DeerFlowError as exc:
        raise ConversationError(
            f"could not resume the paused run: {exc}",
            thread_id=thread_id,
            # The run was dispatched before it paused and has used tokens since:
            # a refused resume must not return the reservation.
            dispatched=True,
        ) from exc
    return _run_id_of(created, thread_id)


async def wait_for_run(
    client: DeerFlowClient,
    *,
    thread_id: str,
    run_id: str,
    poll_interval: float,
    timeout: float,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> Observation:
    """Follow a gateway run until it finishes or pauses.

    The status comes from the run record, never from the shape of a response:
    ``waiting_for_input`` is a pause (the interrupts are read from the thread),
    ``success`` is a finish, and anything else that is not still running is a
    failure with the gateway's own words.
    """
    deadline = time.monotonic() + timeout
    errors = 0
    while True:
        try:
            run = await client.get_run(thread_id, run_id)
            errors = 0
        except DeerFlowError as exc:
            errors += 1
            if exc.status_code == 404 or errors >= MAX_POLL_ERRORS:
                raise ConversationError(f"lost track of the run: {exc}", thread_id=thread_id) from exc
            logger.warning("polling run %s failed (%d/%d): %s", run_id, errors, MAX_POLL_ERRORS, exc)
            run = {}

        status = str(run.get("status") or "")
        if status == _GATEWAY_SUCCESS:
            return Observation(state="completed", gateway_status=status)
        if status == _GATEWAY_PAUSED:
            try:
                thread = await client.get_thread(thread_id)
            except DeerFlowError as exc:
                raise ConversationError(
                    f"the run paused but its interrupts could not be read: {exc}", thread_id=thread_id
                ) from exc
            return Observation(state="paused", gateway_status=status, interrupts=open_interrupts(thread))
        if status and status not in _GATEWAY_RUNNING:
            detail = run.get("error") or f"gateway run status {status!r}"
            raise ConversationError(f"run failed: {detail}", thread_id=thread_id)

        if time.monotonic() >= deadline:
            raise ConversationError(
                f"the run did not finish or pause within {timeout:g}s", thread_id=thread_id
            )
        await sleep(poll_interval)


async def collect_outcome(client: DeerFlowClient, *, thread_id: str) -> dict[str, Any]:
    """The answer of a finished run, from the thread's final checkpoint."""
    try:
        thread = await client.get_thread(thread_id)
    except DeerFlowError as exc:
        raise ConversationError(f"could not read the finished run: {exc}", thread_id=thread_id) from exc
    values = thread.get("values")
    state = values if isinstance(values, dict) else {}
    return {
        "thread_id": thread_id,
        "status": "completed",
        "reply": extract_reply(state),
        "error": None,
    }
