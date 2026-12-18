"""Control plane configuration.

Every value can be overridden by an environment variable with the
PLATFORM_ prefix, e.g. PLATFORM_DEERFLOW_BASE_URL.
"""

from __future__ import annotations

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PLATFORM_", env_file=".env", extra="ignore")

    # --- Identity -----------------------------------------------------------
    # Signing key for the internal JWT the platform issues to DeerFlow.
    # Must match DeerFlow's AUTH_JWT_SECRET.
    jwt_secret: str = Field(default="", description="Shared with DeerFlow's AUTH_JWT_SECRET")
    token_ttl_seconds: int = 300

    # --- Datastore ----------------------------------------------------------
    database_url: str = Field(default="postgresql+asyncpg://platform:platform@localhost:5432/platform")

    # --- DeerFlow -----------------------------------------------------------
    deerflow_base_url: str = Field(default="http://localhost:2026")
    deerflow_timeout_seconds: float = 30.0
    # A run waits for the agent to finish. A real task (tools plus a sandbox)
    # runs for minutes, so the run gets its own budget: with the CRUD
    # timeout the platform would give up while the gateway is still working,
    # and the answer, the usage and the trace would all be lost.
    deerflow_run_timeout_seconds: float = 600.0
    # DeerFlow's /api/agents surface is gated by agents_api.enabled.
    deerflow_agents_api_enabled: bool = Field(
        default=True,
        description="Fail fast on startup when the DeerFlow agents API is disabled.",
    )
    # Service account used only to hold the CSRF cookie that DeerFlow's
    # double-submit protection requires on every state-changing route.
    deerflow_service_email: str = Field(default="platform-service@my-agent-platform.local")
    deerflow_service_password: str = Field(default="")
    # Administrator account for the catalog APIs (models, MCP, skills).
    # DeerFlow only lets the first admin be created through /initialize, so
    # the platform creates it on a fresh deployment and logs in with it.
    deerflow_admin_email: str = Field(default="platform-admin@my-agent-platform.local")
    deerflow_admin_password: str = Field(default="")

    # --- Identity mapping ---------------------------------------------------
    user_id_namespace: str = Field(default="platform", description="Prefix for derived DeerFlow user ids.")

    # --- Identity provider -------------------------------------------------
    identity_provider: str = Field(
        default="dev",
        description="Who authenticates the user at the platform edge: dev | feishu.",
    )
    public_url: str = Field(
        default="",
        description="The URL the browser uses to reach the platform. Used to build the callback URL.",
    )
    session_ttl_seconds: int = Field(default=8 * 3600, ge=300, le=7 * 24 * 3600)
    admin_subjects: str = Field(
        default="",
        description="Comma separated external subjects that become platform owners.",
    )
    skill_review_allow_self_approval: bool = Field(
        default=False,
        description="Whether the person who submitted a skill may also approve it (R-2.9). Off by default.",
    )
    feishu_app_id: str = Field(default="", description="The Feishu application id (cli_xxx).")
    feishu_app_secret: str = Field(default="", description="The Feishu application secret.")
    feishu_authorize_endpoint: str = Field(
        default="https://open.feishu.cn/open-apis/authen/v1/authorize"
    )
    feishu_api_base: str = Field(default="https://open.feishu.cn")
    feishu_scope: str = Field(default="", description="Space separated Feishu scopes to request.")
    feishu_redirect_uri: str = Field(
        default="",
        description="The callback URL registered in the Feishu console. Derived from public_url when empty.",
    )
    oidc_issuer: str = Field(default="", description="The OpenID Connect issuer, e.g. a Keycloak realm URL.")
    oidc_client_id: str = Field(default="", description="The OpenID Connect client id.")
    oidc_client_secret: str = Field(default="", description="The OpenID Connect client secret.")
    oidc_scope: str = Field(default="openid email profile")
    session_cookie_secure: bool = Field(
        default=False,
        description="Set it when the platform is served over HTTPS.",
    )

    # --- Channels ----------------------------------------------------------
    # The channel adapters turn an inbound message of an external IM app
    # into a platform conversation. The Feishu bot shares the application
    # credentials with the login provider; the two features are separate.
    channel_feishu_enabled: bool = Field(
        default=False,
        description="Accept Feishu bot callbacks on the channel endpoint.",
    )
    feishu_verification_token: str = Field(
        default="",
        description="The Verification Token of the Feishu event subscription.",
    )
    feishu_encrypt_key: str = Field(
        default="",
        description="The Encrypt Key of the Feishu event subscription.",
    )
    channel_feishu_api_base: str = Field(
        default="",
        description=(
            "The API base the channel adapter talks to. It defaults to the "
            "login provider's base and is only separate so the channel "
            "transport can be pointed somewhere else in a test."
        ),
    )
    channel_run_timeout_seconds: float = Field(
        default=600.0,
        description="How long a channel run may take before the answer is abandoned.",
    )

    confirmation_card_timeout_seconds: float = Field(
        default=3.0,
        description=(
            "How long the control plane waits for the channel to accept a confirmation "
            "card. Keep it below the gateway middleware's own timeout (5s), otherwise a "
            "slow channel makes the middleware give up first and let the tool through."
        ),
    )

    confirmation_default_mode: str = Field(
        default="refuse",
        pattern="^(resume|refuse)$",
        description=(
            "How a tool that needs a confirmation is held when the agent's policy does not say "
            "(`confirmation.mode`). Default `refuse` (path A) until multi-replica / shared "
            "checkpointer Path B is verified in the cluster; set `resume` (path B) only after that. "
            "`resume` pauses the DeerFlow run on the thread and continues the same checkpoint after "
            "the click; `refuse` refuses the tool, sends the card and queues a new turn. A gateway "
            "middleware that cannot interrupt always gets `refuse`."
        ),
    )
    confirmation_pause_max_seconds: int = Field(
        default=900,
        ge=30,
        description=(
            "How long a run may stay paused before the sweep rejects whatever is still open and "
            "resumes it. The per-confirmation timeout (default 30s) normally fires first; this is "
            "the backstop for a paused run whose confirmation row is missing or was never swept."
        ),
    )
    confirmation_sweep_interval_seconds: float = Field(
        default=5.0,
        ge=0.5,
        description="How often a worker looks for overdue confirmations and over-long pauses.",
    )

    # --- Logs ---------------------------------------------------------------
    # The log store. It is separate from the trace store on purpose: the two
    # lanes must not depend on each other.
    loki_url: str = Field(
        default="",
        description="The base URL of the log store (Loki). Empty means no log lane.",
    )
    log_query_timeout_seconds: float = 15.0

    # --- Runs ---------------------------------------------------------------
    # How many agent runs may execute at the same time. The request writes a
    # run and returns; a worker claims it from the database.
    run_workers: int = Field(default=2, ge=1, le=16)
    run_poll_interval_seconds: float = Field(default=1.0, ge=0.1)
    # A lease without a renewal. When it expires the run becomes
    # "interrupted" and is **not** replayed automatically.
    run_lease_seconds: int = Field(default=300, ge=30)
    # How often a worker asks the gateway whether a submitted run has finished
    # or paused. The run is created without waiting (``POST /runs``) and
    # observed with ``GET /runs/{id}``.
    deerflow_poll_interval_seconds: float = Field(default=1.0, ge=0.05)

    # --- Runtime state -----------------------------------------------------
    extensions_config_path: str = Field(
        default="",
        description=(
            "Path of the DeerFlow extensions document. The control plane generates "
            "it on startup when it is missing, because the gateway treats the "
            "path as an assertion and refuses to boot without the file."
        ),
    )

    # --- Quota --------------------------------------------------------------
    # Daily token budget per tenant. Zero disables the limit.
    daily_token_quota: int = Field(default=10_000_000)
    # What one run reserves before it is queued (ADR-0009). The reservation
    # is clipped to what is still available, so the last runs of a window get
    # a smaller cap instead of a refusal. It is a placeholder for the run's
    # worst case, not a measurement: the settlement returns the difference.
    run_token_reserve: int = Field(default=100_000, ge=1)
    # How long a reservation that never reached a worker (a synchronous chat
    # whose process died) may stay open before it is forfeited.
    budget_reservation_ttl_seconds: int = Field(default=1800, ge=60)

    # --- Alerts (R-5.6) -----------------------------------------------------
    # Every rule has a warning and a critical threshold, evaluated over the
    # persisted rows of the last ``alert_window_seconds``. Defaults and the
    # reasoning are in docs/alerts.md.
    alert_window_seconds: int = Field(default=3600, ge=300, le=7 * 86400)
    # (charged + reserved) / limit. At 1.0 a new run is refused.
    alert_budget_warn_ratio: float = Field(default=0.8, gt=0, le=1)
    alert_budget_critical_ratio: float = Field(default=1.0, gt=0, le=1)
    # failed / (succeeded + failed + interrupted); ignored below the minimum
    # sample so one failure out of two runs does not page anybody.
    alert_run_failure_warn_ratio: float = Field(default=0.2, gt=0, le=1)
    alert_run_failure_critical_ratio: float = Field(default=0.5, gt=0, le=1)
    alert_run_failure_min_runs: int = Field(default=5, ge=1)
    # Runs whose worker lease expired. They are never replayed, so each one
    # is a run somebody has to look at.
    alert_run_interrupted_warn: int = Field(default=1, ge=1)
    alert_run_interrupted_critical: int = Field(default=3, ge=1)
    # Confirmation cards nobody answered in time / all cards of the window.
    alert_confirmation_timeout_warn_ratio: float = Field(default=0.3, gt=0, le=1)
    alert_confirmation_timeout_critical_ratio: float = Field(default=0.6, gt=0, le=1)
    alert_confirmation_min_requests: int = Field(default=3, ge=1)
    # Cards that never reached the user (the tool was denied instead).
    alert_card_send_failed_warn: int = Field(default=1, ge=1)
    alert_card_send_failed_critical: int = Field(default=5, ge=1)

    # Shared secret for machine scrapes of GET /platform/v1/metrics (Prometheus).
    # Empty disables the Bearer path; non-dev scrapers then need a session cookie.
    # Deployments inject the value from a Secret (env name PLATFORM_METRICS_TOKEN);
    # the repository only ever stores the env / secret key name, never the value.
    metrics_token: str = Field(
        default="",
        description=(
            "Bearer token for scraping /platform/v1/metrics without a browser session. "
            "Callers must also send X-Platform-Tenant (metrics are tenant-scoped). "
            "Empty means the machine path is off."
        ),
    )

    # --- Runtime ------------------------------------------------------------
    log_level: str = Field(default="info")
    environment: str = Field(default="development")

    @model_validator(mode="after")
    def _alert_thresholds_are_ordered(self) -> Settings:
        pairs = (
            ("alert_budget_warn_ratio", "alert_budget_critical_ratio"),
            ("alert_run_failure_warn_ratio", "alert_run_failure_critical_ratio"),
            ("alert_run_interrupted_warn", "alert_run_interrupted_critical"),
            ("alert_confirmation_timeout_warn_ratio", "alert_confirmation_timeout_critical_ratio"),
            ("alert_card_send_failed_warn", "alert_card_send_failed_critical"),
        )
        for warn, critical in pairs:
            if getattr(self, warn) > getattr(self, critical):
                raise ValueError(
                    f"PLATFORM_{warn.upper()} ({getattr(self, warn)}) must not exceed "
                    f"PLATFORM_{critical.upper()} ({getattr(self, critical)}): "
                    "a warning that fires later than the critical one would never be seen"
                )
        return self

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


settings = Settings()
