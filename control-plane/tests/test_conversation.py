"""Reply extraction from a DeerFlow final checkpoint state."""

from __future__ import annotations

from app.services.conversation import extract_reply, extract_text


def test_plain_string_content() -> None:
    assert extract_text("hello") == "hello"


def test_content_block_list_is_flattened() -> None:
    content = [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]
    assert extract_text(content) == "ab"


def test_none_content_is_empty() -> None:
    assert extract_text(None) == ""


def test_last_assistant_message_wins() -> None:
    state = {
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "first"},
            {"role": "assistant", "content": "second"},
        ]
    }
    assert extract_reply(state) == "second"


def test_user_messages_are_not_returned() -> None:
    state = {"messages": [{"role": "user", "content": "hi"}]}
    assert extract_reply(state) is None


def test_missing_messages_yields_none() -> None:
    assert extract_reply({}) is None
    assert extract_reply({"messages": "not-a-list"}) is None


def test_blank_assistant_message_is_skipped() -> None:
    state = {
        "messages": [
            {"role": "assistant", "content": "   "},
            {"role": "assistant", "content": "real answer"},
        ]
    }
    assert extract_reply(state) == "real answer"
