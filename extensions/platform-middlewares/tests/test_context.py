"""Identity resolution helper."""

from __future__ import annotations

from platform_middlewares._context import UNKNOWN_USER_ID, resolve_effective_user_id


def test_unknown_marker_when_deerflow_is_absent() -> None:
    """Outside a DeerFlow process the helper must degrade, not raise."""
    assert resolve_effective_user_id(object()) == UNKNOWN_USER_ID


def test_unknown_marker_is_a_stable_string() -> None:
    assert isinstance(UNKNOWN_USER_ID, str)
    assert UNKNOWN_USER_ID
