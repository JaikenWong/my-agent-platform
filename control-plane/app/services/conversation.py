"""Conversation orchestration.

The platform owns the tenant's agent catalogue; DeerFlow owns execution.
This service turns a chat request into the DeerFlow thread + run pair and
extracts the assistant's answer from the final checkpoint.
"""

from __future__ import annotations

from typing import Any

from app.deerflow.client import DeerFlowClient, DeerFlowError


class ConversationError(RuntimeError):
    """A conversation could not be completed.

    ``thread_id`` is kept on the error when the thread already existed, so a
    failed run can still be traced back to its runtime events.
    """

    def __init__(self, message: str, *, thread_id: str | None = None) -> None:
        super().__init__(message)
        self.thread_id = thread_id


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
        raise ConversationError("message must not be empty")

    resolved_thread_id = thread_id
    if not resolved_thread_id:
        try:
            thread = await client.create_thread({"metadata": {"platform_agent": agent_name}})
        except DeerFlowError as exc:
            raise ConversationError(f"could not create a thread: {exc}") from exc
        resolved_thread_id = thread.get("thread_id") or thread.get("id")
        if not resolved_thread_id:
            raise ConversationError("DeerFlow did not return a thread id")

    payload = {
        "assistant_id": agent_name,
        "input": {"messages": [{"role": "user", "content": message}]},
        "config": {"configurable": {"thread_id": resolved_thread_id}},
    }

    try:
        state = await client.run_wait(resolved_thread_id, payload)
    except DeerFlowError as exc:
        raise ConversationError(f"run failed: {exc}", thread_id=resolved_thread_id) from exc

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
