"""Tenant -> DeerFlow user identity mapping.

DeerFlow scopes every user-owned resource (agent definitions, memory,
uploads, sub-agent directories) by a user_id string with the charset
[A-Za-z0-9_-]. A platform tenant is therefore mapped onto DeerFlow as a
single user bucket.

The canonical implementation of the normalisation lives in DeerFlow
(deerflow.config.paths.make_safe_user_id). We import it when the DeerFlow
package is installed so the two never drift; the local fallback below is a
byte-for-byte reimplementation used only for standalone builds, and
tests/test_identity.py pins both against the same fixtures.
"""

from __future__ import annotations

import hashlib
import re

_UNSAFE_USER_ID_CHAR_RE = re.compile(r"[^A-Za-z0-9_\-]")
_SAFE_USER_ID_DIGEST_HEX_LEN = 16
# DeerFlow stores user_id as VARCHAR(64) on threads_meta, agents and
# related tables. A longer value makes POST /api/threads fail with 500.
DEERFLOW_USER_ID_MAX_LEN = 64
_HASHED_ID_PREFIX_MAX_LEN = 16


def _fallback_make_safe_user_id(raw: str) -> str:
    """Mirror of DeerFlow's make_safe_user_id.

    Unsafe characters become "-"; when the substitution was lossy a short
    sha256 digest is appended so two distinct inputs never share a bucket.
    """
    if not raw:
        raise ValueError("user_id must be a non-empty string.")
    sanitized = _UNSAFE_USER_ID_CHAR_RE.sub("-", raw)
    if sanitized == raw:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:_SAFE_USER_ID_DIGEST_HEX_LEN]
    return f"{sanitized}-{digest}"


try:  # pragma: no cover - exercised only where DeerFlow is installed
    from deerflow.config.paths import make_safe_user_id as _deerflow_make_safe_user_id
except Exception:  # pragma: no cover
    make_safe_user_id = _fallback_make_safe_user_id
    USING_DEERFLOW_IMPLEMENTATION = False
else:
    make_safe_user_id = _deerflow_make_safe_user_id
    USING_DEERFLOW_IMPLEMENTATION = True


def build_deerflow_user_id(tenant_id: str, user_id: str, *, namespace: str) -> str:
    """Derive the DeerFlow user id for a platform (tenant, user) pair.

    The raw composite is "{namespace}:{tenant_id}:{user_id}". The colon is
    outside DeerFlow's safe charset, so the result always carries a digest
    suffix -- that is intentional and keeps distinct composites in distinct
    buckets.
    """
    if not tenant_id:
        raise ValueError("tenant_id must be a non-empty string.")
    if not user_id:
        raise ValueError("user_id must be a non-empty string.")
    raw = f"{namespace}:{tenant_id}:{user_id}"
    return fit_deerflow_user_id(make_safe_user_id(raw), raw=raw, namespace=namespace)


def fit_deerflow_user_id(safe_id: str, *, raw: str, namespace: str) -> str:
    """Keep a mapped id inside DeerFlow's VARCHAR(64) user_id columns.

    Ids that already fit stay unchanged, so existing short buckets
    (for example ``platform-acme-alice-<digest>``) keep their threads
    and published agents. Longer ids -- typically a Feishu tenant UUID
    plus union_id -- collapse to ``{namespace}-{sha256}`` and still
    stay unique and deterministic.
    """
    if len(safe_id) <= DEERFLOW_USER_ID_MAX_LEN:
        return safe_id
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    prefix = make_safe_user_id(namespace) if namespace else "u"
    if len(prefix) > _HASHED_ID_PREFIX_MAX_LEN:
        prefix = hashlib.sha256(prefix.encode("utf-8")).hexdigest()[:_HASHED_ID_PREFIX_MAX_LEN]
    hash_len = DEERFLOW_USER_ID_MAX_LEN - len(prefix) - 1
    if hash_len < 16:
        return digest[:DEERFLOW_USER_ID_MAX_LEN]
    return f"{prefix}-{digest[:hash_len]}"
