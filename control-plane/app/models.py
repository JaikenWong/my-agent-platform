"""Platform ORM models.

All tables live in the "platform" schema, deliberately separated from
DeerFlow's own tables in the same database.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

# The schema name must not collide with the database role name: Postgres
# resolves "$user" in the default search_path to a schema named after the
# connecting role, and that schema takes precedence over "public". A platform
# schema called "platform" would therefore shadow DeerFlow's tables in
# "public" for every connection using the default search_path.
SCHEMA = "platform_data"

class Base(DeclarativeBase):
    pass

class Tenant(Base):
    __tablename__ = "tenants"
    __table_args__ = {"schema": SCHEMA}

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(32), default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("tenant_id", "external_subject", name="uq_users_tenant_subject"),
        {"schema": SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey(f"{SCHEMA}.tenants.id"), index=True)
    external_subject: Mapped[str] = mapped_column(String(255))
    email: Mapped[str | None] = mapped_column(String(320))
    display_name: Mapped[str | None] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(32), default="member")
    deerflow_user_id: Mapped[str] = mapped_column(String(128), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

class Agent(Base):
    __tablename__ = "agents"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_agents_tenant_name"),
        {"schema": SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey(f"{SCHEMA}.tenants.id"), index=True)
    name: Mapped[str] = mapped_column(String(63))
    version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(32), default="draft")
    visibility: Mapped[str] = mapped_column(String(32), default="private")
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB)
    deerflow_agent_name: Mapped[str | None] = mapped_column(String(63))
    # The platform user whose DeerFlow bucket holds the published agent.
    # A channel run has to use the same bucket, otherwise the gateway
    # would not find the agent definition.
    deerflow_owner_user_id: Mapped[str | None] = mapped_column(String(128))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    versions: Mapped[list[AgentVersion]] = relationship(back_populates="agent", cascade="all, delete-orphan")

class AgentVersion(Base):
    __tablename__ = "agent_versions"
    __table_args__ = (
        UniqueConstraint("agent_id", "version", name="uq_agent_versions"),
        {"schema": SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey(f"{SCHEMA}.agents.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    agent: Mapped[Agent] = relationship(back_populates="versions")

class UsageRecord(Base):
    __tablename__ = "usage_records"
    __table_args__ = (
        # One row per thread, holding the cumulative token total. The
        # uniqueness keeps the per-tenant sum free of double counting.
        UniqueConstraint("tenant_id", "run_id", name="uq_usage_tenant_run"),
        {"schema": SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    run_id: Mapped[str | None] = mapped_column(String(128), index=True)
    model: Mapped[str | None] = mapped_column(String(128))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost: Mapped[float | None] = mapped_column(Float)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)

class BudgetReservation(Base):
    """One reservation of token budget against a tenant (ADR-0009).

    A run reserves a cap before it is queued; the terminal state of the run
    settles it. The row is the single source of truth for ``reserved``
    (state ``reserved``) and for the part of ``charged`` that has no usage
    snapshot behind it (state ``forfeited``). Both numbers are summed from
    these rows, never kept in process memory, so every replica agrees.

    ``idempotency_key`` makes a reserve and a settle safe to repeat:
    the key of a run is ``run:<run id>``.
    """

    __tablename__ = "budget_reservations"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_budget_tenant_key"),
        Index("ix_budget_tenant_state", "tenant_id", "state"),
        {"schema": SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey(f"{SCHEMA}.tenants.id"), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    thread_id: Mapped[str | None] = mapped_column(String(64))
    # reserved | settled | released | forfeited
    state: Mapped[str] = mapped_column(String(16), default="reserved")
    reserved_tokens: Mapped[int] = mapped_column(BigInteger)
    # settled: the actual tokens of the run; forfeited: the whole cap;
    # released: zero.
    charged_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    # The thread's cumulative total when the run was dispatched, so the run's
    # own share is the difference to the snapshot afterwards.
    baseline_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[str | None] = mapped_column(String(32))
    reason: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = {"schema": SCHEMA}

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    action: Mapped[str] = mapped_column(String(64), index=True)
    resource_type: Mapped[str] = mapped_column(String(64))
    resource_id: Mapped[str | None] = mapped_column(String(128))
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)

class ModelCatalogEntry(Base):
    """Model catalog. tenant_id IS NULL means a platform-wide model."""

    __tablename__ = "model_catalog"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_model_catalog_tenant_name"),
        {"schema": SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    name: Mapped[str] = mapped_column(String(100))
    provider: Mapped[str] = mapped_column(String(64), default="openai-compatible")
    model: Mapped[str] = mapped_column(String(200))
    base_url: Mapped[str | None] = mapped_column(String(2048))
    secret_ref: Mapped[str | None] = mapped_column(String(255))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    capabilities: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)

class SkillCatalogEntry(Base):
    """Skill enablement owned by the platform.

    The skill content itself lives in the deployment's skill directories;
    the platform owns whether a skill is enabled, which DeerFlow stores in
    the shared extensions config.
    """

    __tablename__ = "skill_catalog"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_skill_catalog_tenant_name"),
        {"schema": SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    name: Mapped[str] = mapped_column(String(128))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    description: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # Review state: draft -> pending -> approved | rejected. Only an approved
    # skill may be enabled in the deployment or projected onto an agent. The
    # person columns hold external subjects (readable), not user ids.
    review_state: Mapped[str] = mapped_column(String(16), default="draft")
    submitted_by: Mapped[str | None] = mapped_column(String(255))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reviewed_by: Mapped[str | None] = mapped_column(String(255))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    review_reason: Mapped[str | None] = mapped_column(Text)
    # Gray release for an approved skill: "all" tenants, or only the owning
    # tenant plus the tenant slugs listed in rollout_tenants.
    rollout_mode: Mapped[str] = mapped_column(String(16), default="tenants")
    rollout_tenants: Mapped[list[str]] = mapped_column(JSONB, default=list)

class McpServerEntry(Base):
    """MCP server registry. Only references are stored, never credentials."""

    __tablename__ = "mcp_servers"
    __table_args__ = (
        UniqueConstraint("tenant_id", "installation_id", name="uq_mcp_tenant_installation"),
        {"schema": SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    installation_id: Mapped[str] = mapped_column(String(128))
    transport: Mapped[str] = mapped_column(String(16), default="http")
    command: Mapped[str | None] = mapped_column(Text)
    args: Mapped[list[str]] = mapped_column(JSONB, default=list)
    url: Mapped[str | None] = mapped_column(String(2048))
    env_secret_refs: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    header_secret_refs: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    routing: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    description: Mapped[str | None] = mapped_column(Text)

class KnowledgeBaseEntry(Base):
    """Tenant knowledge base catalog.

    DeerFlow names a knowledge base a "dataset": an opaque id owned by the
    retrieval provider. The platform keeps the tenant facing name and the
    provider id apart, so an agent binds a knowledge base by name while the
    provider id stays a deployment concern.

    The retrieval itself stays in DeerFlow. The platform owns the catalog,
    the ownership and the projection -- never the RAG pipeline.
    """

    __tablename__ = "knowledge_bases"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_knowledge_base_tenant_name"),
        {"schema": SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    name: Mapped[str] = mapped_column(String(128))
    display_name: Mapped[str | None] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    # The DeerFlow scope id: provider owned, opaque. Never assume it is a
    # RAGFlow UUID.
    dataset_id: Mapped[str] = mapped_column(String(256))
    provider: Mapped[str] = mapped_column(String(64), default="ragflow")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AuthSession(Base):
    """A browser session created after a successful login.

    The token itself is never stored: only its hash is, so a database leak
    does not hand out live sessions.
    """

    __tablename__ = "auth_sessions"
    __table_args__ = (
        Index("ix_auth_session_tenant", "tenant_id"),
        {"schema": SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey(f"{SCHEMA}.tenants.id"))
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey(f"{SCHEMA}.users.id"))
    provider: Mapped[str] = mapped_column(String(32), default="feishu")
    external_subject: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class IdentityLink(Base):
    """Maps an external tenant to a platform tenant.

    A Feishu enterprise is the natural unit: every user of that enterprise
    lands in the same platform tenant. The link makes that explicit, so an
    administrator can point an enterprise at a tenant that already exists
    instead of the one that was created on first login.
    """

    __tablename__ = "identity_links"
    __table_args__ = (
        UniqueConstraint("provider", "external_tenant", name="uq_identity_link_provider_tenant"),
        {"schema": SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    provider: Mapped[str] = mapped_column(String(32))
    external_tenant: Mapped[str] = mapped_column(String(255))
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey(f"{SCHEMA}.tenants.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TraceRecord(Base):
    """One span of the call chain.

    The control plane records its own API calls, and after an agent run it
    records the DeerFlow side: the run summary, every event the runtime
    emitted, and the token usage of the thread. One trace groups the spans
    of a single logical operation.
    """

    __tablename__ = "trace_records"
    __table_args__ = (
        Index("ix_trace_tenant_started", "tenant_id", "started_at"),
        {"schema": SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    trace_id: Mapped[str] = mapped_column(String(64), index=True)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    agent_name: Mapped[str | None] = mapped_column(String(63))
    thread_id: Mapped[str | None] = mapped_column(String(64), index=True)
    run_id: Mapped[str | None] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(32), default="api")
    title: Mapped[str] = mapped_column(String(200), default="")
    status: Mapped[str] = mapped_column(String(16), default="ok")
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)


class PlatformRun(Base):
    """One agent run that outlives the request that asked for it.

    The row is the hand-off between the request and the worker: the
    request writes it and returns, a worker claims it with a lease, runs
    it, and writes the outcome back. A run that was never started is
    picked up after a restart; a run whose lease expires becomes
    ``interrupted`` and is **not** replayed automatically, because its
    side effects may already have happened.
    """

    __tablename__ = "runs"
    __table_args__ = (
        Index("ix_runs_tenant_created", "tenant_id", "created_at"),
        Index("ix_runs_status_created", "status", "created_at"),
        Index("uq_a2a_message", "tenant_id", "agent_id", "deerflow_user_id", "a2a_message_id", unique=True,
              postgresql_where=text("a2a_message_id IS NOT NULL")),
        {"schema": SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey(f"{SCHEMA}.tenants.id"))
    agent_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey(f"{SCHEMA}.agents.id"))
    agent_name: Mapped[str] = mapped_column(String(63))
    # The DeerFlow identity the run acts for. It is the identity of the
    # agent's owner, so the gateway finds the published agent definition.
    deerflow_user_id: Mapped[str] = mapped_column(String(128))
    thread_id: Mapped[str | None] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    message: Mapped[str] = mapped_column(Text)
    reply: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    trace_id: Mapped[str | None] = mapped_column(String(64), index=True)
    a2a_message_id: Mapped[str | None] = mapped_column(String(128))
    native_target: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    # Where the answer has to go back to, when the run came from a channel.
    channel_context: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    lease_owner: Mapped[str | None] = mapped_column(String(128))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The gateway run the worker is following. A paused run that is resumed
    # gets a *new* gateway run id on the same thread, so this moves.
    deerflow_run_id: Mapped[str | None] = mapped_column(String(64))
    # Set while the run is ``paused`` (waiting for a person); cleared on resume.
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # What a worker sends to the gateway to continue a paused run
    # (``{"resume": {<interrupt id>: <decision>}}``). Written by the transition
    # ``paused -> queued``, consumed by the worker that claims the run.
    resume_command: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # A run that must wait for another run of the same conversation to end
    # (the other one is paused for a confirmation). The claim skips it until
    # that run is terminal.
    after_run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class PlatformRunEvent(Base):
    """One step of a run's own stream, numbered per run.

    The run row says where the run is now; this table says how it got there.
    Numbers start at 1 and stay dense, so a client keeps the last ``seq`` it
    saw and asks for everything after it: a disconnected client resumes
    without replaying or losing a step (ADR-0008, second slice).

    Only the worker that holds the lease writes to a running run, so the
    read-then-write of ``seq`` has a single writer per run.
    """

    __tablename__ = "run_events"
    __table_args__ = (
        UniqueConstraint("run_id", "seq", name="uq_run_events_run_seq"),
        Index("ix_run_events_run_seq", "run_id", "seq"),
        {"schema": SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{SCHEMA}.runs.id", ondelete="CASCADE"),
        index=True,
    )
    seq: Mapped[int] = mapped_column(Integer)
    # The same names the log lane writes (run.queued, run.started, ...), so a
    # single query shape finds the step in both lanes.
    kind: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ChannelBinding(Base):
    """One conversation on a channel, bound to one agent of one tenant.

    The binding is what turns an inbound message into a platform
    conversation: it says which tenant owns the chat, which agent answers
    it and who the run belongs to. The chat itself belongs to exactly one
    tenant, so the target is unique across tenants.
    """

    __tablename__ = "channel_bindings"
    __table_args__ = (
        UniqueConstraint("channel", "chat_id", "external_user_id", name="uq_channel_binding_target"),
        Index("ix_channel_binding_tenant", "tenant_id"),
        {"schema": SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey(f"{SCHEMA}.tenants.id"))
    # The platform user who manages the binding. Its DeerFlow bucket is
    # the fallback identity for the run.
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey(f"{SCHEMA}.users.id"))
    channel: Mapped[str] = mapped_column(String(32))
    chat_id: Mapped[str] = mapped_column(String(128))
    # The external user the binding is limited to. Empty means every member
    # of the chat reaches the agent.
    external_user_id: Mapped[str] = mapped_column(String(128), default="")
    agent_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey(f"{SCHEMA}.agents.id"))
    # The DeerFlow thread of the conversation, so a chat keeps its context.
    thread_id: Mapped[str | None] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ChannelChat(Base):
    """A chat the platform has seen, whether it is bound or not.

    A chat that messages the bot but is not bound yet shows up here, which
    is how an administrator learns the chat id without opening the console
    of the messaging app.
    """

    __tablename__ = "channel_chats"
    __table_args__ = (
        UniqueConstraint("channel", "chat_id", name="uq_channel_chat"),
        {"schema": SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    channel: Mapped[str] = mapped_column(String(32))
    chat_id: Mapped[str] = mapped_column(String(128))
    chat_type: Mapped[str] = mapped_column(String(32), default="")
    last_user_id: Mapped[str] = mapped_column(String(128), default="")
    last_text: Mapped[str] = mapped_column(Text, default="")
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ChannelEvent(Base):
    """A callback the platform already handled.

    Providers retry a callback they did not get an answer for, so the same
    event can arrive twice. The unique target makes the second one a no-op.
    """

    __tablename__ = "channel_events"
    __table_args__ = (
        UniqueConstraint("channel", "event_id", name="uq_channel_event"),
        {"schema": SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    channel: Mapped[str] = mapped_column(String(32))
    event_id: Mapped[str] = mapped_column(String(128))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PendingConfirmation(Base):
    """A tool call waiting for the channel user to approve or reject it.

    Path A (platform-orchestrated confirm): the gateway middleware refuses
    the tool, this row is written, a Feishu card is sent, and a later run
    may consume an approval that matches the locked args digest.

    Path B (``mode = "resume"``): the middleware interrupts the DeerFlow run
    instead; the run row goes ``paused`` and the decision written here is
    turned into the resume command of the same run.
    """

    __tablename__ = "pending_confirmations"
    __table_args__ = (
        Index("ix_pending_confirmations_status_expires", "status", "expires_at"),
        Index("ix_pending_confirmations_digest", "agent_id", "tool_name", "args_digest", "status"),
        Index("ix_pending_confirmations_run", "run_id", "status"),
        UniqueConstraint("run_id", "tool_call_id", name="uq_pending_confirmations_run_call"),
        {"schema": SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey(f"{SCHEMA}.tenants.id"), index=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey(f"{SCHEMA}.agents.id"), index=True)
    agent_name: Mapped[str] = mapped_column(String(63))
    run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey(f"{SCHEMA}.runs.id"), index=True)
    binding_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey(f"{SCHEMA}.channel_bindings.id"))
    thread_id: Mapped[str | None] = mapped_column(String(64))
    deerflow_user_id: Mapped[str] = mapped_column(String(128))
    # Only this Feishu identity may click the card.
    external_user_id: Mapped[str] = mapped_column(String(128))
    channel: Mapped[str] = mapped_column(String(32), default="feishu")
    chat_id: Mapped[str] = mapped_column(String(128), default="")
    source_message_id: Mapped[str] = mapped_column(String(128), default="")
    tool_name: Mapped[str] = mapped_column(String(128))
    tool_args: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    args_digest: Mapped[str] = mapped_column(String(64))
    # Random secret embedded in the card action value; not guessable from the id alone.
    action_token: Mapped[str] = mapped_column(String(64))
    # pending | approved | rejected | expired | consumed | send_failed
    # send_failed: the card never reached the user, so the tool was denied.
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    prompt: Mapped[str] = mapped_column(Text, default="")
    card_message_id: Mapped[str | None] = mapped_column(String(128))
    # Why the card could not be delivered (status = send_failed).
    card_error: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_by: Mapped[str | None] = mapped_column(String(128))
    follow_up_run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    # ``refuse``: path A (the tool is refused, a new turn follows the click).
    # ``resume``: path B (the DeerFlow run pauses and continues the same checkpoint).
    mode: Mapped[str] = mapped_column(String(16), default="refuse")
    # The model's id of the tool call. With the run it is the idempotency key of
    # a path B confirmation: a resumed run replays the check for the same call.
    tool_call_id: Mapped[str | None] = mapped_column(String(128))
    # The gateway's id of the interrupt this confirmation answers; known once a
    # worker has seen the run pause. The resume command is keyed by it.
    interrupt_id: Mapped[str | None] = mapped_column(String(128))
    # When the decision was handed to the gateway (the approval is spent then).
    handed_off_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())



class LabRunner(Base):
    """One renewable execution slot per tenant, shared across API replicas."""

    __tablename__ = "lab_runners"
    __table_args__ = {"schema": SCHEMA}

    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey(f"{SCHEMA}.tenants.id"), primary_key=True)
    token: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    targets: Mapped[dict[str, Any]] = mapped_column(JSONB)


class LabJob(Base):
    __tablename__ = "lab_jobs"
    __table_args__ = (
        Index("ix_lab_tenant_status_created", "tenant_id", "status", "created_at"),
        {"schema": SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey(f"{SCHEMA}.tenants.id"))
    actor: Mapped[str] = mapped_column(String(255))
    plan: Mapped[dict[str, Any]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(20), default="queued")
    trials: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class NativeRunner(Base):
    """Separate from replay workers. A slot is authorised for one tenant."""

    __tablename__ = "native_runners"
    __table_args__ = {"schema": SCHEMA}

    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey(f"{SCHEMA}.tenants.id"), primary_key=True)
    token: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    targets: Mapped[dict[str, Any]] = mapped_column(JSONB)


class KnowledgeReview(Base):
    """An immutable question, answer and evidence set with revocable team access."""

    __tablename__ = "knowledge_reviews"
    __table_args__ = {"schema": SCHEMA}

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey(f"{SCHEMA}.tenants.id"), index=True)
    owner: Mapped[str] = mapped_column(String(128))
    access: Mapped[str] = mapped_column(String(16), default="private")
    revision: Mapped[int] = mapped_column(Integer, default=1)
    sample: Mapped[dict[str, Any]] = mapped_column(JSONB)
    result: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
