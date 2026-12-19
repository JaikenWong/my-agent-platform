# my-agent-platform 架构设计

> 图文版：[architecture.html](architecture.html) · 需求清单：[requirements.md](requirements.md) ·
> 文档地图：[README.md](README.md)

> 状态：v1 设计基线（2026-12）
> 决策依据：DeerFlow 2.0 源码核验（commit `3d02b936`），详见 [deerflow-integration.md](deerflow-integration.md)

## 1. 目标与范围

做一个多租户 Agent 平台，让用户通过配置（提示词、工具、MCP、Skill、模型）创建 Agent，
Agent 默认由 DeerFlow 2.0 Harness 运行。平台不是另一个 Agent 框架，而是
**DeerFlow 之上的产品化控制面**。

明确不做的：

- 不 fork、不魔改 DeerFlow 源码（关键约束，决定了下面所有设计）
- 不自建 Agent 编排引擎（不写 LangGraph 图，不实现 sub-agent 调度）
- 不自建沙箱调度器（复用 DeerFlow 的 sandbox provider，含 Kubernetes 模式）

## 2. 总体架构

DeerFlow 是默认执行框架。按租户启用的 [DSH / Pi 独立执行进程](native-runtime.md)复用平台运行表和预算账本。
`native_runners` 保存在线租约和允许的模型、框架及工具环境。`runs.native_target` 保存每轮执行配置。
独立队列状态 `native_queued` 和 `native_running` 只供专用进程领取，API 映射为既有的 queued / running。控制面负责准入、结算和超时清扫。

独立的 [Harness 对照测试](harness-lab.md)在本地启动各框架核心，
默认用合成任务和脚本模型。显式运行 `compare.py --live` 时，父进程将各框架的用户输入和工具回传与固定任务逐项比对，再用统一提示、工具定义和采样参数调用 DeepSeek。各框架自行执行工具循环。独立 CLI 不访问平台数据库或复用业务会话，不改变 Agent 的运行路由，也不计入业务租户的预算账本。

独立的矩阵脚本通过标准输入输出转交固定的订单查询参数，只有测试工具在被测环境内执行。
评测中心可以读取静态快照、导入 JSON 和生成本机命令。在线回放走独立的评测队列，浏览器只能选择固定的框架、环境、用例和次数。控制面不需要挂载 Docker 套接字或持有评测模型凭据。

```mermaid
sequenceDiagram
  participant C as 评测中心
  participant A as 控制面
  participant DB as PostgreSQL
  participant W as 租户评测进程
  W->>DB: 注册可用框架和环境，续租 45 秒
  C->>A: POST /lab/jobs
  A->>DB: 鉴权后锁定租户执行槽，检查能力和在途任务
  A-->>C: 202 + 任务 ID
  W->>DB: 领取 queued 任务，标记 running
  loop 按组合串行执行，执行期间不持有数据库锁
    W->>W: 启动原生循环，回放合成任务
    W->>DB: 校验租约、任务状态和组合，追加结果
    C->>A: 查询进度或取消
  end
  C->>A: 按租户读取报告与基线
```

`lab_runners` 保存每租户唯一执行槽，`lab_jobs` 保存发起人、计划、状态和各组结果。发起和取消需 `lab:write`，历史和详情需 `lab:read`。执行进程使用独立数据库会话，只运行离线回放。槽过期后旧进程不能写回，未完成的任务对外显示为中断，新进程注册时将中断状态写入数据库。运行说明见 [Harness 评测](harness-lab.md)。

### 2.1 组件与职责

| 组件 | 技术 | 职责 | 是否本平台自研 |
| --- | --- | --- | --- |
| `platform-console` | 无构建步骤的单页应用（规划中迁 Next.js） | Agent 创建器、模型目录、发布、对话 | 是 |
| `platform-control-plane` | FastAPI + Postgres | 租户/RBAC、Agent 注册表、目录、配置下发、配额计量、审计 | 是 |
| `deerflow-gateway` | 原生 DeerFlow | Agent 定义 CRUD、执行运行时、沙箱、记忆、子 Agent | **否，直接复用** |
| `platform-adapters` | FastAPI | 知识库接入、A2A 适配、Channel 桥接 | 独立服务规划中。知识库目录、Channel 与 A2A 单轮文本适配已在控制面实现 |
| `platform-middlewares` | DeerFlow AgentMiddleware | 租户守卫、配额熔断、工具二次确认、审计埋点 | 是（以插件注入） |

控制台的六个视图（工作室 / 渠道 / 可观测性 / 知识库 / 模型 / MCP / Skill）、
每个视图调哪些接口、界面长什么样，见 [console.md](console.md)（带真实截图）。

```mermaid
flowchart LR
  subgraph edge["边缘"]
    Browser["浏览器 / 控制台"]
    Feishu["飞书 IM"]
  end
  subgraph platform["平台控制面（自研）"]
    CP["control-plane<br/>目录 · 身份 · 配额 · 审计 · 渠道"]
  end
  subgraph runtime["执行面（原生 DeerFlow，零改动）"]
    GW["deerflow-gateway"]
    MW["platform-middlewares<br/>注入进程内"]
    Sandbox["沙箱 Pod"]
  end
  DB[("Postgres<br/>platform_data + deerflow")]
  Redis[("Redis")]

  Browser -->|"会话 Cookie"| CP
  Feishu -->|"事件 / 卡片回调"| CP
  CP -->|"内部令牌 + owner 头"| GW
  GW --> Sandbox
  MW -.->|"extensions.middlewares"| GW
  CP --- DB
  GW --- DB
  GW --- Redis
```

> 图文版拓扑与链路卡片见 [architecture.html](architecture.html)。控制面与执行面之间只有两条通道：DeerFlow 已有的 HTTP API，和进程内注入的 middleware。

### 2.2 关键数据流

主链路都只经过上游 DeerFlow **已经有的** API 与扩展点。下面用流程图对照文字步骤。

**① 创建并发布 Agent**

```mermaid
flowchart TD
  A["控制台提交定义"] --> B["control-plane 校验<br/>目录归属 / 能力绑定 / 知识库"]
  B -->|任一不成立| R["409 拒绝"]
  B -->|通过| C["投影：平台定义 → AgentConfig + SOUL.md"]
  C --> D["POST /api/agents → 网关落库"]
```

**② 一次对话**

```mermaid
sequenceDiagram
  participant UI as 控制台
  participant CP as control-plane
  participant GW as deerflow-gateway
  UI->>CP: 会话 Cookie（飞书 SSO / 开发头）
  CP->>CP: 解析 principal（租户 + 用户）
  CP->>GW: 内部令牌 + Owner-User-Id + X-Trace-Id
  GW->>GW: 载入定义 → middleware 链 → 沙箱 → 执行
  GW-->>CP: 运行时事件并进同一条 trace
  CP-->>UI: 可观测性页展示
```

**③ 能力绑定与目录下发**

```
平台目录（模型 / MCP / Skill）
   -> 同步时下发**全量并集**（DeerFlow 侧看到的是部署的全集）
   -> Agent 侧只写自己要用的那几项（白名单收窄）
   -> 三条通道都走管理端 API，改完热生效，不用重启网关
```

**④ 知识库绑定**

```
知识库目录（租户名 <-> provider 的 dataset id）
   -> Agent 写 knowledge.bases（按名字）
   -> 平台解析成 dataset id，按 DeerFlow 的 KnowledgeScope 契约校验
   -> 投影成 AgentConfig.knowledge_scope
```

**⑤ 渠道对话（飞书机器人 → 平台对话）**

```mermaid
sequenceDiagram
  participant User as 飞书用户
  participant FS as 飞书
  participant CP as control-plane
  participant GW as deerflow-gateway
  User->>FS: 发消息
  FS->>CP: 事件回调
  CP->>CP: 验真（签名 / Token / 解密）
  CP->>CP: 绑定决定租户 + Agent（消息本身不定归属）
  CP->>GW: 用发布者 DeerFlow 身份起 run
  Note over GW: 租户中间件照常判定配额与审计
  GW-->>CP: 结果
  CP-->>FS: 回包原会话
```

**⑥ 一次长任务的执行面（已落地第一片）**

```
请求：控制台/渠道 -> control-plane -> 写一行 run（queued）-> 立刻返回 run 句柄
执行：worker 从库里领取（FOR UPDATE SKIP LOCKED + 租约）-> 调网关起 run -> 落状态/用量/调用链
回包：渠道场景由 worker 把答案送回原会话；控制台用 GET /runs/{id} 取结果
```

run 的状态机：`queued -> running -> succeeded | failed | interrupted | paused`（`paused` 非终态，见 ⑦）。
**在飞中的 run 租约过期后变成 `interrupted`，不会自动重放**——
副作用可能已经发生，重跑就是做两遍。

```mermaid
stateDiagram-v2
  [*] --> queued
  queued --> running: worker 领取
  running --> succeeded
  running --> failed
  running --> interrupted: 租约过期
  running --> paused: 路径 B interrupt
  paused --> queued: resume_command
  note right of interrupted: 不自动重放
```

时限也分开了：CRUD 调用 30s，**run 单独 600s**（`PLATFORM_DEERFLOW_RUN_TIMEOUT_SECONDS`），
否则真实任务（工具 + 沙箱）会让平台先放弃、而网关继续烧 token，答案与用量都不落库。

**⑦ 工具二次确认（飞书，路径 B 默认 / 路径 A 后备）**

渠道 run 里，Agent 定义的 `confirmation` 策略命中工具时：中间件向控制面 check → 控制面发飞书交互卡片 →
**路径 B**：中间件 `interrupt()`，run 进入 `paused`（释放 worker 与租约、预留保留）；原发言人点击或超时后
run 回到队列，用 `command.resume` 在**同一线程的检查点**继续，工具在原位置执行或带着拒绝原因返回。
**路径 A**（`mode: refuse`，或中间件不能 interrupt 时的自动退回）：本轮 ToolMessage 拒绝，点完另开一轮。
详见 [§7.3](#73-工具二次确认飞书路径-a--路径-b) 与 [adr/0012](adr/0012-飞书确认路径B暂停恢复.md)。

```mermaid
stateDiagram-v2
  [*] --> queued
  queued --> running: worker 领取
  running --> paused: Gateway waiting_for_input\n(interrupt 绑定确认行 · budget.hold)
  paused --> queued: 点击 / 超时 → resume_command\n(CAS，仅一个赢家)
  running --> succeeded
  running --> failed
  running --> interrupted: 租约过期
  paused --> failed: 暂停超限且无人可答
```

事件按水位续拉已落地（[adr/0008](adr/0008-执行面三段分离.md)）。

> 完整的拓扑图与链路卡片见 [architecture.html](architecture.html)。

### 2.3 为什么是「包裹 Gateway」而不是「自建 Runtime」

核验后有三个决定性事实（详见集成清单）：

1. `create_deerflow_agent()` 是**纯参数 SDK 工厂**——不读 YAML、不依赖进程级全局状态。
   自建 Runtime 确实可行，但意味着要自己接管会话、流式、checkpoint、沙箱生命周期，
   等于重写 DeerFlow 的一半。
2. DeerFlow **自带完整 Agent 定义 CRUD API**（`/api/agents`），字段覆盖了
   prompt / tools / MCP / skill / 模型行为，平台要做的只是加租户维度。
3. `agent_storage.backend=db` 让 Agent 定义落 Postgres，**跨节点共享**——
   Gateway 写、graph 子进程读，多副本部署天然一致。

结论：平台做控制面，Gateway 做执行面，中间用 DeerFlow 已有的 API 与扩展点连接。
代价是接受 DeerFlow 的运行时语义（沙箱模型、middleware 链、checkpoint 机制），
收益是上游可升级、平台代码不背着 harness 的复杂度。

## 3. 租户模型与身份映射

### 3.1 实体

```
Tenant (组织)
  +-- User (成员)
        +-- Agent (自定义 Agent 定义)
              +-- Conversation / Thread
```

平台侧用 Postgres 独立 schema 承载租户、成员、RBAC、配额。
**不**复用 DeerFlow 的 `agents` 表存平台元数据——那张表的 owner 是 DeerFlow，
平台的数据另起 schema，避免上游升级时冲突。

### 3.2 身份映射（零 fork 的关键）

DeerFlow 的租户隔离基础是 `user_id`：Agent 定义按 `(user_id, name)` 唯一，
内存、上传物、子 Agent 目录都按 `user_id` 分桶。

映射规则：

```
deerflow_user_id = make_safe_user_id(f"{tenant_id}:{user_id}")
```

- `make_safe_user_id` 是 DeerFlow 自带的字符集归一化（`runtime/user_context.py`），
  平台不自己实现，直接复用，避免两边归一化规则漂移。
- DeerFlow 的 `user_id` 列是 `VARCHAR(64)`。归一化结果不超过 64 的保持原样，
  已有短 id 的线程和已发布 Agent 继续可用。超长结果（飞书租户 UUID +
  union_id 常见）改写成 `{namespace}-{sha256}`，仍不超过 64。登录和会话解析
  会把 `users.deerflow_user_id` 刷新成新值。超长旧 id 写不进 DeerFlow，
  因此没有需要搬迁的上游线程。
- 映射结果写入平台映射表，**由 control-plane 计算并缓存**。

### 3.3 认证链路

平台在**自己的边界**上认证用户，然后用内部令牌代用户调用 DeerFlow。
DeerFlow 全程不知道有 OIDC 这回事——**零 fork**。

身份提供方是可插拔的（`app/auth/`），平台只依赖一个接口：

```
IdentityProvider.authorize_url(state, redirect_uri) -> str
IdentityProvider.exchange(code, redirect_uri)      -> ExternalIdentity
```

| provider | 用途 |
| --- | --- |
| `dev` | 本地开发：仍然认 `X-Platform-Tenant` / `X-Platform-User` 两个占位头 |
| `feishu` | 飞书企业自建应用：OAuth 授权码 + `user_info` |

飞书**不是标准 OIDC**：没有 discovery、没有 JWKS 签名的 id_token，
认证走的是 `app_access_token` → `user_access_token` → `user_info` 三步，
所以它是一个专用适配器，而不是通用 OIDC 客户端。

会话存在平台数据库里（`platform_data.auth_sessions`），不是自签 JWT：

- 登出可以立刻撤销（自签 JWT 做不到，除非再维护一份黑名单）
- 多副本通过数据库共享，不需要额外的会话存储
- 只存 token 的哈希，数据库泄露不会直接交出可用会话
- Cookie 是 HttpOnly + SameSite=Lax

登录流程：

```mermaid
sequenceDiagram
  participant B as 浏览器
  participant CP as control-plane
  participant IdP as 身份提供方（飞书等）
  B->>CP: GET /platform/v1/auth/login
  CP->>CP: state 写入 HttpOnly Cookie
  CP-->>B: 307 到提供方
  B->>IdP: 授权
  IdP-->>B: 带 code 回调
  B->>CP: GET /auth/callback?code=&state=
  CP->>CP: 比对 Cookie state（防 CSRF）
  CP->>IdP: 换 token → user_info
  CP->>CP: 映射租户/用户 → 建会话
  CP-->>B: 307 回控制台
```

**租户映射**：提供方给的是"外部租户"（飞书是企业 `tenant_key`），
平台用 `platform_data.identity_links` 把它映射到平台租户；
第一次登录时按 `<provider>-<external_tenant>` 建租户，之后管理员可以把
这个映射改到已有租户上。用户的稳定标识取 `union_id`——
飞书返回的邮箱是管理员导入的、用户本人没有实时验证过，
所以平台**不拿邮箱当登录凭证**。

角色（`users.role`）来自平台配置里的管理员名单（`PLATFORM_ADMIN_SUBJECTS`），
不是客户端自称的请求头。

DeerFlow 原生也支持 provider-agnostic OIDC（RFC 8414 discovery + JWKS，
且对 issuer 做固定校验）与本地 JWT（`AUTH_JWT_SECRET`），
所以让 DeerFlow 自己也用同一个提供方登录是**配置的事**，不是代码的事；
但平台的认证必须在平台这一层做完，所以主路线是上面这条。

### 3.3.1 角色与权限

角色**只来自身份提供方**（Keycloak 的 `realm_access.roles`、普通的
`roles` / `role` / `groups` claim，或配置的管理员名单），客户端不能自称。
权限按 `resource:action` 命名，与 DeerFlow 自己的权限名对齐。

| 角色 | 能做什么 |
| --- | --- |
| `owner` | 全部 |
| `admin` | 全部（成员管理是 owner 专属，接口还没做） |
| `member` | 本租户的 Agent（读/写/发布）+ 目录只读 + 自己的调用链；**不能**改部署级目录，也不能看租户审计 |

每个路由显式声明所需权限（`Depends(require_permission("catalog:write"))`），
权限表集中在 `app/auth/roles.py`。拒绝是 403，且带上角色与权限：
`the role 'member' is not allowed to catalog:write`。

内部回调端点（审计、配额）不参与角色判定：它们是网关进程回调的，
按 DeerFlow 的 user id 反查租户。

### 3.4 隔离的四层叠加

| 层 | 机制 | 失效时的表现 |
| --- | --- | --- |
| 身份 | OIDC/JWT -> `user_id` | 未认证请求无法解析用户上下文 |
| 存储 | `agents` 表 `(user_id, name)` 唯一约束 | 跨租户读他人 Agent 变成 404 |
| 运行时 | 注入的租户中间件 | 越权调用被拒绝并计入审计 |
| 网络 | Istio AuthorizationPolicy | 非授权服务间调用被拒绝 |

单层都不够：例如去掉运行时中间件后，跨租户读仍被存储层挡住；但如果未来某条路径
绕过 `user_id` 解析（例如内部 CLI），网络层与中间件是兜底。

## 4. Agent 定义模型

### 4.1 平台侧模型 vs DeerFlow 侧模型

平台维护自己的 Agent 定义（面向用户、面向产品），在发布时**投影**为 DeerFlow 的
`AgentConfig` + `SOUL.md`。两者不是同一个 schema。

| 平台概念 | 投影到 DeerFlow |
| --- | --- |
| `name` | `AgentConfig.name`（小写，^`[A-Za-z0-9-]+$`） |
| `system_prompt` | `SOUL.md` 内容（**独立文件**，不是 config 字段） |
| `instructions` / 补充约束 | `lead_prompt_overlay.prepend/append` |
| `model.ref` | `AgentConfig.model`（指向 config.yaml 里的 model profile 名） |
| `model.overrides` | `AgentConfig.model_settings{temperature,max_tokens}`、`thinking_enabled`、`reasoning_effort` |
| `tools.groups` | `AgentConfig.tool_groups` |
| `mcp.installations` | `AgentConfig.mcp_plugins` |
| `skills.enabled` | `AgentConfig.skills` |
| `subagents.allowed` | `AgentConfig.allowed_subagents` |
| `knowledge.scope` | `AgentConfig.knowledge_scope` |
| `runtime.memory_enabled` | `AgentConfig.memory_enabled` |
| `limits.token_budget` | `token_budget`（config 级，平台按 Agent 覆写） |

平台额外持有而 DeerFlow 不知道的：租户归属、可见性（私有/租户内共享/平台公开）、
版本号、发布状态、配额绑定、审计元数据。

### 4.2 生命周期

```
draft --publish--> published --archive--> archived
  |                    |
  +---delete-----------+--> (软删除，保留审计与用量)
```

- **draft**：只在平台库里存在，未投影到 DeerFlow。
- **publish**：平台校验通过 -> 调 `POST /api/agents` 投影 -> 记录 DeerFlow 侧名称。
  失败则发布状态为 failed，平台保留 draft 不受影响。
- **update**：平台先更新自身库，再调 `PUT /api/agents/{name}`。DeerFlow 的更新面只覆盖
  「受管字段」，其余字段（当前是 `github`）原样保留——平台不要自行重写整个 config 文档。
- **archive**：停用投影（可选择从 DeerFlow 删除或仅标记），不再接受新会话。

### 4.3 契约

平台侧 Agent 定义以 [schema/agent-definition.v1.json](../schema/agent-definition.v1.json)
为准（JSON Schema，`v1` 版本号，`additionalProperties: false`）。控制面与 console
共用同一份 schema，CI 中做一致性校验。

## 5. 模型与厂商接入

### 5.1 两级模型目录

DeerFlow 有两套模型配置，语义不同，平台要分开用：

| | `config.yaml` 的 `models[]` | `ManagedModel` 加密目录 |
| --- | --- | --- |
| 性质 | 静态配置，运维手写 | 管理员动态维护，落加密文件 + 本地密钥 |
| 字段 | `use` 类路径、`api_base`、`api_key`、`context_window`、`supports_*`、`pricing` | `provider`、`model`、`base_url`、`api_key`、`context_window`、`reasoning` |
| 变更生效 | 改文件 + 重载 | API 写入，即时 |
| 适用 | 平台级「官方模型」 | 租户自带模型（BYOK） |

平台策略：

1. **平台模型**：control-plane 以管理员身份写入 DeerFlow `config.yaml` 的 `models[]`，
   用 `api_key: $ENV_VAR` 形式引用 Secret，密钥不进仓库也不进平台库。
2. **租户 BYOK 模型**：写入 DeerFlow 的 managed models 目录（加密），租户只能看到自己
   有权使用的模型；平台不代持、不透传租户密钥到别的服务。
3. **用户选择**：Agent 定义里只存模型**引用名**，不存 endpoint/key。运行时通过
   `AgentConfig.model` 解析——DeerFlow 对未知模型名会在创建 Agent 时报 422，
   平台在发布阶段就先校验，减少运行期才发现的错误。

### 5.2 已核验的厂商接入路径

DeerFlow 通过 LangChain 类路径接厂商，`use` 字段格式为 `module.path:ClassName`。
已核验可用：

| 厂商 | `use` |
| --- | --- |
| OpenAI | `langchain_openai:ChatOpenAI` |
| Anthropic | `langchain_anthropic:ChatAnthropic` |
| DeepSeek | `langchain_deepseek:ChatDeepSeek` |
| Gemini | `deerflow.models.gemini:*` |
| MiniMax | `deerflow.models.patched_minimax:*` |
| StepFun | `deerflow.models.patched_stepfun:*` |
| MiMo | `deerflow.models.patched_mimo:*` |
| vLLM 自托管 | `deerflow.models.vllm_provider:*` |
| Claude Code OAuth | `deerflow.models.claude_provider:ClaudeChatModel` |
| Codex CLI | `deerflow.models.openai_codex_provider:CodexChatModel` |

任意 OpenAI 兼容端点走 `langchain_openai:ChatOpenAI` + `api_base` 即可，
所以「支持任意厂商」在 DeerFlow 侧不是问题，**平台侧要解决的是密钥管理与配额归属**。

### 5.3 配额与限流

- **进程内 RPM**：DeerFlow 的 `request_admission`（`requests_per_minute` + `group`）
  是**进程级**的，多副本要按副本数切分额度，不能当成集群配额。
- **平台侧硬约束**：token 预算由 `token_budget` 配置（`max_tokens`、`warn_threshold`、
  `hard_stop_threshold`）在 harness 层熔断；平台另在租户中间件里做**集群级**计量与拒流。
- 两者分工：DeerFlow 管「单次运行别烧穿」，平台管「租户别把集群烧穿」。

### 5.4 配额：预留 → 结算（run 级，2026-12-16 起）

配额分**准入**与**在途**两道，中间用预留账本连起来（[adr/0009](adr/0009-预算预留结算.md)）：

```mermaid
sequenceDiagram
  participant C as 调用方（API / 渠道 / 确认后续）
  participant CP as 控制面（Postgres 账本）
  participant W as worker
  participant GW as 网关 + quota 中间件
  C->>CP: 提交 run
  CP->>CP: 租户锁 → 算 available → 预留 cap（与 run 行同一事务）
  alt 无额度 / 账本不可用
    CP-->>C: 429 / 503（写明谁拒绝、为什么），不落 run
  else 预留成功
    CP-->>C: 202 run_id
    W->>CP: 领取 → 标记已派发（记 thread 基线）
    W->>GW: 跑 run
    GW->>CP: 每次模型调用前 GET /quota（已确认消耗用尽 → 429 + reason）
    W->>CP: 终态：用量快照 + 结算（同一事务）
  end
```

| 数 | 含义 | 来源 |
| --- | --- | --- |
| `charged` | 已确认消耗 | 窗口内 `usage_records` + 窗口内 `forfeited` 预留的整笔 cap |
| `reserved` | 已占未结算 | `budget_reservations` 里 `state = reserved` 的 cap |
| `available` | 新 run 还能预留多少 | `limit - charged - reserved` |

全部从落库行一条语句读出，多副本一致；`GET /usage` / `GET /quota/{user}` / `/metrics` 分列透出。
结算矩阵：派发前失败 → 释放；终态且用量可读（失败 / 超时也算）→ 按实际，差额返还；
派发后结果未知（用量不可读、worker 死亡）→ 扣满 cap；暂停态（R-8.12 路径 B）→ 保持预留、不记用量。

控制面不可达时：**准入 fail-closed**（没有预留就没有 run，503），**在途**由中间件 `fail_open` 决定，
生产默认 **false**（fail-closed，与 Authz / Confirm 对齐）；要抖动容忍可在部署里改回 `true`。
两者的提示都写明「谁拒绝 / 策略是什么」。
尚未做：cap 下发 DeerFlow（上游「按 run 覆盖 cap」契约未核验）、模型调用层占用。

## 6. MCP / Skill / 工具接入

### 6.1 MCP

- **注册表在平台**：control-plane 维护租户级 MCP server 目录（含 stdio / http / sse 三类
  transport、凭据引用、超时、路由偏好）。
- **下发到 DeerFlow**：写入 `extensions_config.json` 的 `mcpServers`。
  该文件**支持热重载**——按内容签名校验，多 Pod 共享卷时自动收敛，无需逐 Pod 重启。
  这正是平台做「目录 -> 运行时」下发的主通道。
- **按 Agent 收敛**：DeerFlow 的 `AgentConfig.mcp_plugins` 是 MCP installation ID 白名单
  （`None`=全量，`[]`=禁用），平台用它实现「这个 Agent 只能用这几个 MCP」。
- **凭据**：平台存引用（Secret 名），不落明文；下发时渲染成 `$ENV_VAR` 形式，
  由 K8s Secret 注入到 Gateway Pod 的环境变量。
- **路由**：`mcpServers.<id>.routing{mode,priority,keywords}` 是**软提示**（偏好而非强制），
  平台不要把它当成硬路由保证。

### 6.2 Skill

- Skill 是 Markdown 定义的能力模块，按需渐进加载。
- 平台维护 skill 目录与审核态（DeerFlow 侧有 `skill_scan_config`、`skill_mutations`、
  `contracts/skill_review/*` 可参考），发布后写入 `extensions_config.json` 的 `skills`。
- Agent 维度用 `AgentConfig.skills` 白名单收敛。

**审核态与灰度（R-2.9，[ADR-0011](adr/0011-skill-审核态与灰度.md)）**

```mermaid
flowchart LR
  D["draft"] -->|submit| P["pending"]
  P -->|"approve（owner ≠ 提交人）"| A["approved"]
  P -->|"reject + 原因"| R["rejected"]
  A -->|"reject = 撤销"| R
  R -->|submit| P
  A --> G{"灰度：all / 所属租户 + 名单"}
  G -->|"覆盖本租户 且 enabled"| Open["部署开关 on · 可进白名单与投影"]
  G -->|否| Hidden["对该租户阻止（可读原因）"]
```

- 未批准的 skill 过三道门：部署开关（`sync_skills` 只对「已批准且 enabled」推 on）、
  发布校验（`check_bindings`，409）、投影（`_project_skills`，最后一道）。判定全部从
  `skill_catalog` 落库数据现算，多副本一致。
- 部署开关是全局的，租户差异靠白名单；「继承默认」的 Agent 在存在对本租户隐藏的已开 skill 时，
  投影会写成显式列表。
- 审计：每个动作一条 `audit_logs`（`resource_type=skill`），`GET /catalog/skills/{name}/reviews` 读回。

### 6.3 内置工具

用 `AgentConfig.tool_groups` 白名单选择。平台需暴露「有哪些工具组」给用户选——
DeerFlow 已提供 `GET /api/agent-tool-groups`。

### 6.4 目录下发链路

模型 / MCP / Skill 三本目录由平台持有真源，同步时经 DeerFlow 自己的**管理端 API**
下发，而不是改它的配置文件。这样三个维度都是**热生效**——网关不重启。

```
平台目录表 ──渲染──▶ DeerFlow admin API ──▶ DeerFlow 运行时
  model_catalog        PUT /api/managed-models     托管模型（按内容签名合并进配置）
  mcp_servers          PUT /api/mcp/config         extensions_config.json 的 mcpServers
  skill_catalog        PUT /api/skills/{name}      extensions_config.json 的 skills
```

**两套身份，两套客户端**：

| 客户端 | 身份 | 覆盖范围 |
| --- | --- | --- |
| `DeerFlowClient` | 内部令牌 + `X-DeerFlow-Owner-User-Id` | 租户范围：Agent CRUD、run、thread |
| `DeerFlowAdminClient` | 管理员会话 cookie | 部署范围：模型 / MCP / Skill 目录 |

内部令牌**不是**管理员（角色是 `internal`），所以目录 API 必须用真实管理员会话。
管理员账号在全新部署上由平台自动创建。

**三种目录的所有权语义**（明确写死，避免歧义）：

- **模型**：只做 upsert。删除只走显式删除接口，绝不因为一次同步把运维自建的模型清掉。
- **MCP**：平台拥有整张 server map。同步即替换——DeerFlow 的接口以整张表为单位。
- **Skill**：平台拥有它知道的那些 skill 的启用状态；skill 内容仍在部署的 skill 目录里。

**下发成功 ≠ 已生效**。`sync` 返回 `pushed` 只证明管理端调用没有抛错：保存可能输了竞态、
有人手改过 extensions 文档、网关可能重启回旧文件。所以平台能**读回**来比对：

```
GET /platform/v1/catalog/verify
-> {verified: false,
    catalogs: {models: {...}, mcp: {...}, skills: {...}},
    drift: [{catalog, name, problem, expected, actual}, ...],
    errors: ["skills: gateway down"]}
```

四种漂移分别对应不同的处置：`missing`（平台有、运行时没有）、`enabled_mismatch`、
`model_mismatch`、`unexpected`（运行时多出平台不认识的 MCP server —— 下一次全量下发会把它删掉，
必须说出来）。某个目录读不到时报告该目录的 `error`，其余目录照常给结论，
不用一个 502 掩盖另外两个正常的目录。`POST /catalog/sync?verify=true` 把下发与读回放在同一次调用里。

**密钥不进库**。目录行只存环境变量名（`secret_ref`），下发时由控制面读环境变量
注入。模型密钥因此只出现在两个地方：控制面的环境变量、DeerFlow 的托管模型密文。

Agent 侧的 `mcp.installations` 存的是 **installation id**。平台在渲染 MCP 条目时
显式写 `capability.id` 把 installation id 钉成人可读的稳定字符串，
避免落到 DeerFlow 默认的 uuid5 上——那样用户在界面上根本没法选。
### 6.4.1 extensions 文档是运行时状态
DeerFlow 把 `DEER_FLOW_EXTENSIONS_CONFIG_PATH` 当作**操作员断言**：设了它，文件缺失就是启动失败，而不是悄悄以「没有任何 MCP server 和 skill」启动。
所以平台在启动时于共享卷里生成这个文件，网关随后找到它；目录内容由平台经管理端 API 推送、由网关写回。
它不入库——它是运行结果，不是配置源。

### 6.5 能力绑定的语义

Agent 定义里的 MCP 与 Skill 白名单不是最终生效集合。DeerFlow 是两层：

| 层 | 来源 | 作用 |
| --- | --- | --- |
| 可见性 | `AgentConfig.mcp_plugins` / `AgentConfig.skills` | 这个 Agent **允许看到什么** |
| 部署状态 | `extensions_config.json` 的 `mcpServers.enabled` / `skills` | 部署里**开着什么** |

生效集合是两者取交集。所以白名单里写一个部署中已停用的项，**不会报错，只会静默失效**。

平台的处理：

- **发布前校验**。`check_bindings` 比对白名单与目录状态，出现无法生效的绑定就
  拒绝发布，并指出具体是哪一项、为什么。宁可不发，也不发一个用不了所选能力的 Agent。
- **空选 = 继承默认**。向导不选任何项时**不下发该字段**，而不是下发空数组——
  DeerFlow 里空数组表示「禁用全部」，与「继承部署默认」是两回事。
- **可改**。`PUT /platform/v1/agents/{name}` 更新定义并重新发布，绑定建完也能改。
  控制台抽屉里的「编辑绑定」走这条路径。

绑定生效后的实测（同一部署，两个 Agent 的对照）：

| Agent | 白名单 | 实际可见 |
| --- | --- | --- |
| 绑定组 | skills=[platform-clock] | 只有 platform-clock（部署里有 2 个 skill） |
| 继承组 | 无 | platform-clock + platform-echo |
| 绑定组 | mcp=[platform-echo] | 只有 platform-echo 的两个工具 |
| 继承组 | 无 | 两个 server 的四个工具 |
## 7. 未来能力的演进路径

### 7.1 知识库（已实现平台侧）

- DeerFlow 已有 `knowledge_scope`（Agent 级 RAGFlow 作用域）与 `/api/knowledge` 路由，
  以及 RAGFlow / LightRAG / Qdrant / Milvus 等社区集成。
- 平台做法：知识库是**租户资源**，平台侧建目录与权限，投影成 `knowledge_scope`。
  检索质量调参与召回策略留给 DeerFlow，平台不重复实现 RAG 链路。

平台侧已经落地的部分：

| 部件 | 位置 | 说明 |
| --- | --- | --- |
| 租户目录 | `platform_data.knowledge_bases` | 名字 ↔ provider 的 dataset id、启停、归属 |
| 目录 API | `/platform/v1/catalog/knowledge-bases` | 列表 / 新建 / 启停 / 删除 |
| Agent 绑定 | 定义里的 `knowledge.bases` | 按**名字**选，平台解析成 dataset id |
| 投影 | `AgentConfig.knowledge_scope` | `{version:1, mode:"selected", dataset_ids:[...]}` |
| 归属校验 | 发布前 | 引用别的租户或已停用的知识库 → 409，不发出去 |
| 契约校验 | 平台侧 | 复刻 `deerflow.knowledge_scope` v1，无效 scope 在平台侧就拒 |

与模型/MCP/Skill 目录的一个关键差别：知识库**不下发**。dataset 活在检索 provider 里，
DeerFlow 侧没有知识库注册表，平台只保留「租户名 ↔ dataset id」的映射与权限。

绑定有两种写法，二选一，不能混用：

- `knowledge.bases: ["handbook"]` —— 按目录里的名字选，平台解析并校验归属；
- `knowledge.scope: {...}` —— 直接给 DeerFlow 的 KnowledgeScope，平台校验后原样透传。

未选任何知识库时**不下发** `knowledge_scope`，Agent 继承部署侧的默认作用域。

### 7.2 Channel（已实现平台侧）

上游自带 channel 管理器：Telegram、Slack、飞书、企业微信、微信、钉钉、Discord、QQ、
GitHub、Buzz。它跑在**网关进程里**，只认识 DeerFlow 的世界——不知道租户、Agent、
配额与审计。单租户部署直接用它最省事。

平台这一层是给**多租户**用的：入口放在控制面，因为只有控制面知道
「这个会话属于哪个租户、该用哪个 Agent、配额还剩多少」。

平台侧已经落地的：

| 东西 | 位置 | 说明 |
| --- | --- | --- |
| 适配器基类 | `control-plane/app/channels/base.py` | 只做两件事：验真与回包 |
| 飞书适配器 | `control-plane/app/channels/feishu.py` | 签名 / Verification Token / AES 解密 / 回包 |
| 路由服务 | `control-plane/app/services/channels.py` | 绑定解析、事件去重、跑 run、回包 |
| 绑定表 | `platform_data.channel_bindings` | 会话 → 租户 → Agent → thread |
| 管理 API | `/platform/v1/channels*` | 渠道状态、绑定 CRUD、已发现的会话 |

平台自己的限流与幂等不直接复用 DeerFlow 的 `dedupe_store` / `run_policy`：
那两个是**进程内**的语义，平台的绑定与去重要跨副本共享，所以落在数据库里。

取舍见 [adr/0007](adr/0007-channel-adapter-layer.md)，实测见
[local-runbook.md 第 13 节](local-runbook.md)。

### 7.3 工具二次确认（飞书路径 A / 路径 B）

运行时流水线：**Auth（§7.4）→ Confirm（本节）→ 执行**。Auth deny 不进入本节。

`confirmation` 字段只存在于平台 Agent 定义，**不投影**到 DeerFlow；是否确认、按哪种方式，每次都由控制面从库里读
（保存即生效，多副本一致）。上游全局 `hitl_approval` **不使用**——它按工具名全局生效，没有租户 / Agent 维度。

| 部件 | 位置 | 说明 |
| --- | --- | --- |
| 策略字段 | Agent 定义 `confirmation` | `tools` / `tool_prefixes` / `timeout_seconds` / `prompt` / `mode`（`resume` / `refuse` / 省略） |
| 模式选择 | `confirmations.effective_mode` | Agent 的 `mode` > `PLATFORM_CONFIRMATION_DEFAULT_MODE`（默认 `refuse`，集群验证多副本/共享 checkpointer 后再考虑改回 `resume`）；中间件没有 `interrupt` 能力或没有 `tool_call_id` → `refuse` |
| 中间件 | `PlatformConfirmMiddleware` | `POST /platform/v1/confirmations/check`，带 `tool_call_id` + `capabilities`；回 `interrupt` 时自己调 `interrupt()` |
| 待确认表 | `platform_data.pending_confirmations` | 默认 30s 超时；`mode` / `tool_call_id` / `interrupt_id` / `handed_off_at`；`(run_id, tool_call_id)` 唯一 |
| 暂停的 run | `platform_data.runs` | `status=paused`、`paused_at`、`resume_command`、`deerflow_run_id`、`after_run_id` |
| 清扫 | `confirmations.sweep` | 每个 worker 周期性跑：超时的写 `expired` 并恢复；暂停超过 `PLATFORM_CONFIRMATION_PAUSE_MAX_SECONDS`（900s）仍无人可答的失败并说明原因 |
| 飞书卡片 | `channels/feishu.py` | interactive 卡片；仅 `external_user_id` 原发言人可点 |
| 非渠道 run | 控制台对话等 | 无卡片目标 → check 直接 `allow`，不拦 |
| 控制台编辑 | Agent 抽屉「二次确认」 | `GET/PUT /platform/v1/agents/{name}/confirmation`（写需 `confirmations:write`），含「确认方式」 |
| 发送失败 | `confirmations.check_tool_call` | 卡片发不出（渠道未配 / 超过 `PLATFORM_CONFIRMATION_CARD_TIMEOUT_SECONDS` / 飞书拒绝）→ 行记 `send_failed` + `card_error`、审计 `confirmation.send_failed`，返回 `deny`（两条路径一致） |

#### 路径 B：同一个 run 暂停并恢复（推荐形态；平台默认暂为路径 A）

```mermaid
sequenceDiagram
  participant User as 飞书原发言人
  participant FS as 飞书
  participant CP as control-plane
  participant W as worker
  participant GW as deerflow-gateway
  participant MW as ConfirmMiddleware

  W->>GW: POST /threads/{tid}/runs（不阻塞）
  GW->>MW: 工具命中策略
  MW->>CP: check（tool_call_id, capabilities=[interrupt]）
  CP->>CP: 写 pending（mode=resume，digest + token）
  CP->>FS: 发交互卡片
  CP-->>MW: interrupt
  MW->>GW: interrupt(platform_confirm)  → run waiting_for_input
  W->>GW: GET /runs/{id} + GET /threads/{tid}（interrupts）
  W->>CP: 绑定 interrupt id，run → paused（budget.hold，释放租约）
  User->>FS: 点批准 / 拒绝（≤30s）
  FS->>CP: card.action.trigger（验签 + 原发言人）
  CP->>CP: 行 approved / rejected（CAS），run paused → queued（resume_command）
  W->>GW: POST /runs {command:{resume:{interrupt_id: 决定}}}（新 run id，同线程检查点）
  GW->>MW: 节点重放：check 在 @task 里命中缓存，interrupt() 返回决定
  alt 批准且 digest 一致
    MW->>GW: 执行工具（原参数）
  else 拒绝 / 超时 / 参数不一致
    MW->>GW: ToolMessage（谁拒绝、为什么）
  end
  GW-->>W: success → run succeeded，用量只在此时结算
```

要点：

- **不重复执行副作用**：LangGraph 重放节点，check 包在 `@task`（结果进检查点），控制面对同一 `(run, tool_call_id)`
  只读已有行、不发第二张卡；唯一索引兜住并发的两次重放。
- **竞争只有一个赢家**：点击、本副本清扫、另一副本清扫都走 `UPDATE … WHERE status='pending'`（确认行）与
  `UPDATE … WHERE status='paused'`（run 行）；超时之后的点击只会收到"已处理（expired）"。
- **并行多个工具同时中断**：一次点齐才恢复，`resume` 的 key 是各自的 interrupt id。
- **同一会话串行**：run 暂停（或正被恢复）时，同线程的新消息带 `after_run_id` 排在后面，因为上游的自定义
  interrupt 拦不住同线程的新 run（新 run 会悄悄丢掉暂停）。
- **预算**：暂停 `hold`、恢复 `unhold`，基线是第一次派发时的线程累计，终态结算一次（[adr/0009](adr/0009-预算预留结算.md)）。
- **失败要可读**：未知的 interrupt（不是平台发起的）会让 run 失败并写明 `kind`，不会停在 `paused`。

#### 路径 A：本轮拒绝，批准后另开一轮（后备）

中间件在工具执行前问控制面；需要确认时本轮返回 ToolMessage 拒绝，飞书卡片点完后再排队一轮。
`mode: refuse`、全局默认设为 `refuse`、旧版中间件、子 Agent 内的工具都走这条。

```mermaid
sequenceDiagram
  participant User as 飞书原发言人
  participant FS as 飞书
  participant CP as control-plane
  participant MW as ConfirmMiddleware
  participant GW as deerflow-gateway

  MW->>CP: POST /confirmations/check
  CP->>CP: 写 pending（mode=refuse）
  alt 卡片送达
    CP->>FS: 发交互卡片
    CP-->>MW: await_confirmation
  else 发送失败 / 超时（≤3s）
    CP->>CP: status=send_failed + card_error
    CP-->>MW: deny（说明谁拒绝、为什么）
  end
  MW-->>GW: ToolMessage（本轮不执行工具）

  User->>FS: 点批准 / 拒绝
  FS->>CP: card.action.trigger（验签 + 原发言人）
  alt 批准
    CP->>GW: 另开 follow-up run
    GW->>MW: 同 tool + digest → allow 并消费
  else 拒绝或超时
    CP->>GW: 另开一轮说明未执行
  end
```

约束对照：零 fork；`GET /confirmations` 需 `confirmations:read`；Istio console/gateway 白名单含
`/platform/v1/confirmations*`（路径 B 没有新增对外路径：check / 点击回调 / 控制台读写都沿用现有路径，
`roles.py` 无新权限）。

已知限制（详见 [adr/0012](adr/0012-飞书确认路径B暂停恢复.md)）：多副本 Gateway 且检查点不共享时 resume 未验证；
子 Agent 内的工具走路径 A；暂停期间 Gateway 重启取决于上游 checkpointer 是否持久化。

需求编号 [R-8.12](requirements.md)；交接备注见 [handover.md](handover.md) §5。

### 7.4 运行时鉴权（Tool / Skill / MCP Auth Hook）

`authz` 字段只存在于平台 Agent 定义，**不投影**到 DeerFlow；每次 tool call 由控制面从库里读
（保存即生效）。与二次确认正交：**先鉴权，再确认**；deny 不发卡。

| 部件 | 位置 | 说明 |
| --- | --- | --- |
| 策略字段 | Agent 定义 `authz` | `default_effect`（默认 `deny`）+ `rules`（`actions` / `action_prefixes` / `skills` / `subjects` / `priority`） |
| 中间件 | `PlatformAuthMiddleware` | `POST /platform/v1/authz/check`；`apply_to: both`；链位在 Confirm **之前** |
| 不可达 | fail-closed | 默认 deny；`PLATFORM_AUTHZ_FAIL_OPEN` / kwargs `fail_open` 可覆盖（与 Confirm / Quota 生产默认一致） |
| Skill gate | `authz.check` + `skill_review.row_verdict` | 调用时再检批准与租户灰度；收窄立即生效 |
| 审计 | `audit_logs`（`authz.decision`） | `GET /authz/decisions`；多副本从落库聚合 |
| 控制台 | Agent 抽屉「鉴权」 | `GET/PUT /agents/{name}/authz`（写需 `authz:write`） |
| 网格 | Istio | console + gateway 白名单 `/platform/v1/authz*` |

```mermaid
flowchart LR
  Q[tool call] --> A{authz}
  A -->|deny| D[ToolMessage 拒绝<br/>无卡片]
  A -->|allow| C{confirmation?}
  C -->|否| OK[执行]
  C -->|是| H[路径 A / B]
```

未配置 `authz`：不启用策略（放行）。配置后默认 deny + allowlist。MVP 不做参数级 / MCP resource / 租户底线。

需求编号 [R-8.13](requirements.md)；取舍见 [adr/0013](adr/0013-tool-skill-mcp-auth-hooks.md)。

### 7.5 A2A

首版[单轮文本接口](a2a.md)已放在控制面的独立路由，复用身份、预算与任务队列。下面为后续独立适配服务的目标。

- A2A（agent-to-agent）需要 Agent 卡片、任务生命周期、推送通知。
- DeerFlow 侧现成可用的是 OpenAI 兼容的 assistants 兼容层与 run 事件流
  （`contracts/run_event_stream_contract.json`）。
- 平台做法：`platform-adapters/a2a` 对外暴露 A2A 协议，内部把 A2A Task 映射成 DeerFlow
  的 thread + run，用事件流把增量推给对端 Agent。**不**把 A2A 塞进 DeerFlow 内部。

## 8. 运行时与沙箱

### 8.1 沙箱

源码核验后的准确结论：**DeerFlow 没有内置的 Kubernetes sandbox provider**。
沙箱 provider 是一组可替换实现，用 `sandbox.use` 的类路径指定：

| provider | 用途 |
| --- | --- |
| `deerflow.sandbox.local:LocalSandboxProvider` | 本机直接执行，**仅限开发** |
| `deerflow.community.aio_sandbox:AioSandboxProvider` | all-in-one 容器沙箱，支持本地 Docker / Apple Container / **provisioner 模式** |
| `deerflow.community.e2b_sandbox:E2BSandboxProvider` | E2B 托管沙箱 |
| `deerflow.community.vefaas_sandbox:VeFaaSSandboxProvider` | 火山引擎 VeFaaS |
| `deerflow.community.opensandbox:OpenSandboxProvider` | OpenSandbox |
| `deerflow.community.boxd_sandbox:BoxdSandboxProvider` / `boxlite` / `tenki` | 其余托管沙箱 |

**K8s 沙箱的正确做法**：DeerFlow 自带 **Sandbox Provisioner**（`docker/provisioner/`，
FastAPI，监听 :8002）。它通过 K8s API 为每个任务动态创建沙箱 Pod 并配套 Service
（K8s 内用 ClusterIP，Compose 下用 NodePort），Gateway 通过 `AioSandboxProvider`
指向它。平台直接复用这一套，不要自造沙箱调度器。

Provisioner 相关的平台义务：

- 所有 `/api/*` 需要 `X-API-Key` 匹配 `PROVISIONER_API_KEY`；**该值为空时一律返回 401**，
  平台必须在部署时强制设置，不能留空依赖默认值。
- 沙箱 Pod 的资源配额（CPU/内存/临时存储）与探针由 provisioner 按 Pod 模板创建，
  平台按 Agent 档位覆写模板。
- `thread_data_mounts` 在 remote/provisioner 后端默认为 false（每次显式同步）；
  平台若保证两侧用同一份共享卷，才可置 true 跳过同步。

安全基线：

- `allow_host_bash` 保持 false，一律走容器沙箱。
- 沙箱网络设 `network.mode: allowlist`（默认 open 危险），`approval: prompt` 或 `deny`；
  私有段、回环、链路本地、组播与云元数据地址无论模式一律被拒。
- DeerFlow 安全声明明确：Gateway 管理员等价于宿主机代码执行权限（可注册 stdio MCP server）。
  平台必须把「谁能改 MCP 注册表」收紧到平台管理员。
- **多 Gateway 实例共享容器后端时**，`ownership.type` 必须设为 `redis`；
  否则各实例的 warm pool 会互抢并销毁对方在用的容器，表现为 502 / connection refused。

### 8.2 长任务与会话状态

- 多副本 Gateway 需要 Postgres（checkpoint + run events）+ Redis（stream bridge）。
- `recursion_limit` 默认 100，`max_recursion_limit` 1000，客户端可按请求覆写但不超过上限。
  平台在租户维度设置更严的上限，防止成本失控。
- DeerFlow 的 `recursion_limit` 可在 IM channel 的 `session.config` 里按渠道/用户覆写——
  平台沿用这个模式做租户级覆写。

## 9. K8s 与 Istio 治理

### 9.1 部署拓扑

```mermaid
flowchart TB
  subgraph ns["namespace: agent-platform"]
    Console["console"]
    CP["control-plane ×2"]
    GW["deerflow-gateway ×N"]
    Prov["sandbox-provisioner"]
    PG[("postgres")]
    RD[("redis")]
    LF["Langfuse"]
    PVC["共享卷<br/>extensions + DEER_FLOW_HOME"]
  end
  Sandbox["沙箱 Pod（按任务动态创建）"]
  Console --> CP
  CP --> GW
  CP --- PG
  GW --- PG
  GW --- RD
  GW --> LF
  CP --- PVC
  GW --- PVC
  Prov --> Sandbox
  GW --> Prov
```

ASCII 对照（同结构）：

```
namespace: agent-platform
  |- control-plane (Deployment)   依赖 postgres
  |- console (Deployment)
  |- deerflow-gateway (Deployment, N 副本)  依赖 postgres / redis / 共享卷
  |- sandbox-provisioner (Deployment)   需要 K8s RBAC，用于创建沙箱 Pod/Service
  +- postgres / redis (StatefulSet 或托管实例)

沙箱 Pod 由 provisioner 动态创建（每个任务一个），不预先部署。
```

共享卷的用途（两个，都必要）：

1. `DEER_FLOW_HOME`：记忆、上传物、`extensions_config.json`。多副本必须 RWX，
   否则扩展配置与记忆在副本间不一致。
2. `.jwt_secret`：多副本冷启动时靠它收敛同一个 JWT 密钥——但生产应显式设
   `AUTH_JWT_SECRET`，别依赖文件。

### 9.2 Istio 职责划分

| 能力 | 用途 |
| --- | --- |
| `PeerAuthentication` STRICT | 全网 mTLS，强制服务身份 |
| `AuthorizationPolicy` | 网关只接受 control-plane 的调用；control-plane 只接受 console 与外部流量 |
| `VirtualService` | 按路径/权重路由，支持灰度新版本 Gateway |
| `DestinationRule` | 熔断、超时、连接池；模型调用超时的第一道防线 |

### 9.3 什么时候才需要 Istio

服务少的时候，K8s NetworkPolicy + Gateway API 就够了。引入 Istio 的判据是
**出现了下面任意两条**：

- 服务数 > 8，或开始出现「同一个调用方要打不同版本后端」的需求
- 需要按租户做流量治理（灰度、配额、熔断）
- 需要 mTLS + 细粒度服务间鉴权

只有一条时先用 Ingress + NetworkPolicy 顶，避免运维复杂度过早膨胀。

### 9.4 实测结论（OrbStack + Istio 1.31.4）

清单已 apply 到真实集群并验证：

- **mTLS 生效**。工作负载证书由 Istio CA 签发（SPIFFE 身份），入站监听只接受
  TLS，客户端在 Envoy 里锁定服务端身份，网格外的明文请求被直接重置。
- **跨服务鉴权生效**。网关的 agent API 只接受 control-plane 身份；控制面只接受
  console 身份（控制台的五个入口）与 gateway 身份（配额与审计回调）；
  其余身份一律 `RBAC: access denied`。
- **控制台是唯一对外暴露的工作负载**。浏览器 → ingress 网关 → 控制台 → 控制面，
  每一跳都在网格里走 mTLS；控制面本身不接受网格外的流量。
- 共享卷用 PVC：extensions 文档由控制面写到共享卷，网关用 initContainer 等它出现。

实测步骤、结果与踩坑见 [local-runbook.md](local-runbook.md) 第 9 节。

### 9.5 发布物与回滚

镜像必须有**不可变的身份**，否则回滚名义上存在、实际拿不回旧版本：
清单里写 `:latest` 时，`kubectl rollout undo` 回到的 ReplicaSet 用的是同一个引用，
节点上跑的是哪一版从引用里判断不出来。

- **发布身份**：`scripts/k8s-build.sh` 给每个镜像额外打一个不可变版本 tag
  （`v<日期>-<git 短 sha>`），回滚有具体目标。
- **digest 固定**：`scripts/k8s-pin-digests.py --check`（CI 卡关）/ `--write`（就地改写）。
  仓库镜像（Postgres / Redis / Loki / Promtail）已经按 digest 固定。
  **本地构建、没推到仓库的镜像还不能钉**——实测过：
  用 `image@sha256:…` 引用会 `ImagePullBackOff`，用 tag 才起得来。
  `make k8s-up` 会把本地镜像改写成 `k8s-build` 刚打上的版本 tag。
  镜像进仓库之后，本地镜像的 digest 固定才成立。
- **回滚分四张面**：schema（本平台**没有**这一面：无 schema 迁移）、
  配置（Secret / ConfigMap）、运行时数据（共享 PVC、DeerFlow 的 agent storage、
  Sandbox 归属）、仓库外入口（公网 ALB / 证书 / DNS，平台管不了）。
- **发布以成功回执为准**：镜像构建成功不等于发布成功。
  平台的回执是「所有 Pod Ready + `make k8s-verify` 的 mTLS 与鉴权矩阵通过」。

详见 [adr/0010](adr/0010-不可变镜像与回滚分面.md)。

## 10. 可观测性、配额与计费

LLM 观测走自托管 Langfuse。DeerFlow Gateway 用环境变量打开上游 tracer，
不改 DeerFlow 源码，也不在控制台重做一套 Langfuse。平台自己的调用链、
Loki 日志和告警看板继续独立存在。

### 10.0 Langfuse（LLM 观测）

| 项 | MVP 约定 |
| --- | --- |
| 部署 | Compose：`docker-compose.langfuse.yml`（profile `langfuse`）；K8s：`deploy/k8s/38-langfuse.yaml`。官方 `langfuse/langfuse` 与 `langfuse/langfuse-worker`，版本钉死。web / worker 设 `HOSTNAME=0.0.0.0`，否则进程只绑容器主机名 |
| 数据 | Postgres + ClickHouse + Redis + MinIO，都在本部署内 |
| 项目 | 全局部署共用一个 Langfuse project。控制面先按租户查询 run 和 Agent，再核对会话、发布者和平台追踪 ID |
| 谁来看 | 租户 owner / admin 在控制台查看模型和工具摘要。授权运维在原生 Langfuse UI 查正文 |
| Gateway | `LANGFUSE_TRACING`、`LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY`、`LANGFUSE_BASE_URL`。密钥只在 Secret / `.env`，清单只写 key 名 `langfuse-public-key`、`langfuse-secret-key` |
| 关联 | Langfuse `session_id` = `thread_id`；metadata `deerflow_trace_id` 对齐 `X-Trace-Id` |

控制面用 `PLATFORM_LANGFUSE_BASE_URL`、`PLATFORM_LANGFUSE_PUBLIC_KEY` 和 `PLATFORM_LANGFUSE_SECRET_KEY` 访问 `/api/public/v2/observations`。部署的 Langfuse 禁止 iframe，控制台直接渲染 API 返回的摘要。
`GET /platform/v1/langfuse` 支持按平台 `trace_id` 过滤，`GET /platform/v1/langfuse/{record_id}` 只接受平台记录 UUID。两者均检查 `langfuse:read`。
根节点必须同时匹配 sessionId、userId 和 metadata.deerflow_trace_id。子节点必须能沿同一条追踪的父子关系回到该根，且不得携带冲突的身份。响应不包含提示词、回复、工具参数、原始错误或 metadata。

`scripts/k8s-secrets.sh` 在对应环境变量未设置或为空时保留现场 Langfuse 密钥，
避免 `make k8s-up` 把 key 写成空。其它可选 Secret 键仍按原脚本整份重写。

### 10.1 调用链路

平台把自己的每次 API 调用记成一个 span，并在响应里回 `X-Trace-Id`。
一次 Agent 对话结束后，平台再用同一个 trace id 把 DeerFlow 侧补齐：

| span | 来源 | 内容 |
| --- | --- | --- |
| `api` | 控制面中间件 | 方法、路径、状态码、耗时 |
| `run` | DeerFlow run 摘要 | 状态、LLM 调用次数、token 分解、耗时 |
| `event` | DeerFlow 运行时事件 | `run.start` / `llm.human.input` / `llm.ai.response` / `llm.tool.result` / `run.end` |

于是「控制台点了创建 → 网关跑了一次 agent → 模型调了几次 → 调了哪个工具」
在一条 trace 上看得见。运行时事件直接取自 DeerFlow 的
`GET /api/threads/{tid}/runs/{rid}/events`，不改上游。

接口：`GET /platform/v1/traces` 列出近期 trace，`GET /platform/v1/traces/{trace_id}`
看单条链路。控制台左导航的「可观测性」页消费这两个接口。这条链记录的是
平台 HTTP / run 摘要 / 截断事件，用来对日志和审计；对应模型和工具调用可切换到 Langfuse 标签查看。

### 10.1.1 聚合与指标

链路不止能列出来，还要能回答「这个租户现在怎么样」。因此在 span 之上做了两层聚合：

**trace 级聚合**（`GET /platform/v1/traces` 一并返回）：

| 字段 | 含义 |
| --- | --- |
| `span_count` / `kinds` | 这条链上有多少 span，按类型 |
| `error_count` | 失败的 span 数 |
| `run_status` | run 的最终状态 |
| `duration_ms` | 链上最慢的一段 |
| `tokens` | input / output / total（取自 run span 的摘要） |

列表接口还支持筛选：`kind`（api/run/event）、`status`、`agent`、`since`（ISO 时间），
并返回一个 `overview`：调用链数、运行数、失败 span、token 汇总、耗时的 p50/p95。

**Prometheus 指标**（`GET /platform/v1/metrics`）：

```
platform_traces_total              调用链总数
platform_spans_total{kind}         span 数，按类型
platform_errors_total               失败的 span 数
platform_runs_total{status}         运行数，按状态
platform_run_duration_seconds       耗时的 p50/p95/sum/count
platform_tokens_total{direction}    token 汇总
platform_usage_records_total        用量记录数
platform_usage_cost_total           累计成本
```

另有 R-5.6 的告警指标 `platform_alert_level{rule}` / `platform_alert_value{rule}` /
`platform_alert_threshold{rule,level}`（规则、阈值与默认值见 [alerts.md](alerts.md)）。

指标**全部从落库的 span 与用量记录算出来**，不依赖进程内的计数器：
多副本口径一致，重启后不丢。指标按租户统计。抓取身份：dev 模式用
`X-Platform-Tenant` / `X-Platform-User`；非 dev 用会话 cookie，或
`Authorization: Bearer $PLATFORM_METRICS_TOKEN` + `X-Platform-Tenant`
（密钥只存 Secret / env 名，见 [alerts.md](alerts.md)）。

### 10.1.2 链路是怎么串起来的

两侧本来各有各的 trace id：控制面给每个请求发一个，DeerFlow 给每个 run 发一个。
网关的 `TraceMiddleware` 会**采纳传入的 `X-Trace-Id`**，所以控制面把自己的
trace id 传给网关之后，两边就是同一个 id。

```
控制面请求  ──X-Trace-Id: abc──▶  网关（绑定 abc）
                                 │
                                 ├─ run        span
                                 ├─ event      span × N   （运行时事件）
                                 └─ tool       span       （audit 中间件回传）
```

audit 中间件跑在 DeerFlow 进程里，每次工具调用都把记录 POST 到平台的
`POST /platform/v1/audit`，带上 run 的 trace id，于是工具调用记录也落进同一条链。

实测一条链上的 span 分布：

```
trace b6f657200491 | spans 11 | kinds {api:1, event:8, run:1, audit:1}
```

失败的 run 同样留证据——run 抛错时平台照样把运行时事件收进 trace，
所以「为什么这次失败」在控制台里能直接看到，而不是只剩一句报错。

### 10.1.3 结构化日志（日志通道 / The Log Lane）

调用链回答「这次运行发生了什么」，日志回答「这个进程在说什么」。平台保持**两条完全独立的观测通道**：

| 通道 | 存储 | 回答的问题 | 可用性 |
| --- | --- | --- | --- |
| **Trace（调用链）** | Postgres (`platform_data.trace_records`) | 这次运行发生了什么（API、run、事件、工具） | 高：业务数据库，有备份、有审计 |
| **Log（日志）** | Loki | 这个进程在说什么（DEBUG/INFO/WARN/ERROR、上下文） | 独立：Loki 挂了不影响 Trace，Trace 挂了不影响 Log |

**独立性是设计的核心**：日志通道坏了不能把平台拖垮，Trace 通道坏了也不能让日志丢。两者共享的只有 `trace_id` 字段——当有 trace 时，日志行里带上它，查询时能把同一个请求的日志与链路串起来；但 `trace_id` 只是另一个标签，**不是依赖**，没有它的日志行同样合法。

#### 10.1.3.1 日志格式

控制面与网关的所有日志都是 **一行一个 JSON 对象**（JSON Lines），字段固定：

| 字段 | 说明 | 示例 |
| --- | --- | --- |
| `ts` | RFC3339Nano 时间戳（UTC） | `2026-12-12T09:15:23.123456789+00:00` |
| `level` | `debug` / `info` / `warn` / `error` / `critical` | `info` |
| `logger` | Python logger 名称 | `app.services.channels` |
| `msg` | 格式化后的日志消息 | `channel bound: oc_123 -> agent greeter` |
| `service` | 固定为 `platform-control-plane` 或 `deerflow-gateway` | `platform-control-plane` |
| `trace_id` | 当前请求的 trace id（来自 `X-Trace-Id`） | `abc-123` |
| `tenant` | 租户 slug | `acme` |
| `agent` | 涉及的 Agent 名称 | `greeter` |
| `run_id` | 当前 run 的 id | `run-xyz` |
| `event` | **稳定的领域事件名**（`run.queued`、`channel.replied` 等） | `run.queued` |
| `...` | 业务自定义字段（不在保留列表里的所有 extra） | `run: "r-1"` |

**保留字段不落入 payload**：`args`、`asctime`、`created`、`exc_info`、`exc_text`、`filename`、`funcName`、`levelname`、`levelno`、`lineno`、`module`、`msecs`、`message`、`msg`、`name`、`pathname`、`process`、`processName`、`relativeCreated`、`stack_info`、`taskName`、`thread`、`threadName`。

异常时自动把堆栈格式化进 `exc` 字段。

#### 10.1.3.2 上下文注入

每个请求/任务在进入时建立上下文，上下文变量通过 `contextvars` 存储，**随任务/协程隔离**，不会跨请求泄漏：

```python
# 中间件/依赖里
set_context(trace_id=trace_id, tenant=tenant_slug, agent=agent_name, run_id=run_id)

# 或者用上下文管理器（自动清理）
with log_context(trace_id="t-1", tenant="acme"):
    logger.info("processing request")
```

`event()` 辅助函数写一条带稳定事件名的日志，便于查询时精确命中：

```python
event(logger, "run.queued", run="r-1", agent="greeter")
```

#### 10.1.3.3 采集与存储

`deploy/` 里的 **Promtail** 尾随容器 stdout，把每行 JSON 推给 Loki：

- Promtail 用 Docker 服务发现自动发现 `control-plane` 与 `deerflow-gateway` 容器
- JSON pipeline stage 把 `service`、`level`、`logger`、`trace_id`、`tenant`、`event` 提取为 **流标签**，查询时可直接按标签过滤
- 时间戳用日志行里的 `ts` 字段（RFC3339Nano），不是采集时间

Loki 单机模式（filesystem storage），保留 7 天，压缩与保留策略由 `compactor` 处理。

**两种采集拓扑**：

| 环境 | 形态 | 服务发现 |
| --- | --- | --- |
| Compose | `log-collector` 容器 | Docker SD，按容器名发现 |
| K8s | `log-collector` DaemonSet | 直接读节点 `/var/log/containers/*_agent-platform_*.log` |

> **坑（实测）：节点上的容器日志外面还有一层 runtime 外壳。**
> OrbStack（Docker 运行时）往 `/var/log/containers/*.log` 写的是
> `{"log": "<应用那一行>", "stream": "stdout", "time": "..."}`。
> 集群版的 pipeline 如果直接从这层外壳里取 `service`，什么也取不到——
> 现象是 Loki 里 `service` 标签压根不存在，存的整行是外壳而不是应用的 JSON。
> 修法是 JSON stage 之前先加一个 `- docker: {}` 拆壳（`deploy/k8s/37-log-collector.yaml`）。
> Compose 那条走 Docker SD，拿到的是裸消息，不需要拆壳——**两条路的 pipeline 不一样，改一条别忘另一条**。

#### 10.1.3.4 查询 API

控制台「可观测性」页的「日志」标签调用 `GET /platform/v1/logs`，参数为**过滤器**，而非原始 LogQL，防止用户误写昂贵查询：

| 参数 | 含义 |
| --- | --- |
| `service` | `platform-control-plane` / `deerflow-gateway` |
| `level` | `debug` / `info` / `warn` / `error` |
| `keyword` | 全文包含匹配（LogQL `|= "..."`） |
| `trace_id` | 精确匹配某条链路的日志 |
| `since_minutes` | 向前查多少分钟（1 ~ 10080） |
| `limit` | 返回条数上限（1 ~ 1000） |

后端把过滤器编译成 LogQL selector + keyword filter，带 `tenant` 标签做租户隔离，调 Loki `/loki/api/v1/query_range`，`direction=backward`（最新在前）。

#### 10.1.3.5 控制台展示

日志与 Trace 并排展示，共享同一组筛选器（时间窗、trace_id）。点一条 Trace 的「查看日志」会自动带上该 trace_id 查日志；在日志里看到报错的 trace_id 也能反向跳回 Trace 详情。两通道**只在 UI 层关联**，后端互不依赖。

#### 10.1.3.6 关键实现文件

| 文件 | 作用 |
| --- | --- |
| `control-plane/app/logs.py` | JSON Formatter、上下文变量、`configure_logging()`、`event()`、`log_context()` |
| `control-plane/app/services/logs.py` | `LogStore`（Loki 客户端）、`build_query()`、`parse_lines()`、`LogLine` |
| `control-plane/app/routers/logs.py` | `GET /platform/v1/logs` 查询端点 |
| `control-plane/tests/test_logs.py` | 49 个单元/集成测试（格式、上下文、查询、Store、独立性验证） |
| `deploy/local/loki.yaml` | Loki 单机配置（filesystem、TSDB、7 天保留） |
| `deploy/local/promtail-compose.yaml` | Promtail 配置（Docker SD、JSON pipeline、流标签提取） |

### 10.2 配额与计费

- **Token 用量**：`token_usage.enabled` 打开后 DeerFlow 记录每次调用的
  in/out/total；配合 `pricing`（每百万 token 单价、统一币种）算真实成本。
  平台按租户聚合。
- **配额**：run 提交前预留、终态按实际结算（见 §5.4）；平台中间件在模型调用前再检查一次已确认消耗，
  用尽直接拒绝并给出可读原因，而不是等 DeerFlow 的 `hard_stop_threshold` 在运行中途掐断。
- **审计**：Agent 定义变更、发布、MCP 注册变更、模型目录变更、凭据读取，全部留痕。

## 11. 安全基线

DeerFlow 官方安全声明的核心是「默认按本机可信环境设计」。上生产必须逐条落实：

1. `allow_host_bash: false`，所有任务走容器沙箱。
2. Gateway 不暴露到公网，走 Istio Ingress + 认证网关。
3. `agents_api.enabled` 谨慎开启——它暴露 Agent 定义与 SOUL.md 读写。
   平台只对控制面网络开放该端口。
4. 注意 DeerFlow 的 `authorization.enabled` **默认是 false**，此时网关自带的 RBAC
   是空操作（所有路由放行）。要么开启它并提供 provider，要么明确把授权责任
   全部收归控制面——两者只能选一个，不能含糊。
5. 凭据全部走 K8s Secret + 环境变量引用，平台库只存引用。
6. 控制面需要持有一个 DeerFlow 服务账号会话，用于拿到 CSRF cookie
   （DeerFlow 对状态变更路由做双提交校验，内部调用也不例外）。
   服务账号只用于拿 cookie，实际调用仍走内部令牌 + owner 头。
7. stdio 类型 MCP server 等价于任意代码执行，MCP 注册权限收紧到平台管理员。
8. 审计日志不可篡改留存。
9. 模型调用加 `request_admission`，防止单个租户打满厂商额度。
10. 平台自己的 Postgres schema 不能与数据库角色同名：默认 search_path 里的
    `"$user"` 会命中同名 schema 并遮蔽 `public`，导致 DeerFlow 查错表。

## 12. 实施阶段

见 [roadmap.md](roadmap.md)。要点：

- **P0**：单租户跑通——control-plane 调 `/api/agents` 建 Agent，能真实执行一次对话。
- **P1**：多租户——OIDC 接入、租户中间件、存储后端切 db、配额计量。
- **P2**：目录化——模型/MCP/Skill 目录与下发链路。
- **P3**：K8s + Istio 治理。
- **P4**：知识库 / Channel / A2A。

## 13. 风险与取舍

| 风险 | 影响 | 缓解 |
| --- | --- | --- |
| DeerFlow 的 `config.yaml` 是进程级全局，租户级差异化配置能力有限 | 高 | 能用 per-agent 字段的用 per-agent；确实需要进程级的（token_budget 等）走 profile 分组 + 多副本分组部署 |
| `extensions_config.json` 虽支持热重载，但仍是**全局**文件 | 中 | 租户差异靠 `mcp_plugins`/`skills` 白名单收敛；大客户确有独占需求时，走独立 Gateway 副本 |
| Gateway 多副本的运行开销（含沙箱） | 中 | 按需扩缩；长任务与短任务分队列 |
| 上游 API 变更（DeerFlow 迭代快） | 中 | control-plane 侧封一个 DeerFlow client 适配层，变更只落在这一层；契约测试锁住关键接口 |
| 平台自研部分膨胀 | 中 | 严守「不自建编排引擎」边界；新增能力优先找 DeerFlow 现有扩展点 |
| 执行与 HTTP 生命周期绑定 | ~~高~~ 已缓解 | 三段分离已落地（[adr/0008](adr/0008-执行面三段分离.md)）；剩余风险是多副本 Gateway 上 Path B resume 未集群实证 |
| 配额 cap 不入 DeerFlow（刻意） | 低 | **永不投影下发**已锁定：单 run 可超预留 cap（按实际结算），新 run 准入按 `reserved`；Gateway 进程级 `token_budget` 是共享默认。见 [adr/0009](adr/0009-预算预留结算.md)「明确永不做」 |
| 镜像用可变 tag，回滚拿不回旧版本 | 中 | 版本 tag 已经就位；digest 固定等镜像进仓库。见 [adr/0010](adr/0010-不可变镜像与回滚分面.md) |
