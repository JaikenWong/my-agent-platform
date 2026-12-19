"""Platform-side API schemas.

AgentDefinition mirrors schema/agent-definition.v1.json (the published
contract). tests/test_schema_contract.py asserts the two stay in sync.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SchemaVersion = Literal["1.0"]


class PromptOverlays(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prepend: str | None = None
    append: str | None = None


class ModelOverrides(BaseModel):
    model_config = ConfigDict(extra="forbid")

    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1, le=200_000)


class ModelSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref: str | None = None
    overrides: ModelOverrides | None = None
    thinking_enabled: bool | None = None
    reasoning_effort: Literal["low", "medium", "high"] | None = None


class ToolSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    groups: list[str] | None = None


class McpSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    installations: list[str] | None = None


class SkillSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: list[str] | None = None


class SubagentSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allowed: list[str] | None = None


class KnowledgeSelection(BaseModel):
    """What the agent may retrieve.

    Either bind knowledge bases by their catalog name ("bases") or hand
    DeerFlow a raw scope ("scope"). The platform resolves names to provider
    ids; a raw scope is passed through after the platform validated it
    against DeerFlow's own contract.
    """

    model_config = ConfigDict(extra="forbid")

    scope: dict[str, Any] | None = None
    bases: list[str] | None = None
    mode: Literal["all", "selected", "disabled"] | None = None


class RuntimeOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    memory_enabled: bool = True
    harness: Literal["deerflow", "dsh", "pi"] = "deerflow"
    sandbox: Literal["gateway", "disabled", "seatbelt", "docker"] = "gateway"

    @model_validator(mode="after")
    def compatible(self):
        if (self.harness == "deerflow") != (self.sandbox == "gateway"):
            raise ValueError("DeerFlow 使用 gateway，DSH 和 Pi 需选择 disabled、seatbelt 或 docker")
        if self.harness != "deerflow" and self.memory_enabled:
            raise ValueError("DSH 和 Pi 只支持会话上下文，请设置 memory_enabled=false")
        return self


class TokenBudget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_tokens: int | None = Field(default=None, ge=1)
    max_input_tokens: int | None = Field(default=None, ge=1)
    max_output_tokens: int | None = Field(default=None, ge=1)
    warn_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    hard_stop_threshold: float | None = Field(default=None, ge=0.0, le=1.0)


class Limits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token_budget: TokenBudget | None = None
    recursion_limit: int | None = Field(default=None, ge=1)


CONFIRMATION_TOOL_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$"
_CONFIRMATION_TOOL_RE = re.compile(CONFIRMATION_TOOL_PATTERN)


def _clean_tool_names(values: list[str], *, label: str) -> list[str]:
    """Trim, drop duplicates (keeping order) and reject names that cannot match a tool."""
    cleaned: list[str] = []
    for raw in values:
        name = raw.strip() if isinstance(raw, str) else raw
        if not isinstance(name, str) or not name:
            raise ValueError(f"{label} must not contain an empty name")
        if len(name) > 128:
            raise ValueError(f"{label} {name[:20]!r}... is longer than 128 characters")
        if not _CONFIRMATION_TOOL_RE.match(name):
            raise ValueError(
                f"{label} {name!r} is not a valid tool name: use letters, digits and _ . : / - "
                "only (no spaces, no wildcards; a prefix matches by startswith)"
            )
        if name not in cleaned:
            cleaned.append(name)
    return cleaned


class ConfirmationPolicy(BaseModel):
    """Which tools need a Feishu click before they may run (path A)."""

    model_config = ConfigDict(extra="forbid")

    tools: list[str] = Field(default_factory=list, max_length=64)
    tool_prefixes: list[str] = Field(default_factory=list, max_length=32)
    timeout_seconds: int = Field(default=30, ge=5, le=300)
    prompt: str | None = Field(default=None, max_length=500)
    # ``resume`` pauses the run and continues the same checkpoint after the
    # click (path B); ``refuse`` refuses the tool and queues a new turn (path
    # A). ``None`` follows the platform default (``PLATFORM_CONFIRMATION_DEFAULT_MODE``).
    mode: Literal["resume", "refuse"] | None = None

    @field_validator("tools")
    @classmethod
    def _check_tools(cls, value: list[str]) -> list[str]:
        return _clean_tool_names(value, label="tools entry")

    @field_validator("tool_prefixes")
    @classmethod
    def _check_prefixes(cls, value: list[str]) -> list[str]:
        return _clean_tool_names(value, label="tool_prefixes entry")

    @field_validator("prompt")
    @classmethod
    def _blank_prompt_is_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class ConfirmationUpdate(BaseModel):
    """Body of ``PUT /agents/{name}/confirmation``.

    ``confirmation: null`` switches the confirmation off. A policy that
    names no tool and no prefix would silently confirm nothing, so it is
    refused instead of stored.
    """

    model_config = ConfigDict(extra="forbid")

    confirmation: ConfirmationPolicy | None = None

    @model_validator(mode="after")
    def _needs_a_rule(self) -> ConfirmationUpdate:
        policy = self.confirmation
        if policy is not None and not policy.tools and not policy.tool_prefixes:
            raise ValueError(
                "a confirmation policy needs at least one tool or tool prefix; "
                "send confirmation: null to switch confirmation off"
            )
        return self


class ConfirmationConfig(BaseModel):
    """The confirmation policy of one agent plus the defaults the console shows."""

    model_config = ConfigDict(extra="forbid")

    agent: str
    version: int
    confirmation: ConfirmationPolicy | None = None
    default_timeout_seconds: int
    default_prompt: str
    # What an agent without ``confirmation.mode`` gets (the platform default).
    default_mode: str = "refuse"


AUTHZ_ACTION_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:/@*-]*$"
_AUTHZ_ACTION_RE = re.compile(AUTHZ_ACTION_PATTERN)


def _clean_authz_names(values: list[str], *, label: str) -> list[str]:
    cleaned: list[str] = []
    for raw in values:
        name = raw.strip() if isinstance(raw, str) else raw
        if not isinstance(name, str) or not name:
            raise ValueError(f"{label} must not contain an empty name")
        if len(name) > 128:
            raise ValueError(f"{label} {name[:20]!r}... is longer than 128 characters")
        if not _AUTHZ_ACTION_RE.match(name):
            raise ValueError(
                f"{label} {name!r} is not a valid authz action: use letters, digits and "
                "_ . : / @ * - only (prefixes match by startswith; skill:<id> and "
                "mcp:<installation>:<tool> are allowed)"
            )
        if name not in cleaned:
            cleaned.append(name)
    return cleaned


class AuthzSubjects(BaseModel):
    """Who a rule applies to. Omit the whole object to match every subject."""

    model_config = ConfigDict(extra="forbid")

    channel_user_ids: list[str] = Field(default_factory=list, max_length=256)
    platform_roles: list[Literal["owner", "admin", "member"]] = Field(default_factory=list, max_length=8)
    subject_kinds: list[Literal["channel_user", "platform_user", "service_account", "subagent"]] = Field(
        default_factory=list, max_length=8
    )


class AuthzRule(BaseModel):
    """One allow/deny rule in an agent's runtime authz policy."""

    model_config = ConfigDict(extra="forbid")

    id: str | None = Field(default=None, max_length=64)
    effect: Literal["allow", "deny"]
    actions: list[str] = Field(default_factory=list, max_length=64)
    action_prefixes: list[str] = Field(default_factory=list, max_length=32)
    skills: list[str] = Field(default_factory=list, max_length=64)
    subjects: AuthzSubjects | None = None
    priority: int = Field(default=100, ge=0, le=1000)

    @field_validator("actions")
    @classmethod
    def _check_actions(cls, value: list[str]) -> list[str]:
        return _clean_authz_names(value, label="actions entry")

    @field_validator("action_prefixes")
    @classmethod
    def _check_prefixes(cls, value: list[str]) -> list[str]:
        return _clean_authz_names(value, label="action_prefixes entry")

    @field_validator("skills")
    @classmethod
    def _check_skills(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw in value:
            name = raw.strip() if isinstance(raw, str) else raw
            if not isinstance(name, str) or not name:
                raise ValueError("skills must not contain an empty name")
            if len(name) > 128:
                raise ValueError(f"skill {name[:20]!r}... is longer than 128 characters")
            if name not in cleaned:
                cleaned.append(name)
        return cleaned

    @field_validator("id")
    @classmethod
    def _blank_id_is_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @model_validator(mode="after")
    def _needs_a_target(self) -> AuthzRule:
        if not self.actions and not self.action_prefixes and not self.skills:
            raise ValueError(
                "an authz rule needs at least one action, action prefix, or skill; "
                "otherwise it would never match"
            )
        return self


class AuthzPolicy(BaseModel):
    """Runtime tool/Skill/MCP authorization (platform-owned, never projected)."""

    model_config = ConfigDict(extra="forbid")

    # Locked MVP default: deny + allowlist (undeclared tools are refused).
    default_effect: Literal["allow", "deny"] = "deny"
    rules: list[AuthzRule] = Field(default_factory=list, max_length=128)


class AuthzUpdate(BaseModel):
    """Body of ``PUT /agents/{name}/authz``. ``authz: null`` switches it off."""

    model_config = ConfigDict(extra="forbid")

    authz: AuthzPolicy | None = None


class AuthzConfig(BaseModel):
    """The authz policy of one agent plus the defaults the console shows."""

    model_config = ConfigDict(extra="forbid")

    agent: str
    version: int
    authz: AuthzPolicy | None = None
    default_effect: str = "deny"


class AgentDefinition(BaseModel):
    """The platform's view of an agent. Projected onto DeerFlow on publish."""

    model_config = ConfigDict(extra="forbid")

    schema_version: SchemaVersion = "1.0"
    name: str = Field(pattern=r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$", min_length=1, max_length=63)
    display_name: str | None = Field(default=None, max_length=100)
    description: str = Field(default="", max_length=1000)
    system_prompt: str = Field(max_length=200_000)
    prompt_overlays: PromptOverlays | None = None
    model: ModelSelection | None = None
    tools: ToolSelection | None = None
    mcp: McpSelection | None = None
    skills: SkillSelection | None = None
    subagents: SubagentSelection | None = None
    knowledge: KnowledgeSelection | None = None
    runtime: RuntimeOptions | None = None
    limits: Limits | None = None
    visibility: Literal["private", "tenant", "platform"] = "private"
    confirmation: ConfirmationPolicy | None = None
    authz: AuthzPolicy | None = None
    tags: list[str] = Field(default_factory=list, max_length=32)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_native(self):
        if not self.runtime or self.runtime.harness == "deerflow":
            return self
        if self.visibility != "private" or len(self.system_prompt) > 16000:
            raise ValueError("DSH 和 Pi 仅支持私有 Agent，系统提示词最多 16000 字")
        if not self.model or not self.model.ref or any(
            (self.model.overrides, self.model.thinking_enabled, self.model.reasoning_effort)
        ):
            raise ValueError("请选择执行进程提供的模型，不支持模型参数覆盖")
        if any((
            self.tools, self.skills, self.subagents, self.mcp, self.knowledge, self.limits,
            self.confirmation, self.authz, self.prompt_overlays,
        )):
            raise ValueError("DSH 和 Pi 暂不支持 DeerFlow 绑定、审批或自定义策略")
        return self


class AgentRecord(BaseModel):
    """A stored agent: platform metadata plus its definition."""

    model_config = ConfigDict(extra="forbid")

    id: str
    tenant_id: str
    name: str
    version: int
    status: Literal["draft", "published", "failed", "archived"]
    visibility: Literal["private", "tenant", "platform"]
    definition: AgentDefinition
    deerflow_agent_name: str | None = None
    published_at: str | None = None
    created_at: str
    updated_at: str


class ChatRequest(BaseModel):
    """A single chat turn for a published agent."""

    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=100_000)
    thread_id: str | None = Field(default=None, max_length=128)


class ChatResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    thread_id: str
    status: str
    reply: str | None = None
    error: str | None = None


class ModelCatalogRequest(BaseModel):
    """A model the platform manages and pushes to DeerFlow."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    provider: str = Field(default="openai-compatible", max_length=64)
    model: str = Field(min_length=1, max_length=200)
    base_url: str | None = Field(default=None, max_length=2048)
    secret_ref: str | None = Field(
        default=None,
        max_length=255,
        description="Environment variable holding the API key. The key itself is never stored here.",
    )
    enabled: bool = True
    capabilities: dict[str, Any] = Field(default_factory=dict)


class McpCatalogRequest(BaseModel):
    """An MCP server the platform manages and pushes to DeerFlow."""

    model_config = ConfigDict(extra="forbid")

    installation_id: str = Field(min_length=1, max_length=128)
    transport: Literal["stdio", "http", "sse"] = "http"
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    url: str | None = Field(default=None, max_length=2048)
    env_secret_refs: dict[str, str] = Field(default_factory=dict)
    header_secret_refs: dict[str, str] = Field(default_factory=dict)
    enabled: bool = False
    description: str | None = None
    routing: dict[str, Any] = Field(default_factory=dict)


class KnowledgeBaseRequest(BaseModel):
    """A knowledge base the platform manages for a tenant."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    display_name: str | None = Field(default=None, max_length=200)
    description: str | None = None
    dataset_id: str = Field(
        min_length=1,
        max_length=256,
        description="The provider owned scope id DeerFlow passes to the retrieval provider.",
    )
    provider: str = Field(default="ragflow", max_length=64)
    enabled: bool = True


class KnowledgeBaseStateRequest(BaseModel):
    """Enable or disable a knowledge base."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool


class SkillStateRequest(BaseModel):
    """Enable or disable a skill in the deployment."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool


class SkillRolloutRequest(BaseModel):
    """Gray release of an approved skill: every tenant, or the owner plus a list."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["all", "tenants"]
    tenants: list[str] = Field(default_factory=list, max_length=100)


class SkillSubmitRequest(BaseModel):
    """Send a draft (or a rejected skill) to review."""

    model_config = ConfigDict(extra="forbid")

    note: str | None = Field(default=None, max_length=500)


class SkillApproveRequest(BaseModel):
    """Approve a pending skill; the rollout may be set in the same step."""

    model_config = ConfigDict(extra="forbid")

    note: str | None = Field(default=None, max_length=500)
    rollout: SkillRolloutRequest | None = None


class SkillRejectRequest(BaseModel):
    """Reject a pending skill, or revoke an approved one. The reason is mandatory."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=500)


class CatalogSyncResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    models: dict[str, Any] = Field(default_factory=dict)
    mcp: dict[str, Any] = Field(default_factory=dict)
    skills: dict[str, Any] = Field(default_factory=dict)
    # Present when the caller asked the sync to prove its own result:
    # "pushed" says the call did not raise, this says the deployment agrees.
    verification: dict[str, Any] | None = None


class RunRequest(BaseModel):
    """A conversation to queue."""

    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=200_000)
    thread_id: str | None = Field(default=None, max_length=64)


class RunResponse(BaseModel):
    """The handle of a queued run."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    status: str
    agent: str


class RunState(BaseModel):
    """The state of a run."""

    model_config = ConfigDict(extra="forbid")

    id: str
    status: str
    agent: str
    thread_id: str | None = None
    reply: str | None = None
    error: str | None = None
    trace_id: str | None = None
    paused_at: str | None = None
    execution: dict[str, Any] | None = None
    created_at: str
    updated_at: str


class RunEventRecord(BaseModel):
    """One step of a run's stream."""

    model_config = ConfigDict(extra="forbid")

    seq: int
    kind: str
    created_at: str
    payload: dict[str, Any] = Field(default_factory=dict)


class RunEventsResponse(BaseModel):
    """A window of a run's stream plus the watermark for the next one.

    ``next`` is the sequence number to pass back as ``after``: a client that
    saw every event up to it resumes there and neither replays nor skips.
    """

    model_config = ConfigDict(extra="forbid")

    run_id: str
    events: list[RunEventRecord]
    next: int
    more: bool


class LogQuery(BaseModel):
    """The filters the log view offers.

    The console sends filters, not a raw LogQL expression, so a user cannot
    ask for something expensive by accident.
    """

    model_config = ConfigDict(extra="forbid")

    query: str | None = Field(default=None, max_length=2000)
    service: str | None = Field(default=None, max_length=128)
    level: str | None = Field(default=None, max_length=16)
    keyword: str | None = Field(default=None, max_length=200)
    trace_id: str | None = Field(default=None, max_length=64)
    since_minutes: int = Field(default=60, ge=1, le=7 * 24 * 60)
    limit: int = Field(default=100, ge=1, le=1000)


class LogEntry(BaseModel):
    """One line of the log lane."""

    model_config = ConfigDict(extra="allow")

    ts: str
    level: str = ""
    logger: str = ""
    message: str
    trace_id: str | None = None
    tenant: str | None = None
    event: str | None = None


class ChannelBindingCreate(BaseModel):
    """Bind a chat on a channel to an agent of the tenant."""

    model_config = ConfigDict(extra="forbid")

    channel: str = Field(default="feishu", min_length=1, max_length=32)
    chat_id: str = Field(min_length=1, max_length=128)
    external_user_id: str = Field(
        default="",
        max_length=128,
        description="The external user the binding is limited to. Empty accepts every member.",
    )
    agent: str = Field(min_length=1, max_length=63)


class ChannelBindingUpdate(BaseModel):
    """Switch a binding on or off."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool


class ChannelBindingRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    channel: str
    chat_id: str
    external_user_id: str
    agent: str
    agent_id: str
    owner_user_id: str | None = None
    thread_id: str | None = None
    enabled: bool
    last_seen_at: str | None = None
    created_at: str
    updated_at: str


class ChannelChatRecord(BaseModel):
    """A chat the platform has seen."""

    model_config = ConfigDict(extra="forbid")

    channel: str
    chat_id: str
    chat_type: str
    last_user_id: str
    last_text: str
    last_seen_at: str | None = None
    bound: bool


class ChannelStatusRecord(BaseModel):
    """What the deployment can talk to."""

    model_config = ConfigDict(extra="forbid")

    name: str
    label: str
    enabled: bool
    configured: bool
    app_id: str = ""
    verification_token: bool = False
    encrypt_key: bool = False
    webhook_path: str
    webhook_url: str = ""
    detail: str


class ConfirmationCheckRequest(BaseModel):
    """Gateway middleware asks whether a tool call may proceed."""

    model_config = ConfigDict(extra="forbid")

    user_id: str = Field(min_length=1, max_length=128)
    tool: str = Field(min_length=1, max_length=128)
    args: dict[str, Any] = Field(default_factory=dict)
    trace_id: str | None = Field(default=None, max_length=64)
    thread_id: str | None = Field(default=None, max_length=64)
    # The model's id of this tool call: with the run it is the idempotency key
    # of a path B confirmation (a resumed run replays the check).
    tool_call_id: str | None = Field(default=None, max_length=128)
    # What the calling middleware can do. Only a middleware that says
    # ``interrupt`` is given the pause-and-resume answer; everything else gets
    # the path A refusal, so an old gateway image cannot lose an approval.
    capabilities: list[str] = Field(default_factory=list, max_length=8)


class ConfirmationCheckResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["allow", "await_confirmation", "interrupt", "deny"]
    confirmation_id: str | None = None
    message: str | None = None
    args_digest: str | None = None
    expires_at: str | None = None


class AuthzCheckRequest(BaseModel):
    """Gateway auth middleware asks whether a tool call is authorized."""

    model_config = ConfigDict(extra="forbid")

    user_id: str = Field(min_length=1, max_length=128)
    tool: str = Field(min_length=1, max_length=128)
    args: dict[str, Any] = Field(default_factory=dict)
    trace_id: str | None = Field(default=None, max_length=64)
    thread_id: str | None = Field(default=None, max_length=64)
    tool_call_id: str | None = Field(default=None, max_length=128)
    is_subagent: bool = False


class AuthzCheckResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["allow", "deny"]
    rule_id: str | None = None
    message: str | None = None
    args_digest: str | None = None
    default_applied: bool = False


class AuthzDecisionRecord(BaseModel):
    """One authz decision for the console / audit list."""

    model_config = ConfigDict(extra="forbid")

    id: str
    agent: str | None = None
    tool_name: str
    effect: str
    rule_id: str | None = None
    subject_kind: str | None = None
    subject_id: str | None = None
    message: str | None = None
    default_applied: bool = False
    created_at: str


class ConfirmationRecord(BaseModel):
    """One pending / decided confirmation for the console."""

    model_config = ConfigDict(extra="forbid")

    id: str
    agent: str
    tool_name: str
    args_digest: str
    status: str
    external_user_id: str
    channel: str
    chat_id: str
    expires_at: str
    decided_at: str | None = None
    error: str | None = None
    mode: str = "refuse"
    run_id: str | None = None
    created_at: str
