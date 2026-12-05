"""Tenant -> DeerFlow user id mapping."""

from __future__ import annotations

import hashlib
import re

from app.identity import build_deerflow_user_id, make_safe_user_id

UNSAFE = re.compile(r"[^A-Za-z0-9_\-]")


def _reference(raw: str) -> str:
    """Independent reimplementation of DeerFlow's make_safe_user_id."""
    sanitized = UNSAFE.sub("-", raw)
    if sanitized == raw:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return f"{sanitized}-{digest}"


def test_safe_ids_pass_through_unchanged() -> None:
    assert make_safe_user_id("abc-123_x") == "abc-123_x"


def test_unsafe_ids_get_a_digest_suffix() -> None:
    raw = "tenant:user"
    result = make_safe_user_id(raw)
    assert result.startswith("tenant-user-")
    assert len(result) == len("tenant-user-") + 16


def test_distinct_inputs_never_share_a_bucket() -> None:
    a = make_safe_user_id("tenant:user")
    b = make_safe_user_id("tenant:user2")
    assert a != b


def test_build_deerflow_user_id_is_deterministic() -> None:
    first = build_deerflow_user_id("acme", "u1", namespace="platform")
    second = build_deerflow_user_id("acme", "u1", namespace="platform")
    assert first == second


def test_build_deerflow_user_id_separates_tenants() -> None:
    a = build_deerflow_user_id("acme", "u1", namespace="platform")
    b = build_deerflow_user_id("globex", "u1", namespace="platform")
    assert a != b


def test_build_deerflow_user_id_matches_the_deerflow_algorithm() -> None:
    raw = "platform:acme:u1"
    assert build_deerflow_user_id("acme", "u1", namespace="platform") == _reference(raw)


def test_empty_parts_are_rejected() -> None:
    import pytest

    with pytest.raises(ValueError):
        build_deerflow_user_id("", "u1", namespace="platform")
    with pytest.raises(ValueError):
        build_deerflow_user_id("acme", "", namespace="platform")
