"""Build the configured identity provider."""

from __future__ import annotations

from app.config import settings
from app.auth.base import IdentityProvider
from app.auth.dev import DevProvider
from app.auth.feishu import FeishuProvider
from app.auth.oidc import OidcProvider


def build_provider() -> IdentityProvider:
    """Return the provider the deployment is configured to use."""
    name = (settings.identity_provider or "dev").strip().lower()
    if name in ("", "dev", "none", "headers"):
        return DevProvider()
    if name == "feishu":
        return FeishuProvider(
            app_id=settings.feishu_app_id,
            app_secret=settings.feishu_app_secret,
            authorize_endpoint=settings.feishu_authorize_endpoint,
            api_base=settings.feishu_api_base,
            scope=settings.feishu_scope,
            timeout=settings.deerflow_timeout_seconds,
        )
    if name == "oidc":
        return OidcProvider(
            issuer=settings.oidc_issuer,
            client_id=settings.oidc_client_id,
            client_secret=settings.oidc_client_secret,
            scope=settings.oidc_scope,
            timeout=settings.deerflow_timeout_seconds,
        )
    raise ValueError("unknown identity provider: " + repr(name))
