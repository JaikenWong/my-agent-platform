"""Path B of PlatformConfirmMiddleware: the interrupt, the resume value, the safety rules.

``langgraph.types.interrupt`` is replaced by a fake here so the tests run with or
without the upstream runtime; ``control-plane/tests/e2e`` drives the real one.
"""

from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace

import pytest

from platform_middlewares.confirm import args_digest  # noqa: E402
from tests.test_confirm import PlatformConfirmMiddleware, _Request  # noqa: F401  (installs the stubs)


class _Paused(Exception):
    """Stands in for langgraph's GraphInterrupt."""


@pytest.fixture
def fake_interrupt(monkeypatch: pytest.MonkeyPatch):
    state = SimpleNamespace(answer=None, asked=[])

    def interrupt(value):
        state.asked.append(value)
        if state.answer is None:
            raise _Paused
        return state.answer

    module = ModuleType("langgraph.types")
    module.interrupt = interrupt
    monkeypatch.setitem(sys.modules, "langgraph.types", module)
    return state


def _middleware(verdict: dict | None, **kwargs) -> PlatformConfirmMiddleware:
    mw = PlatformConfirmMiddleware(control_plane_url="http://cp:8080", fail_open=False, **kwargs)

    async def _acheck(request):  # noqa: ARG001
        return verdict

    def _check(request):  # noqa: ARG001
        return verdict

    mw._acheck = _acheck
    mw._check = _check
    return mw


async def _run(mw: PlatformConfirmMiddleware, request) -> tuple[object, list[object]]:
    ran: list[object] = []

    async def handler(req):
        ran.append(req)
        return SimpleNamespace(content="ran", status="success")

    return await mw.awrap_tool_call(request, handler), ran


INTERRUPT_VERDICT = {
    "action": "interrupt",
    "confirmation_id": "c-1",
    "args_digest": args_digest({"cmd": "ls"}),
    "expires_at": "2030-01-01T00:00:00+00:00",
}


def _answer(decision="approve", **overrides) -> dict:
    return {
        "kind": "platform_confirm_decision",
        "confirmation_id": "c-1",
        "tool_call_id": "call-1",
        "decision": decision,
        "args_digest": INTERRUPT_VERDICT["args_digest"],
        "decided_by": "on_alice",
        "message": "rejected by on_alice",
        **overrides,
    }


def test_digest_golden_vectors_match_the_control_plane() -> None:
    assert args_digest({"path": "/a", "n": 1, "u": "中文"}) == "299747433626b5568c6b553ad4258ebe"
    assert args_digest({}) == "44136fa355b3678a1146ad16f7e8649e"
    assert args_digest({"b": [1, 2], "a": None}) == "c5f84d13a25f42c915a0a02ab8e5d18a"


@pytest.mark.asyncio
async def test_interrupt_pauses_before_the_tool_runs(fake_interrupt) -> None:
    mw = _middleware(INTERRUPT_VERDICT)
    ran: list[object] = []

    async def handler(req):
        ran.append(req)

    with pytest.raises(_Paused):
        await mw.awrap_tool_call(_Request(), handler)
    assert ran == []
    (payload,) = fake_interrupt.asked
    assert payload["kind"] == "platform_confirm" and payload["confirmation_id"] == "c-1"
    assert payload["tool_call_id"] == "call-1" and payload["args_digest"] == INTERRUPT_VERDICT["args_digest"]


@pytest.mark.asyncio
async def test_approval_runs_the_tool(fake_interrupt) -> None:
    fake_interrupt.answer = _answer("approve")
    result, ran = await _run(_middleware(INTERRUPT_VERDICT), _Request())
    assert len(ran) == 1 and result.content == "ran"


@pytest.mark.asyncio
async def test_rejection_answers_with_the_reason_and_runs_nothing(fake_interrupt) -> None:
    fake_interrupt.answer = _answer("reject")
    result, ran = await _run(_middleware(INTERRUPT_VERDICT), _Request())
    assert ran == [] and result.status == "error"
    assert result.content == "rejected by on_alice"


@pytest.mark.parametrize(
    "answer",
    [
        "approve",
        {"decision": "approve"},
        _answer("approve", confirmation_id="someone-else"),
        _answer("maybe"),
        _answer("approve", args_digest="0" * 32),
    ],
    ids=["not-a-dict", "no-confirmation-id", "foreign-confirmation", "unknown-decision", "other-digest"],
)
@pytest.mark.asyncio
async def test_anything_but_a_clear_approval_for_this_call_refuses(fake_interrupt, answer) -> None:
    fake_interrupt.answer = answer
    result, ran = await _run(_middleware(INTERRUPT_VERDICT), _Request())
    assert ran == [] and result.status == "error"


@pytest.mark.asyncio
async def test_arguments_changed_after_approval_are_refused(fake_interrupt) -> None:
    fake_interrupt.answer = _answer("approve")
    result, ran = await _run(_middleware(INTERRUPT_VERDICT), _Request(args={"cmd": "rm -rf /"}))
    assert ran == [] and "not the ones the user approved" in result.content


@pytest.mark.asyncio
async def test_path_a_verdicts_still_refuse_without_interrupting(fake_interrupt) -> None:
    mw = _middleware({"action": "await_confirmation", "confirmation_id": "c", "message": "wait for click"})
    result, ran = await _run(mw, _Request())
    assert ran == [] and fake_interrupt.asked == [] and "wait for click" in result.content


def test_capabilities_are_advertised_only_where_a_resume_is_possible() -> None:
    mw = _middleware(None)
    plain = _Request()
    assert mw._capabilities(plain) == ["interrupt"]
    sub = _Request()
    sub.runtime = SimpleNamespace(context={"is_subagent": True})
    assert mw._capabilities(sub) == [], "a sub-agent's graph cannot be resumed by the platform"
    assert _middleware(None, interrupt_enabled=False)._capabilities(plain) == []


def test_request_carries_the_idempotency_key_and_capabilities() -> None:
    payload = _middleware(None)._payload(_Request())
    assert payload["tool_call_id"] == "call-1" and payload["capabilities"] == ["interrupt"]
