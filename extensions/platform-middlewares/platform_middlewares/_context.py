"""Shared helpers for reading the effective platform identity.

The middlewares run inside the DeerFlow process, so DeerFlow's own runtime
context is the authority for "who is calling". We never read the identity
from the model input or from request parameters.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

UNKNOWN_USER_ID = "unknown"


def resolve_effective_user_id(runtime: object) -> str:
    """Return the effective user id for the current run.

    DeerFlow exposes resolve_runtime_user_id(runtime) as the single source of
    truth for tools and middlewares. When the harness is not importable (for
    example in a unit-test environment) we fall back to a fixed marker so the
    middleware degrades to "no extra restriction" rather than failing a run.
    """
    try:
        from deerflow.runtime.user_context import resolve_runtime_user_id
    except Exception:  # pragma: no cover - only outside a DeerFlow process
        return UNKNOWN_USER_ID
    try:
        return str(resolve_runtime_user_id(runtime))
    except Exception:  # pragma: no cover - defensive
        logger.warning("could not resolve the effective user id", exc_info=True)
        return UNKNOWN_USER_ID
