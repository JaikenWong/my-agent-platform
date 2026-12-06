"""Identity providers for the platform's own edge.

The platform authenticates the human at its own edge and then acts on
their behalf when it calls DeerFlow. Which identity provider does that is
a deployment decision, so the platform talks to an interface instead of to
one vendor:

    dev     the placeholder headers, for local development only
    feishu  a Feishu (Lark) enterprise application, via its OAuth code flow

DeerFlow never sees any of this: the platform keeps the user identity and
calls the gateway with the shared internal token, so no upstream change is
involved.
"""

from app.auth.base import ExternalIdentity, IdentityError, IdentityProvider
from app.auth.factory import build_provider
from app.auth.feishu import FeishuProvider
from app.auth.session import (
    create_session,
    delete_session,
    load_session,
    new_state,
    state_matches,
)

__all__ = [
    "ExternalIdentity",
    "FeishuProvider",
    "IdentityError",
    "IdentityProvider",
    "build_provider",
    "create_session",
    "delete_session",
    "load_session",
    "new_state",
    "state_matches",
]
