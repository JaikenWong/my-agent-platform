# DeerFlow 2.0 集成事实清单

> 核验基准：`bytedance/deer-flow` commit `3d02b936`（2026-12-05），MIT 许可。
> 本文所有结论来自源码阅读，非文档转述。路径均相对 DeerFlow 仓库根目录。

## 0. 一句话结论

DeerFlow 2.0 已经提供了 Agent 平台所需的**定义面**（Agent 定义 CRUD）、**扩展面**
（middleware / MCP / skill / 模型配置）、**身份面**（OIDC + user_id 分桶）与
**部署面**（Helm chart + K8s 沙箱 provisioner）。
平台的工作是加租户维度、加目录、加配额——**不是重写 harness**。

## 1. Agent 定义面

### 1.1 存储模型

```
backend/packages/harness/deerflow/config/agents_config.py   -> AgentConfig, AgentModelSettings
backend/packages/harness/deerflow/persistence/agents/base.py  -> AgentStore 抽象
backend/packages/harness/deerflow/persistence/agents/file.py -> FileAgentStore
backend/packages/harness/deerflow/persistence/agents/sql.py  -> SqlAgentStore
backend/packages/harness/deerflow/persistence/agents/model.py-> AgentRow (ORM)
```

`AgentRow` 表结构（`agents`）：

| 列 | 类型 | 说明 |
| --- | --- | --- |
| `id` | String(64) PK | uuid4 hex 代理主键 |
| `user_id` | String(64), index | 租户归属维度 |
| `name` | String(128) | 小写 |
| `config` | JSON | **完整 AgentConfig 文档**（不含 name） |
| `soul` | Text | SOUL.md 内容 |
| `created_at` / `updated_at` | timestamptz | |

唯一约束：`uq_agents_user_name (user_id, name)`。

`config` 存成单个 JSON 文档而非拆列，是上游的有意设计：新增 AgentConfig 字段
无需迁移即可透传。平台不要试图按列去读这张表。

### 1.2 AgentConfig 字段全表

来源：`config/agents_config.py` 的 `AgentConfig`。

| 字段 | 类型 | 语义 |
| --- | --- | --- |
| `name` | str | 代理名，`^[A-Za-z0-9-]+$`，落盘转小写 |
| `display_name` | AgentDisplayName? | Unicode 显示名，`name` 才是稳定标识 |
| `description` | str | 描述 |
| `model` | str? | 指向 config.yaml 的 model profile 名 |
| `tool_groups` | list[str]? | 工具组白名单（None=全量，[]=禁用） |
| `skills` | list[str]? | skill 白名单（None=全量，[]=禁用） |
| `mcp_plugins` | list[str]? | MCP installation ID 白名单 |
| `knowledge_scope` | KnowledgeScope? | 默认 RAGFlow 作用域 |
| `allowed_subagents` | list[str]? | 子 Agent 白名单 |
| `model_settings` | AgentModelSettings? | {temperature, max_tokens}，extra=forbid |
| `thinking_enabled` | bool? | 思考模式默认 |
| `reasoning_effort` | "low"/"medium"/"high"? | 推理强度默认 |
| `memory_enabled` | bool | 是否启用记忆，默认 True |
| `github` | GitHubAgentConfig? | GitHub webhook 绑定（非受管字段） |

`soul`（SOUL.md）**不在** AgentConfig 里，是独立文件/列——这是平台投影时最容易搞错的一点。

### 1.3 HTTP API

`backend/app/gateway/routers/agents.py`，前缀 `/api/agents`：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/agents` | 列出当前用户的 Agent |
| GET | `/api/agent-tool-groups` | 列出可用的工具组名 |
| GET | `/api/agents/check?name=` | 名称可用性，返回 `{available, name}` |
| POST | `/api/agents` | 创建 |
| GET | `/api/agents/{name}` | 读取（含 soul） |
| PUT | `/api/agents/{name}` | 更新 |
| DELETE | `/api/agents/{name}` | 删除 |
| POST | `/api/agents/import` | 导入 Agent 包 |
| GET | `/api/agents/{name}/export` | 导出 Agent 包 |

**整个 API 由 `agents_api.enabled` 开关控制，默认 false**（`config/agents_api_config.py`）。
生产环境必须显式开启，且只对控制面网络开放。

Agent 包格式：`{"format": "deerflow.custom-agent", "version": 1, "agent": {...}}`，
`extra="forbid"`，不含部署绑定与运行时状态。

更新语义要点：受管字段由 `MANAGED_AGENT_CONFIG_FIELDS` 定义，其余字段（如 `github`）
通过 `preserve_non_managed_fields` 原样保留。平台**不要**整体重写 config 文档。

## 2. 身份与租户面

`backend/packages/harness/deerflow/runtime/user_context.py`：

- `bind_authenticated_user(user_id)`：**宿主认证边界**专用。文档明确要求
  「never derive this value from run context, configuration, request parameters or model input」。
- `resolve_runtime_user_id(runtime)`：工具/中间件取当前用户的**唯一权威入口**，解析顺序为
  `runtime.server_info.user.identity` -> `configurable.langgraph_auth_user_id` ->
  `runtime.context["user_id"]` -> ContextVar -> `DEFAULT_USER_ID`。
  上游明确要求持久化用户态的工具必须调它，而不是直接用 `get_effective_user_id()`。
- `make_safe_user_id`：字符集归一化，LangGraph 身份（常为邮箱）-> DeerFlow 目录名。

**平台做法**：租户映射为 `make_safe_user_id(f"{tenant_id}:{user_id}")`。
结果若超过上游 `user_id` 的 `VARCHAR(64)`，平台改写成不超过 64 的稳定哈希，
不改 DeerFlow 源码。短 id 保持原样。结果缓存；平台中间件用
`resolve_runtime_user_id` 取值，不用别的路径。

## 3. 认证面

`backend/app/gateway/auth/`：

- `oidc.py`：provider-agnostic OIDC。RFC 8414 discovery + JWKS，**对 issuer 做固定校验**
  （拒绝被篡改的 discovery 文档），支持 endpoint override、metadata 缓存、JWKS 缓存。
- `jwt.py` + `config.py`：本地 JWT，`AUTH_JWT_SECRET` 必填项（未设时自动生成并写入
  `.jwt_secret`，多副本共享 runtime home 时会收敛到同一密钥）。
- `pat.py`：个人访问令牌。
- `providers.py` / `local_provider.py`：本地用户库（`users` 表在共享持久化库中）。

**平台做法（已定，见 ADR-0004）**：**认证发生在平台边缘**，DeerFlow 不参与。
平台解析出（租户，用户）后，用共享内部令牌 + `X-DeerFlow-Owner-User-Id`
代用户调用网关的 `/api/*`，DeerFlow 侧零改动。

让 DeerFlow 自己也接同一个 IdP 是**配置**的事（上面的 `oidc.py` 是 provider-agnostic 的，
标准 OIDC 都能接），但平台的认证必须在平台这一层做完：控制台在平台后面，
网关的 agent API 也只接受平台的调用。

> 注意形状差异：飞书**不是标准 OIDC**（没有 discovery、没有 JWKS 签名的 id_token），
> 它的用户身份接口是 `authen/v1/user_info`。所以平台侧做的是 provider 适配器，
> 不是通用 OIDC 客户端。

## 3.1 授权面（平台必须知道的前提）

`backend/app/gateway/authz.py` + `config/authorization_config.py`：

- 路由用 `@require_permission("resource", "action", owner_check=True)` 声明式鉴权。
- 权限集合（`_ALL_PERMISSIONS`）含 `agents:read`、`agents:write`、`threads:read/write/delete`、
  `runs:create/read/cancel`、`memory:read/write`、`projects:read/write/delete`——
  与平台侧的 RBAC 模型可以直接对齐。
- **`AuthorizationConfig.enabled` 默认是 False**。关闭时
  `resolve_route_permissions` 直接返回全部权限，**网关自带的 RBAC 等于空操作**。
- 开启后由 `provider`（类路径）逐个评估 `resource:action`；`fail_closed` 默认 True。
- 内部调用方（`system_role="internal"`）的 role 会被置空，改用 `default_role`（默认 "user"），
  因此开启授权后内部调用**不会**自动获得全部权限。

**平台结论**：要么开启 DeerFlow 的授权并提供 provider，要么明确接受
「所有授权都由控制面负责」。后者更简单，且数据隔离（`user_id` 分桶）不受影响，
但必须保证 Gateway 的 `/api/*` 在网格内只对控制面开放（见 Istio AuthorizationPolicy）。

## 4. 模型面

`backend/packages/harness/deerflow/config/model_config.py`、`managed_models.py`、
`managed_model_providers.py`：

- `models[]`（config.yaml）：静态 profile，`use` 为 LangChain 类路径。
  关键字段 `context_window`（总上下文容量，驱动百分比指示与摘要阈值）、
  `supports_thinking` / `supports_vision` / `supports_reasoning_effort`、
  `when_thinking_enabled/disabled`（extra_body 切换）、
  `pricing`（每百万 token 单价，**全模型必须同币种**，混合币种会禁用成本报表）。
- `ManagedModel`：管理员动态维护的加密目录，本地密钥存于 runtime home。
  字段 `provider` / `model` / `base_url` / `api_key` / `context_window` / `reasoning`。
  `provider` 取值由 `managed_model_providers.py` 校验。
- `request_admission`：进程级 RPM 限流（`requests_per_minute` + `group`），
  429 的 `Retry-After` 也会让同组冷却。**进程内，非集群配额**。

已核验厂商类路径：`langchain_openai:ChatOpenAI`、`langchain_anthropic:ChatAnthropic`、
`langchain_deepseek:ChatDeepSeek`、`deerflow.models.gemini`、`patched_minimax`、
`patched_stepfun`、`patched_mimo`、`patched_openai`、`patched_deepseek`、
`vllm_provider`、`mindie_provider`、`claude_provider:ClaudeChatModel`、
`openai_codex_provider:CodexChatModel`。

## 5. 扩展面（平台注入点）

### 5.1 配置声明式 middleware

`config/extensions_config.py` 的 `ConfiguredMiddlewareSpec`：
`class`（`module.path:ClassName`）、`kwargs`（必须是 JSON 类型）、
`apply_to`（`both` | `lead` | `subagent`），`extra="forbid"`。

`agents/middlewares/configured_extensions.py` 的 `load_configured_extension_middlewares()`
负责实例化，导入/属性/子类校验统一走 reflection resolver，构造失败直接报错。

config.yaml 写法：

```yaml
extensions:
  middlewares:
    - class: platform_middlewares.tenant_guard:PlatformTenantMiddleware
      apply_to: lead
      kwargs:
        control_plane_url: http://platform-control-plane:8080
```

**这是平台租户/配额/审计中间件的标准注入位**。

### 5.2 SDK 工厂

`agents/factory.py` 的 `create_deerflow_agent(model, tools, *, system_prompt, middleware,
features, extra_middleware, plan_mode, state_schema, checkpoint_channel_mode,
checkpoint_snapshot_frequency, checkpointer, name, subagent_runtime, pii_redaction_config)`。

要点：
- **纯参数**，不读 YAML、不装进程级全局依赖。
- `middleware` 是全量接管，与 `features` / `extra_middleware` 互斥。
- `extra_middleware` 支持 `@Next` / `@Prev` 锚点插入；锚点冲突、循环依赖会报错。
- `ClarificationMiddleware` 必须永远在最后——插入逻辑会自动把它顶回末尾。

### 5.3 RuntimeFeatures 与 middleware 链

`agents/features.py` 的 `RuntimeFeatures` 是声明式开关：
`sandbox` / `guardrail` / `summarization` / `auto_title` / `memory` / `vision` /
`subagent` / `loop_detection` / `token_budget`。值为 `False` 跳过、`True` 用内置实现、
`AgentMiddleware` 实例则整体替换。

`_assemble_from_features` 的内置链顺序：

```
0-2  ThreadData -> Uploads -> Sandbox
3    DanglingToolCall
4    Guardrail（需自定义实例）
5    ToolErrorHandling
5a   DurableContext
5b   SystemMessageCoalescing
6    Summarization（需自定义实例）
7    Todo（plan_mode）
8    Title（auto_title）
9    Memory
10   ViewImage（vision）
11   SubagentLimit（subagent）
12   LoopDetection
13   TokenBudget
13a  ModelContentCompatibility
14   Clarification（永远最后）
```

配置声明的扩展 middleware 在尾部之前插入。

### 5.4 扩展 API 包

`backend/packages/extension-api/deerflow_extension_api/`：
`assembly`（`AgentAssemblyDescriptor`、`MiddlewareDescriptor`、`ToolDescriptor`、
`canonical_hash`）、`plugins`、`contracts`、`runtime_bridge`、`host_capabilities`、
`placement`、`provenance`、`run_evidence`、`state`、`compaction` 等。

`assembly_descriptor.py` 的设计值得平台借鉴：**描述符只做 hash 不做拷贝**，
用于比较两个 Agent 的行为身份（最终模型、渲染后的 prompt、工具授权、middleware 顺序）。
平台做 Agent 版本 diff 时可以直接用这套，而不是自己 diff 原始 config。

## 6. MCP 与 Skill

`extensions_config.json`（示例见仓库根目录同名字面）：

```json
{
  "middlewares": [],
  "mcpInterceptors": ["pkg.mod:build_auth_interceptor"],
  "mcpServers": { "<id>": { ... } },
  "skills": {}
}
```

mcpServer 条目字段：`enabled`、`type`（`stdio` | `http` | `sse`）、
`command`/`args`/`env`（stdio）或 `url`/`headers`（http/sse）、
`tool_name_prefix`、`session_init_timeout`、`tool_call_timeout`、`description`、
`routing{mode,priority,keywords}`（软提示）、
`tools.<tool>.routing`、`task_toolsets[{name,submit_tool,status_tool,cancel_tool}]`。

**热重载**：CONFIGURATION.md 明确该文件按路径与内容签名校验后重读，
「uvicorn workers and multi-instance Pods sharing one volume converge without a restart」。
文件缺失或写入不完整时保留上一份配置。这正是平台下发目录的主通道。

MCP 实现：`mcp/client.py`、`mcp/session_pool.py`、`mcp/oauth_store.py`、
`mcp/user_scoped_auth.py`、`mcp/personal_access.py`、`mcp/interceptors.py`、
`mcp/tasks/`（后台任务契约）。HTTP 路由见 `routers/mcp.py`（1712 行）、
`routers/personal_mcp.py`、`routers/mcp_agent_auth.py`、`routers/mcp_user_oauth.py`。

Skill 实现：`skills/`（`parser`、`catalog`、`installer`、`projection`、
`security_scanner`、`security_static_scanner`、`review/`、`mutations/`），
路由见 `routers/skills.py`、`routers/skill_mutations.py`。

## 7. 沙箱面

见 architecture.md 第 8.1 节。补充：

- provider 基类：`sandbox/sandbox_provider.py`；本地实现 `sandbox/local/local_sandbox_provider.py`。
- 社区 provider 位于 `community/`（aio_sandbox、e2b_sandbox、vefaas_sandbox、opensandbox、
  boxd_sandbox、boxlite、tenki）。
- **K8s 沙箱 = `docker/provisioner/`**：一个独立 FastAPI 服务（:8002），
  通过 K8s API 为每个任务创建 Pod + Service；`/api/*` 需 `X-API-Key`，
  匹配 `PROVISIONER_API_KEY`（为空时恒 401）。
- 沙箱网络策略：`network.mode` = `open` | `isolated` | `allowlist`，
  `approval` = `deny` | `prompt`，私有/回环/链路本地/组播/云元数据地址一律拒绝。
- 多实例共享容器后端时，`ownership.type` 必须为 `redis`，否则实例间会互毁容器。

## 8. 部署物

- `deploy/helm/deer-flow/`：官方 Helm chart。values 顶层键：
  `namespace`、`image`、`gateway`、`frontend`、`nginx`、`provisioner`、
  `postgresql`、`redis`、`persistence`、`skills`、`secrets`、`existingSecret`、
  `existingAppSecret`、`ingress`、`config`（config.yaml 原文）、
  `extensionsConfig`（extensions_config.json 原文）。
  **平台应基于这个 chart 做 overlay，而不是重写部署。**
- `deploy/`：docker-compose 若干变体（dev / postgres / cli-auth / dood / openviking）。
- `docker/`：`provisioner`、`nginx`、`sandbox-network-proxy`、`lark-cli-broker`。

## 9. 运行时限制与可观测性

| 项 | 值/位置 | 平台含义 |
| --- | --- | --- |
| `recursion_limit` | 默认 100 | LangGraph super-step 预算 |
| `max_recursion_limit` | 默认 1000 | 硬上限，客户端请求不得越过 |
| `token_budget` | max_tokens / warn_threshold / hard_stop_threshold | harness 层熔断 |
| `llm_call.max_concurrent_calls` | 与 admission 独立 | 并发槽位 |
| `X-Trace-Id` | 全链路响应头 | 平台用量与审计的关联键 |
| Langfuse tracing | `LANGFUSE_TRACING`、`LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY`、`LANGFUSE_BASE_URL`；可选 `LANGFUSE_TRACING_ENVIRONMENT` | Gateway 启动时读取。打开后一次 run 一条 trace；`session_id`=`thread_id`，`user_id`=`get_effective_user_id()`，metadata 带 `deerflow_trace_id`。自托管时把 `LANGFUSE_BASE_URL` 指到本部署的 Langfuse。密钥只进环境 / Secret |
| LangSmith tracing | `LANGSMITH_TRACING` + API key + project | 上游已支持；本平台 MVP 不接 |
| Monocle tracing | `MONOCLE_TRACING` | OpenTelemetry 导出，默认写本地文件，不当产品 UI |
| `config_version` | 示例为 69 | `make config-upgrade` 合并新字段 |

钉住的 `3d02b936` 与当前上游文档都把 Langfuse 写成一等配置。平台部署只加
Gateway 环境变量和自托管 Langfuse，不改 `deerflow/tracing/`。

## 10. Channel

`backend/app/channels/`：`telegram`、`slack`、`feishu`、`wecom`、`wechat`、
`dingtalk`、`discord`、`qq`、`github`、`buzz`。
配套 `manager.py`、`base.py`、`service.py`、`message_bus.py`、`dedupe_store.py`、
`run_policy.py`、`allowed_users.py`、`runtime_config_store.py`。

## 11. 知识库

- Agent 级：`AgentConfig.knowledge_scope`（RAGFlow 作用域）+ `knowledge_scope.py` +
  `gateway/knowledge_scope_admission.py`。
- 路由：`routers/knowledge.py`。
- 契约：`contracts/knowledge_sources.v1.json`。
- 社区集成：`community/ragflow/`、`community/lightrag/`。
  检索侧另有 Qdrant / Milvus / VikingDB / MOI / Dify 等（社区目录中可见 ragflow、lightrag）。

### 11.1 KnowledgeScope 的确切契约（平台侧校验的依据）

`backend/packages/harness/deerflow/knowledge_scope.py`，version 1：

```python
class KnowledgeScope(_StrictModel):        # extra = forbid
    version: Literal[1]
    mode: Literal["all", "selected", "disabled"]
    dataset_ids: list[str] | None = None      # 最多 100
    document_filters: list[KnowledgeDocumentFilter] | None = None
    display: KnowledgeScopeDisplay | None = None   # 最多 20 数据集 / 50 文档
```

约束（平台侧逐条复刻，见 `app/auth/../services/knowledge.py`）：

- `mode` 为 `all` / `disabled` 时，**不得**带 dataset_ids / document_filters / display。
- `mode` 为 `selected` 时，dataset_ids 至少一个，且去重。
- document_filter 的 dataset_id 必须属于已选数据集；每个数据集最多一个 filter；
  全部文档 id 合计不超过 1000。
- display 里的数据集必须属于已选数据集；展示文档必须落在对应的 document filter 里。
- canonical 输出：`selected` 时是
  `{version, mode, dataset_ids, document_filters?, display?}`；
  `all` / `disabled` 时只有 `{version, mode}`。
- scope 整体不超过 64 KiB（JSON 字节数）。

> 平台的 scope 是**校验后**再下发的：非法 scope 在控制面就被拒（409），
> 而不是让网关回一个看不懂的 422。

## 12. 平台自研清单（反清单）

**平台不写这些**：

- Agent 编排引擎、LangGraph 图、sub-agent 调度 —— DeerFlow 已有
- 会话/流式/checkpoint 机制 —— DeerFlow 已有
- 沙箱调度器 —— DeerFlow provisioner 已有
- MCP 客户端、skill 加载器 —— DeerFlow 已有
- 模型厂商适配层 —— DeerFlow 已有（LangChain 类路径）
- OIDC/JWT 校验 —— DeerFlow 已有

**平台要写这些**：

- 租户、成员、RBAC、配额、审计
- Agent 定义的产品化模型（可见性、版本、发布流程）与到 AgentConfig 的投影
- 模型 / MCP / Skill 目录，以及到 `config.yaml` / `extensions_config.json` 的下发链路
- 租户中间件（守卫、配额、审计）
- Console（创建器、目录、配额看板）
- 知识库 / Channel / A2A 的适配层
- K8s overlay + Istio 策略

## 13. 运行时集成事实（实跑验证）

以下全部来自本地闭环实跑（见 [local-runbook.md](local-runbook.md)），不是文档转述。

### 13.1 内部认证的优先级与 CSRF

- `AuthMiddleware` 先判定内部令牌（`X-DeerFlow-Internal-Token`），再判定会话 cookie。
  内部令牌有效时，用户是 `get_internal_user(owner_user_id)` 造出来的合成用户，
  `X-DeerFlow-Owner-User-Id` 决定其 `id`（经 `make_safe_user_id` 归一化）。
  **因此服务账号的会话 cookie 与内部令牌可以共存，租户归属不会丢。**
- CSRF 双提交保护覆盖**所有** `POST/PUT/DELETE/PATCH`（auth 端点与 webhook 除外），
  **包括带内部令牌的调用**。要求 `csrf_token` cookie 与 `X-CSRF-Token` 头同时存在且一致。
- `csrf_token` cookie 由 auth 端点的 POST 响应下发（`Set-Cookie`），
  所以控制面用服务账号登录一次即可长期持有。
- `DEER_FLOW_AUTH_DISABLED=1` 会同时关闭 CSRF 与认证，
  但此时所有匿名请求都以合成用户 `default` 身份执行——**租户隔离会失效，不要用**。

### 13.2 中间件的异步钩子是强制的

网关异步驱动 agent。只实现 `wrap_model_call` 而不实现 `awrap_model_call`，
运行会以 `Asynchronous implementation of awrap_model_call is not available` 失败；
工具钩子同理（`wrap_tool_call` / `awrap_tool_call` 必须成对提供）。

### 13.3 extensions.middlewares 的两种形态

| 形态 | 支持版本 | 能带参数 |
| --- | --- | --- |
| `"pkg.mod:Class"` | 全部 | 否 |
| `{class, kwargs, apply_to}` | 较新的上游 | 是，`apply_to` 取 both/lead/subagent |

类路径形态无法传构造参数，平台中间件因此从环境变量读取控制面地址。

### 13.4 postgres_schema 与同步引擎

`database.postgres_schema` 把 DeerFlow 的表放进指定 schema。当前上游的**同步**引擎
（`app_sync_sqlalchemy_url`，供 `agent_storage.backend: db` 使用）也会应用
`search_path`；**旧版本只对异步引擎生效**，此时设置会让同步 agent store 找不到表。

Postgres 默认 `search_path` 是 `"$user", public`，`"$user"` 会命中与连接角色同名的
schema 并遮蔽 `public`。平台自己的 schema 名必须与数据库角色错开。

### 13.5 健康检查

旧镜像只有 `GET /health`；当前上游另有 `GET /health/ready`，会并发探活数据库、
checkpointer、Redis stream bridge 与 provisioner。

### 13.6 镜像发布状态

上游**没有**发布可拉取的容器镜像（`ghcr.io/bytedance/deer-flow` 不存在），
必须从源码构建。构建需要 `UV_EXTRAS=postgres`（`asyncpg`、`psycopg[binary]`、
`psycopg-pool`、`langgraph-checkpoint-postgres`）；缺 `langgraph-checkpoint-postgres`
会让网关在启动时直接 ImportError。

上游 `backend/Dockerfile` 使用 `uv sync --locked`，若仓库的 `uv.lock` 与
`pyproject.toml` 不同步则构建会失败，去掉 `--locked` 即可。

### 13.7 认证端点

| 端点 | 用途 |
| --- | --- |
| `GET /api/v1/auth/setup-status` | 是否还没有管理员账号 |
| `POST /api/v1/auth/initialize` | 创建第一个管理员（仅当无管理员时） |
| `POST /api/v1/auth/register` | 注册普通账号 |
| `POST /api/v1/auth/login/local` | 表单登录，下发 `access_token` 与 `csrf_token` cookie |

邮箱域名不能是保留名（`.local` 会被 `EmailStr` 拒绝）。

## 14. 目录下发的运行时约束（实跑验证）

平台把模型 / MCP / Skill 目录交给 DeerFlow，靠的是它自己的**管理端 API**，
不是改配置文件。四条约束值得单独记下来。

### 14.1 管理端 API 要的是管理员，内部令牌不算

`is_admin_user` 只认 `system_role == "admin"`。内部令牌造出来的合成用户角色是
`internal`，**内部令牌拿不到管理员权限**，会话 cookie 也就不会被采用。

所以平台需要两套客户端：

| 客户端 | 身份 | 用途 |
| --- | --- | --- |
| `DeerFlowClient` | 内部令牌 + `X-DeerFlow-Owner-User-Id` | 租户范围的 Agent CRUD、run、thread |
| `DeerFlowAdminClient` | 管理员会话 cookie | 目录 API（模型 / MCP / Skill） |

管理员账号在全新部署上由平台通过 `POST /api/v1/auth/initialize` 自建
（该路由只在还没有任何管理员时可用，已初始化时返回 409，属正常情况）。

### 14.2 stdio MCP 的可执行名有白名单

API 写入的 stdio MCP server 只允许 `npx` 和 `uvx`，可用
`DEER_FLOW_MCP_STDIO_COMMAND_ALLOWLIST` 扩展（逗号分隔）。
`command` 也不能带路径分隔符，参数一律放 `args`。

### 14.3 `mcp_plugins` 里放的是 installation id

Agent 的 `mcp_plugins` 白名单比对的不是 server 名，而是 installation id。
默认它是 `uuid5(NAMESPACE_URL, "deerflow:mcp:<server 名>")`——一个不透明的 UUID。

解决方式：在 server 条目里显式写 `capability.id`，把 installation id 钉成
人可读且稳定的字符串。平台在渲染 MCP 条目时统一写这个字段，
于是同一个 id 同时出现在目录里和 Agent 的白名单里。

### 14.4 托管模型的更新是读-改-写

`ManagedModelStore.save` 在目标模型已存在且 `expected_revision` 不匹配时返回 409
（`Model changed or already exists; reload before saving`）。
所以同步必须先 `GET /api/managed-models` 拿到当前 revision，再带上它去 PUT。

### 14.5 Skill 的目录层级

Skill 发现按分类目录走：`<skills.path>/public/<skill 名>/SKILL.md`
（同级还有 `custom`、`legacy`、`integrations`）。只把 skill 目录直接铺在根下不会被发现。
`skills.path` 指向网关可见的路径（容器里是 `/app/skills`），
`skills.container_path` 保持 `/mnt/skills`（沙箱内可见的路径）。

### 14.6 三条通道的热生效方式

| 目录 | 接口 | 生效方式 |
| --- | --- | --- |
| 模型 | `PUT /api/managed-models` | `get_app_config()` 每次都会 `merge_managed_models`，按内容签名重算 |
| MCP | `PUT /api/mcp/config` | 写 `extensions_config.json`，按内容签名热重载 |
| Skill | `PUT /api/skills/{name}` | 写 `extensions_config.json` 的 skills 段并失效提示缓存 |

三者都不需要重启网关。
## 15. 绑定与可观测性的运行时事实

### 15.1 MCP 与 Skill 是两层，Agent 白名单只是其中一层

- `AgentConfig.mcp_plugins` / `AgentConfig.skills` 是**可见性**白名单。
- `extensions_config.json` 的 `mcpServers.<id>.enabled` 与 `skills.<name>.enabled`
  是**部署启停状态**。
- `selected_mcp_server_names` 与 `_available_skill_names` 都只从**启用**的条目里匹配，
  所以白名单指向一个已停用的条目时，结果是空集——**静默失效，不报错**。

平台因此在发布前做校验，把静默失效变成明确报错。

### 15.2 Skill 正文不是默认进提示词的

DeerFlow 的 skill 有两条注入路径：

| 路径 | 触发 | 注入内容 |
| --- | --- | --- |
| 斜杠激活 | 用户输入 `/skill-name` | `<slash_skill_activation>` + 完整 `<skill>` 正文 |
| 元数据 | 普通轮次 | `<available_skills>` 里的**名字与描述** |

所以普通轮次里模型只看到 skill 的名字和描述，正文要靠 `describe_skill` 工具取
（`skills.deferred_discovery` 打开时连描述都不注入，只留 `<skill_index>`）。
验证 skill 绑定是否生效，要看**可见集合**（`available_skills`）或模型列出的 skill 名，
而不是指望正文出现在提示词里。

### 15.3 网关采纳传入的 X-Trace-Id

`backend/app/gateway/trace_middleware.py` 用 `request_trace_context(incoming_trace_id)`，
而 `request_trace_context` 明确「*trace_id* 是传入的 `X-Trace-Id`；缺失或不可用才换成新生成的」。

但 **run** 那一层的 trace id 是 `ensure_trace_id()` 自己生成的，并且**刻意不读**调用方
在 `config["metadata"]` 里塞的值：

> A `deerflow_trace_id` the caller sent in `config["metadata"]` is overwritten
> rather than read: honouring it would let the persisted run disagree with the
> `X-Trace-Id` and the log lines the same request already produced.

结论：**靠请求头传播，不靠 metadata**。控制面把 trace id 放在 `X-Trace-Id` 里发过去，
整条请求（run、事件、日志、audit）就共用同一个 id。

打开 Langfuse 后，同一次 run 还会带上 `metadata.deerflow_trace_id`，可与平台
日志里的 `trace_id` 对上。Langfuse 的 session 用 LangGraph `thread_id`。

### 15.4 CSRF 双提交保护覆盖内部调用

状态变更路由要求 `csrf_token` cookie 与 `X-CSRF-Token` 头同时存在且一致，
内部令牌**不豁免**。控制面因此用一个服务账号登录一次拿到 cookie，
在状态变更调用上回带该 cookie 与头。
