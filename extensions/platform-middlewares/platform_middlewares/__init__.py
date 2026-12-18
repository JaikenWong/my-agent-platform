"""Middlewares injected into a stock DeerFlow Gateway by the platform.

These are loaded through DeerFlow's config-declared extension point
(config.yaml -> extensions.middlewares) and therefore require no change to
DeerFlow itself.

The classes are exposed lazily so that importing the package does not pull in
langchain/langgraph, which keeps the pure-Python helpers importable in
environments where the DeerFlow runtime is not installed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from platform_middlewares.audit import PlatformAuditMiddleware
    from platform_middlewares.authz import PlatformAuthMiddleware
    from platform_middlewares.confirm import PlatformConfirmMiddleware
    from platform_middlewares.quota import PlatformQuotaMiddleware
    from platform_middlewares.tenant_guard import PlatformTenantGuardMiddleware

__all__ = [
    "PlatformAuditMiddleware",
    "PlatformAuthMiddleware",
    "PlatformConfirmMiddleware",
    "PlatformQuotaMiddleware",
    "PlatformTenantGuardMiddleware",
]

_LAZY = {
    "PlatformAuditMiddleware": "platform_middlewares.audit",
    "PlatformAuthMiddleware": "platform_middlewares.authz",
    "PlatformConfirmMiddleware": "platform_middlewares.confirm",
    "PlatformQuotaMiddleware": "platform_middlewares.quota",
    "PlatformTenantGuardMiddleware": "platform_middlewares.tenant_guard",
}


def __getattr__(name: str) -> object:
    module_name = _LAZY.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    return getattr(import_module(module_name), name)
