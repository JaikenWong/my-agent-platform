# my-agent-platform 需求清单

> 这份文档回答两个问题：**平台要解决什么问题**，以及**每条需求是否真的做到了**。
> 设计取舍在 [architecture.md](architecture.md)，上游事实核对在 [deerflow-integration.md](deerflow-integration.md)，
> 怎么跑起来在 [local-runbook.md](local-runbook.md)，阶段进度在 [roadmap.md](roadmap.md)。

## 1. 目标

让一个团队能在一套部署上管理多个租户的 Agent，默认使用**上游原生 DeerFlow**，按租户开放独立框架试用。

具体要成立的四件事：

1. 租户之间真的隔离（不是靠"大家自觉不越权"）。
2. Agent 的能力（MCP / Skill / 知识库 / 模型）由平台统一目录管控，且改了立刻生效。
3. 平台自己的认证可信（不是客户端自称身份）。
4. 一次对话的每一步都能查得到（模型调了几次、调了哪个工具、花了多少 token）。
   LLM 观测以自托管 Langfuse 为准：会话、嵌套 span、generation 正文、工具入参出参、单次 token。
   控制台「可观测性」页嵌入 Langfuse 调用摘要，正文仍在原生 Langfuse 中查阅。

## 2. 非目标

明确**不做**的事，避免范围蔓延：

| 不做 | 原因 |
| --- | --- |
| 自建 Agent 运行时 | DeerFlow 已有完整的定义 CRUD、会话、沙箱、checkpoint；重写等于背两套 harness |
| 自研 RAG 链路 | 检索归 DeerFlow 的 provider（RAGFlow / LightRAG / Qdrant / Milvus）；平台只管目录与权限 |
| 改造 DeerFlow 源码 | 零 fork 是硬约束：升级上游不能打架 |
| 把密钥存进数据库 | 目录里只存环境变量名（`secret_ref`），密钥永远在环境里 |
| 进程内计数器式的指标 | 指标从落库的 span 算出来，多副本口径一致、重启不丢 |
| 照搬星图平台的技术栈 | 它的 Go + React + Python + Node monorepo、Nacos、Fosite 自建 SSO、Temporal、Milvus 是它自己的规模与约束；本平台的硬约束是**零 fork + 包裹上游**，换栈只会增加升级成本。对照评审只借鉴**不变量与语义**，见 [design-review-vs-xingtu.md](design-review-vs-xingtu.md) |

## 3. 角色与用户旅程

| 角色 | 能做什么 | 现在的入口 |
| --- | --- | --- |
| 租户管理员 | 建 Agent、配目录、发布、看用量与审计 | 控制台「工作室 / 各中心」 |
| 租户成员 | 用 Agent 跑任务、看自己的调用链 | 控制台「工作室」的 Agent 抽屉 |
| 平台运维 | 部署、扩缩容、配身份提供方与配额 | K8s + `.env` + Istio 策略 |

```mermaid
flowchart LR
  Admin["租户管理员"] --> Studio["工作室：建/绑/发布"]
  Admin --> Catalog["目录：模型 / MCP / Skill / KB"]
  Member["租户成员"] --> Chat["抽屉对话 / 渠道消息"]
  Chat --> Trace["调用链 + 日志"]
  Ops["平台运维"] --> K8s["K8s + Istio + Secret"]
  Ops --> Langfuse["Langfuse UI：LLM trace"]
  FeishuUser["飞书用户"] --> Channel["渠道回调 → Agent run"]
  Channel --> Confirm["命中 confirmation → 卡片确认"]
```

## 4. 能力清单

状态取值：**已完成**（有实测记录）/ **部分**（主链路可用，边界未覆盖）/ **规划中**。

```mermaid
flowchart TB
  subgraph done["多数已完成"]
    R1["R-1 生命周期"]
    R2["R-2 目录"]
    R3["R-3 身份"]
    R5["R-5 调用链 / 日志 / 告警"]
    R8["R-8 渠道 8.1–8.9"]
  end
  subgraph partial["部分"]
    R57["R-5.7 Langfuse LLM 观测"]
    R29["R-2.9 Skill 审核与灰度"]
    R812["R-8.12 二次确认 A / B"]
    R813["R-8.13 运行时鉴权 Hook"]
    R45["R-4.5 沙箱网络"]
    R102["R-10.2 同模型评测"]
    R97["R-9.7 digest 固定"]
    R94["R-9.4 预算预留（run 级）"]
  end
  subgraph planned["规划中"]
    R72["R-7.2 A2A"]
    R103["R-10.3 工作室切换框架"]
  end
```

### R-1 Agent 定义与生命周期

| # | 需求 | 验收方式 | 状态 |
| --- | --- | --- | --- |
| R-1.1 | 用结构化定义创建 Agent 草稿，字段有公开契约 | `schema/agent-definition.v1.json` + `test_schema_contract.py` | 已完成 |
| R-1.2 | 发布时把定义投影成 DeerFlow 的 AgentConfig + SOUL.md | 网关侧 `deerflow.agents` 里能看到 config 与 soul | 已完成 |
| R-1.3 | 改绑定后重新发布即时生效，不用重建 Agent | `PUT /platform/v1/agents/{name}` 后立即查网关 | 已完成 |
| R-1.4 | 绑定不成立时**拒绝发布**并说清是哪一条 | 返回 409 + `the bindings cannot take effect: ...` | 已完成 |
| R-1.5 | Agent 归档后不再接受新会话 | `archive` 后网关侧删除定义 | 已完成 |
| R-1.6 | 工作室区分内部标识与展示名，清空 MCP 或 Skill 选择后保持禁用 | 继承默认需明确选择，投影以空数组表示禁用。见 `test_projection.py` | 已实现 |
| R-1.7 | 工作室核对版本差异、编辑后发布、恢复历史为新版本 | owner / admin 通过 `versions:read` 和 `versions:write` 管理历史。写入检查 `expected_version`，沿用发布校验与审计。见 `test_releases.py` | 已实现，隔离 PostgreSQL 验证并发发布 |
| R-1.8 | 已发布 Agent 编排工作流，手动控制步骤交接 | 工作室「编排工作流」及 `make workflow-test DEERFLOW_SRC=../deer-flow` | 部分，支持导出与上游插件集成测试。运行需个人会话，未在集群启用插件 |

### R-2 目录（模型 / MCP / Skill / 知识库）

| # | 需求 | 验收方式 | 状态 |
| --- | --- | --- | --- |
| R-2.1 | 平台目录是部署的**唯一真源**，改完热生效 | 三条通道都走管理端 API，改完不重启网关 | 已完成 |
| R-2.2 | 同步下发**全量并集**，Agent 侧用白名单收窄 | 绑定组只看到自己那几项；继承组看到全集 | 已完成 |
| R-2.3 | 跨租户引用会被拒 | 引用别的租户的 MCP server -> 409 | 已完成 |
| R-2.4 | 被停用的能力不能被绑定 | 停用后发布被拒，错误信息点名是哪一项 | 已完成 |
| R-2.5 | 模型目录支持平台级与租户级 | `GET /platform/v1/catalog/models` | 已完成 |
| R-2.6 | 知识库是租户资源，Agent 按**名字**绑定 | `knowledge.bases` -> dataset id | 已完成 |
| R-2.7 | 知识库 scope 按 DeerFlow 契约校验后才下发 | 平台侧复刻 `knowledge_scope` v1 并拒绝非法 scope | 已完成 |
| R-2.8 | 检索质量与召回策略归 provider，平台不重复实现 | 平台侧只有目录与投影，没有 RAG 代码 | 已完成 |
| R-2.9 | Skill 的审核态与灰度发布：草稿 / 待审 / 已批准 / 已拒绝；批准后按租户灰度；未批准的 skill 不进部署开关、不进 Agent 投影；有审批人、审计记录与可读的拒绝原因 | `POST /catalog/skills/{name}/submit｜approve｜reject`、`PUT .../rollout`、`GET .../reviews`；`test_skill_review.py`（状态机、三道门、权限、网格白名单）。决策与待定点见 [adr/0011](adr/0011-skill-审核态与灰度.md) | 部分（MVP 已实现；审批人角色 / 灰度维度等产品形态待定，未做集群实测） |
| R-2.10 | 团队问答引用评测与可撤销分享 | [控制台说明](console.md)、`test_knowledge_reviews.py`、`test_budget_postgres.py`，检验漏引、虚构来源、跨租户拒绝、只读与复跑授权、并发撤销 | 已实现离线快照，未验证线上检索质量和语义 |

### R-3 身份与会话

| # | 需求 | 验收方式 | 状态 |
| --- | --- | --- | --- |
| R-3.1 | 身份提供方可插拔（标准 OIDC / 飞书 / 开发头） | `app/auth/` 下的 provider 接口 | 已完成（飞书已实测，Keycloak 待补） |
| R-3.2 | 会话由平台自己持有，可撤销、多副本共享 | 会话表 `auth_sessions`，登出即删 | 已完成 |
| R-3.3 | 回调 state 防 CSRF | 双重提交：平台写 HttpOnly Cookie 再比对 | 已完成 |
| R-3.4 | 外部身份映射到租户与角色 | `identity_links` + `users.role`；真实飞书登录已验（union_id → 租户 + 角色）。映射出的 DeerFlow `user_id` 不超过上游 `VARCHAR(64)` | 已完成 |
| R-3.5 | 身份提供方不可用时不影响 DeerFlow 侧 | DeerFlow 只认内部令牌，零改动 | 已完成 |
| R-3.6 | 标准 OIDC（Keycloak）适配器 | discovery + JWKS + PKCE + issuer 固定，实测通过 | 已完成 |
| R-3.7 | 接口按 `users.role` 做权限判定 | `require_permission("catalog:write")`，member 写目录得 403 | 已完成 |

### R-4 运行时治理与隔离

| # | 需求 | 验收方式 | 状态 |
| --- | --- | --- | --- |
| R-4.1 | 租户中间件注入网关进程（越权守卫 / 配额 / 审计） | `extensions.middlewares` | 已完成 |
| R-4.2 | 配额超限在模型调用前被拒 | 中间件拒绝并给出可读原因 | 已完成 |
| R-4.3 | 隔离四层叠加（身份 / 存储 / 运行时 / 网络） | 跨租户读他人 Agent -> 404；非授权服务间调用 -> 403 | 已完成 |
| R-4.4 | 网关只接受控制面身份，控制面只接受控制台与网关身份 | Istio AuthorizationPolicy + 实测矩阵 | 已完成 |
| R-4.5 | 沙箱网络白名单、宿主机 bash 关闭 | `allow_host_bash=false` + `network.mode=allowlist` | 部分（仅容器沙箱支持） |

### R-5 可观测性

LLM 观测（一次 Agent run 里的会话、generation、工具入参出参、单次 token）走自托管
Langfuse，由上游 DeerFlow tracer 发出。控制台「可观测性」页提供平台 HTTP 调用链和按租户匹配的 Langfuse 调用树。Loki 日志与告警看板保留。Prompt 版本管理不在本期。

| # | 需求 | 验收方式 | 状态 |
| --- | --- | --- | --- |
| R-5.1 | 控制面与运行时的事件落在同一条平台调用链 | `X-Trace-Id` 贯通，实测一条链上多类 span | 已完成 |
| R-5.2 | 每条链路给出聚合（耗时 / 失败 / token） | `GET /platform/v1/traces` 返回聚合与 overview | 已完成 |
| R-5.3 | 支持按类型 / 状态 / Agent / 时间筛选 | 同上接口的查询参数 | 已完成 |
| R-5.4 | Prometheus 指标端点 | `GET /platform/v1/metrics` | 已完成 |
| R-5.5 | 控制台可按操作汇总调用、搜索明细并查看瀑布流 | `/#traces/platform` 显示路径、状态码和耗时，可按失败次数或 P95 排序，多节点行可展开 | 已完成 |
| R-5.6 | 告警与看板 | 5 条基于落库数据的告警规则（预算接近/耗尽、run 失败率、飞书确认超时率、卡片发送失败、租约过期 interrupted），阈值走 `PLATFORM_ALERT_*`；`GET /platform/v1/alerts` + `/alerts/dashboard`、`/metrics` 增 `platform_alert_*`、控制台「告警看板」；Prometheus 规则文件 `deploy/prometheus/`；非 dev 可用 `PLATFORM_METRICS_TOKEN`（Secret key `metrics-token`）Bearer + `X-Platform-Tenant` 抓 `/metrics`（Istio SA `platform-metrics-scraper`）。见 [alerts.md](alerts.md)、`tests/test_alerts.py` / `test_metrics_auth.py` | 已完成（主动推送、按租户阈值未做） |
| R-5.7 | 控制台嵌入自托管 Langfuse 调用树和模型用量，按租户隔离，owner / admin 默认进入 Langfuse | [接线](local-runbook.md) · `test_langfuse.py` · `scripts/test_k8s_langfuse.py`。owner / admin 由平台运行进入 Langfuse，核对会话、发布者及平台追踪 ID，过滤正文和原始 metadata。Langfuse 与平台调用链均优先显示工作室 Agent 展示名，同名 Agent 分开汇总，见 `scripts/test_console_traces.mjs` | 已完成（OrbStack 实测 4 条追踪、68 个节点，已登录控制台确认模型用量。跨租户及角色拒绝由自动化测试覆盖） |

### R-6 部署与治理

| # | 需求 | 验收方式 | 状态 |
| --- | --- | --- | --- |
| R-6.1 | 平台能在 K8s 上跑起来 | OrbStack 集群 apply 全部清单 | 已完成 |
| R-6.2 | 跨服务调用全 mTLS | 工作负载证书由 Istio CA 签发；网格外明文被重置 | 已完成 |
| R-6.3 | 多副本共享扩展配置与 Agent 定义 | 共享 PVC + `agent_storage.backend=db` | 已完成 |
| R-6.4 | 灰度切流 | canary VirtualService 已就位（权重 0），实测 100-0 / 90-10 / 0-100 / 回滚 | 已完成 |
| R-6.5 | Helm overlay（不重写上游 chart） | | 规划中 |

### R-7 未来能力

| # | 需求 | 状态 |
| --- | --- | --- |
| R-7.1 | Channel：租户连接管理 + 事件归一化 + 幂等 | 平台侧已实现，见 R-8 |
| R-7.2 | A2A：Agent 卡片 + 任务生命周期映射到 thread/run | [单轮文本接口](a2a.md) 已实现，含幂等、预算、排队取消和审计。未接流式、推送、服务账号和多轮续接 |
| R-7.3 | 知识库侧的 provider 接入（RAGFlow / LightRAG / Qdrant） | 规划中（平台侧已就绪） |

### R-8 渠道适配层

外部 IM 的消息进平台，平台按绑定选 Agent，用 DeerFlow 真实跑一次再回包。
取舍见 [adr/0007](adr/0007-channel-adapter-layer.md)，实测见
[local-runbook.md 第 13 节](local-runbook.md)。

| 编号 | 需求 | 证据 | 状态 |
| --- | --- | --- | --- |
| R-8.1 | 回调必须验真：签名 / Verification Token / 解密 | 无签名 401、错签名 401、两者都没配直接拒绝 | 已完成 |
| R-8.2 | 归属由绑定决定，不由消息决定 | 一个会话只属于一个租户；绑定里记渠道/会话/外部用户/Agent | 已完成 |
| R-8.3 | 渠道运行用发布者的 DeerFlow 身份 | 发布时记录 `agents.deerflow_owner_user_id`；控制台同步对话同样走该身份 | 已完成 |
| R-8.4 | 同一会话保持上下文 | 绑定记 thread，第二轮复用同一个 thread | 已完成 |
| R-8.5 | 事件幂等 | `channel_events` 唯一索引；重复事件回 `{"duplicate":true}` 且不重复回包 | 已完成 |
| R-8.6 | 回调要快，运行放后台 | 先答 200，run 在后台任务里 | 已完成 |
| R-8.7 | 没绑定时给出人看得懂的提示并记录会话 | 回「这个会话还没有绑定平台 Agent」；会话进「已发现的会话」 | 已完成 |
| R-8.8 | 渠道对话计入租户配额与审计 | 网关中间件照常判定；`audit_logs` 有 channel.message / channel.replied | 已完成 |
| R-8.9 | 控制台能管理渠道 | 「渠道」页：状态、绑定 CRUD、已发现的会话 | 已完成 |
| R-8.10 | 第二个渠道（Slack / 企业微信）只需写适配器 | 适配器基类 + 路由服务分离 | 规划中 |
| R-8.11 | 渠道侧的限流与防刷 | | 规划中 |
| R-8.12 | Agent 可配置工具二次确认：命中后拦截、飞书交互卡片、仅原发言人可点、超时自动拒绝。**路径 B（推荐）**：同一个 run 暂停、点完在原位置恢复，批准的参数锁定 digest 且一次性消费；**路径 A（平台默认，直至集群验证多副本/共享 checkpointer）**：本轮拒绝、批准后另开一轮。`confirmation.mode` 按 Agent 选，`PLATFORM_CONFIRMATION_DEFAULT_MODE` 默认 `refuse`，中间件不能 interrupt（旧版本 / 子 Agent）时自动退回路径 A；Confirm 中间件生产默认 `fail_open: false` | `confirmation` 字段 + `PlatformConfirmMiddleware` + `pending_confirmations` + 飞书 card；run 状态 `paused`（`runs.py`：`mark_paused` / `queue_resume` / `blocking_run`）+ worker 提交→轮询→暂停→恢复（`workers/runner.py`）+ 超时清扫（`confirmations.sweep`）；单测 `test_confirmations.py`、`test_confirmations_resume.py`（19 项：幂等重放、并行中断、非发言人、二次点击、超时竞争、会话串行化、预算 hold）、`extensions/platform-middlewares/tests/test_confirm_interrupt.py`；**真实 Gateway 端到端** `make gateway-confirm-e2e DEERFLOW_SRC=…`（7 场景：批准 / 拒绝 / 超时 / 非发言人 / 并行两个中断 / 一个 run 暂停两次 / 暂停期间新消息串行）；控制台在 Agent 抽屉「二次确认」编辑（工具名 / 前缀 / 超时 / 确认方式 / 文案，`GET·PUT /agents/{name}/confirmation`，需 `confirmations:write`），测试见 `test_confirmation_config.py`；卡片发不出去时该次工具调用直接拒绝，行落 `send_failed` + `card_error`。与预算兼容（R-9.4）：路径 B 暂停态 `budget.hold`、恢复时 `unhold`，用量只在终态结算一次（`test_budget.py`、E2E 校验账本）；路径 A 的后续一轮是独立 run，自己预留自己结算。设计与已知限制见 [adr/0012](adr/0012-飞书确认路径B暂停恢复.md) | 部分（路径 A / B、控制台编辑、真实 Gateway E2E 已实现；**集群实测、多副本 Gateway 的 resume、子 Agent 内工具走路径 B 未做**） |
| R-8.13 | Agent 可配置运行时 tool / Skill / MCP 鉴权：每次 tool call 前由控制面判定 allow/deny；**先于**二次确认，deny 不发飞书卡。策略在 Agent 定义 `authz`（不投影）；未配置则放行；配置后默认 deny + allowlist。控制面不可达 **fail-closed**。Skill 调用时再检批准与租户灰度（收窄立即生效）。覆盖：工具名、前缀、`skills`、渠道主体过滤 | `authz` 字段 + `PlatformAuthMiddleware` + `POST /authz/check` + `GET·PUT /agents/{name}/authz`（写需 `authz:write`）+ `GET /authz/decisions`；审计 `authz.decision`；Istio `/platform/v1/authz*`；控制台 Agent 抽屉「鉴权」；单测 `test_authz.py`、中间件 `extensions/.../tests/test_authz.py`。设计见 [adr/0013](adr/0013-tool-skill-mcp-auth-hooks.md) | 部分（MVP 已实现；租户底线、参数级、MCP resource、多规则完整 UI、集群实测未做） |

R-8.12 路径 A（后备）对照图；路径 B 的时序与状态机见 [architecture.md §7.3](architecture.md#73-工具二次确认飞书路径-a--路径-b)：

```mermaid
flowchart TD
  A["渠道 run 调工具"] --> B{"confirmation 策略命中？"}
  B -->|否| Allow["allow"]
  B -->|是| C{"已有同 digest 批准？"}
  C -->|是| Consume["消费一次 → allow"]
  C -->|否| D["写 pending · 发飞书卡片"]
  D --> E["await → 本轮 ToolMessage 拒绝"]
  E --> F{"原发言人 ≤30s"}
  F -->|批准| G["另开一轮 · digest 锁定放行"]
  F -->|拒绝/超时| H["另开一轮说明未执行"]
```

### R-9 执行面与发布的一致性

这一组来自与星图平台的对照评审（见 [design-review-vs-xingtu.md](design-review-vs-xingtu.md)）：
借鉴的是**不变量与语义**，不借鉴它的技术栈与规模。

| 编号 | 需求 | 证据 | 状态 |
| --- | --- | --- | --- |
| R-9.1 | run 的时限与 CRUD 的时限分开 | `deerflow_run_timeout_seconds`（默认 600s）+ `test_deerflow_client.py` | 已完成 |
| R-9.2 | 长任务不绑 HTTP 生命周期（接收 / 执行 / 订阅三段分离） | 请求只写 run 就返回，worker 领取执行；`run_events` 按 run 连续编号，`GET /agents/{name}/runs/{id}/events?after=<seq>` 按水位续拉（集群实测：seq 1→2→3、after=1 得 [2,3]、limit=1 逐页翻完）（[adr/0008](adr/0008-执行面三段分离.md)） | 已完成 |
| R-9.3 | 未知结果不自动重放副作用 | 租约过期 → `interrupted`，不自动重跑；实测记录见 runbook 第 15 节 | 已完成 |
| R-9.4 | 预算先预留后结算：run 提交前预留额度，终态按实际结算并返还差额；失败 / 中断 / 超时回补预留；控制面不可达有明确策略 | `services/budget.py` + `budget_reservations`：预留与 run 行同一事务（无额度 → 429、不落 run；账本不可用 → 503，准入 fail-closed）；结算矩阵 released / settled / forfeited，幂等、租户级 advisory lock；`reap` 兜底漏网预留；暂停态（R-8.12 路径 B）`hold` 不记用量；网关中间件 429 带 reason、生产默认 `fail_open: false`（与 Authz/Confirm 对齐）。验收：`tests/test_budget.py`（51 项，含结算矩阵 / 幂等 / worker 与 reaper 路径）、`tests/test_budget_postgres.py`（真并发，需 `PLATFORM_TEST_DATABASE_URL`）、`extensions/platform-middlewares/tests/test_quota.py` | 部分（run 级已实现；**cap 永不下发 DeerFlow** 已锁定；模型调用层占用未做，见 [adr/0009](adr/0009-预算预留结算.md)） |
| R-9.5 | `charged` 与 `reserved` 分列统计 | `GET /usage`、`GET /quota/{user}`、`/metrics` 的 `platform_budget_tokens{kind}` 都分开给出 `charged` / `reserved` / `available`；`GET /usage/reservations` 列出每笔预留及结算原因；全部从落库行算，多副本一致 | 已完成 |
| R-9.6 | 发布物有不可变身份 | 镜像带 `v<日期>-<sha>` 版本 tag | 已完成 |
| R-9.7 | 清单按 digest 固定，回滚拿得回旧版本 | `scripts/k8s-pin-digests.py --check/--write`。仓库镜像已钉 digest；本地构建镜像保持 tag，`--write` 不钉未推送镜像 | 部分（本地镜像等进仓库后再钉） |
| R-9.8 | 发布以成功回执为准 | `make k8s-up` 把本地镜像改写成 `k8s-build` 的版本 tag 再 apply + `make k8s-verify` 的矩阵 | 已完成 |
| R-9.9 | 目录同步带消费证据（下发成功 ≠ 已生效） | `GET /catalog/verify` 读回三个目录逐条比对（missing / enabled_mismatch / model_mismatch / unexpected）；`POST /catalog/sync?verify=true` 一次调用同时给结论。集群实测：干净时 `verified: true`，注入不一致后报 `enabled_mismatch` | 已完成 |
| R-9.10 | 追踪与日志是两条独立链路 | 追踪在 Postgres；日志一行一个 JSON 对象进 Loki（Compose 与 K8s 两套采集拓扑），`GET /logs` 按租户过滤。集群实测 `{service="platform-control-plane"}` 命中，标签含 level / logger | 已完成 |
| R-9.11 | 按租户、Agent、模型、框架核对用量与费用 | 告警看板、`GET /usage/breakdown`，沿用 `usage:read`。见 `test_usage_report.py`、`test_budget_postgres.py`，独立连接读取同一账本 | 已实现快照汇总，未接供应商账单，缺失费用显示未知 |

### R-10 多 Harness 评测

| 编号 | 需求 | 验收方式 | 状态 |
| --- | --- | --- | --- |
| R-10.1 | 同一套离线用例检查不同执行框架的上下文与工具结果 | `make harness-test`，逐次比较实际模型输入、回复与工具实参 | 已完成（DeerFlow、DSH、Pi 本地核心） |
| R-10.2 | 同模型、同任务、同工具权限对比真实表现，保留可复核的用量与质量结果 | [评测方案](harness-lab.md) · [实测报告](../console/lab-model.json)，3 个框架 × 3 种工具环境，检查实参、工具结果回传和最终答案 | 部分（[本机四任务各两轮](../console/lab-local.json) 72/72，DeepSeek 单任务 9/9。已有首字、缓存和环境启动数据，外部费用缺少账单依据） |
| R-10.3 | 工作室可选择已授权 Harness 并查看对比结果 | [独立执行进程](native-runtime.md) · `test_native.py`。保留既有会话，私有 Agent 绑定框架，逐轮记录版本、工具环境和用量 | 部分（DSH / Pi × 关闭工具、Seatbelt、Docker 本地模拟模型联调通过。OrbStack 本机模型 DSH + Docker、Pi + Seatbelt 两轮私有对话通过，工作室「对比框架」可进入合成任务的并排评测，未接入生产会话回放） |
| R-10.4 | 比较新建和复用环境，验证每个框架都能收到工具结果 | `make sandbox-test`，对比本机基线、macOS Seatbelt、Docker runc | 已完成（合成查询） |
| R-10.5 | 评测中心查看快照和导入本机报告 | `/#lab` 配置组合并生成本机复跑命令，查看模型实测、耗时与用量，导入 schema 1 / 2 | 已完成 |
| R-10.6 | 租户在线发起离线回放，进度持久化，支持取消、下载和历史对比 | `/#lab/jobs`，`/platform/v1/lab/jobs`，`test_lab.py` 和 `test_lab_postgres.py`。OrbStack 控制台两轮各 9/9，已验证取消和历史对比。隔离库 8 个并发提交仅 1 个入队 | 已完成（需要为租户启动独立评测进程，仅限合成任务） |
| R-10.7 | OrbStack 独立回放与对话执行进程，独立框架的私有追踪 | [本机进程](native-runtime.md) · `test_native.py` · `test_orbstack_workers.py`，按租户和执行人过滤，对照模型与工具耗时、用量及本机 API 费用 | 已实现，集群验收记录见交接 |
| R-10.8 | 实测 AioSandbox 容器生命周期 | `make aio-sandbox-test`，真实上游客户端创建后执行命令、读写文件、销毁，客户端异常时检查清理 | 已完成独立测试，不计入三框架矩阵 |

## 5. 质量约束

这些不是功能，是**不能破的约束**：

1. **零 fork**：不修改 DeerFlow 源码，所有接入走它已有的 API 与扩展点。
2. **不重复实现上游能力**：检索归 provider，执行循环由所选上游框架提供。
3. **密钥只存环境变量名**：目录表里存 `secret_ref`，不存密钥本体。
4. **多副本一致**：共享卷 + 共享数据库；指标从落库数据算，不靠进程内计数器。
5. **失败要可读**：绑定不成立、超限、越权都要给出人看得懂的原因，而不是 500。
6. **上游可升级**：平台代码不侵入上游目录结构。

## 6. 验收清单

每次改动后按顺序过一遍：

```bash
# 1) 单测
cd control-plane && ./.venv/bin/python -m pytest -q

# 2) 本地栈闭环（模型 -> Agent -> 发布 -> 对话）
cd .. && make smoke

# 3) 集群闭环（清单 apply + 网格 + 闭环）
make k8s-build && make k8s-up
make k8s-verify          # mTLS 与跨服务鉴权矩阵
```

详细步骤见 [local-runbook.md](local-runbook.md)。
