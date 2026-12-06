"""Identity providers for the platform's own edge.

The platform authenticates the human at its own edge and then acts on
their behalf when it calls DeerFlow. Which identity provider does that is
a deployment decision, so the platform talks to an interface instead of to
one vendor:

    dev     the placeholder headers, for local development only
    feishu  a Feishu (Lark) enterprise application, via its OAuth code flow
    oidc    any standard OpenID Connect provider (Keycloak and friends)

DeerFlow never sees any of this: the platform keeps the user identity and
calls the gateway with the shared internal token, so no upstream change is
involved.
"""

from app.auth.base import ExternalIdentity, IdentityError, IdentityProvider
from app.auth.dev import DevProvider
from app.auth.factory import build_provider
from app.auth.feishu import FeishuProvider
from app.auth.oidc import OidcProvider
from app.auth.roles import ROLE_ADMIN, ROLE_MEMBER, ROLE_OWNER, can, normalise, role_from_claims
from app.auth.session import (
    SESSION_COOKIE,
    STATE_COOKIE,
    create_session,
    delete_session,
    issue_state,
    load_session,
    pkce_challenge,
    read_state,
)

__all__ = [
    "ExternalIdentity",
    "FeishuProvider",
    "IdentityError",
    "IdentityProvider",
    "OidcProvider",
    "ROLE_ADMIN",
    "ROLE_MEMBER",
    "ROLE_OWNER",
    "SESSION_COOKIE",
    "STATE_COOKIE",
    "build_provider",
    "can",
    "create_session",
    "delete_session",
    "issue_state",
    "load_session",
    "normalise",
    "pkce_challenge",
    "read_state",
    "role_from_claims",
]
