# my-agent-platform 需求清单

> 这份文档回答两个问题：**平台要解决什么问题**，以及**每条需求是否真的做到了**。
> 设计取舍在 [architecture.md](architecture.md)，上游事实核对在 [deerflow-integration.md](deerflow-integration.md)，
> 怎么跑起来在 [local-runbook.md](local-runbook.md)，阶段进度在 [roadmap.md](roadmap.md)。

## 1. 目标

让一个团队能在一套部署上管理多个租户的 Agent，而 Agent 的运行时仍然是**上游原生 DeerFlow**。

具体要成立的四件事：

1. 租户之间真的隔离（不是靠"大家自觉不越权"）。
2. Agent 的能力（MCP / Skill / 知识库 / 模型）由平台统一目录管控，且改了立刻生效。
3. 平台自己的认证可信（不是客户端自称身份）。
4. 一次对话的每一步都能查得到（模型调了几次、调了哪个工具、花了多少 token）。

## 2. 非目标

明确**不做**的事，避免范围蔓延：

| 不做 | 原因 |
| --- | --- |
| 自建 Agent 运行时 | DeerFlow 已有完整的定义 CRUD、会话、沙箱、checkpoint；重写等于背两套 harness |
| 自研 RAG 链路 | 检索归 DeerFlow 的 provider（RAGFlow / LightRAG / Qdrant / Milvus）；平台只管目录与权限 |
| 改造 DeerFlow 源码 | 零 fork 是硬约束：升级上游不能打架 |
| 把密钥存进数据库 | 目录里只存环境变量名（<BT`secret_ref<BT`），密钥永远在环境里 |
| 进程内计数器式的指标 | 指标从落库的 span 算出来，多副本口径一致、重启不丢 |

## 3. 角色与用户旅程

| 角色 | 能做什么 | 现在的入口 |
| --- | --- | --- |
| 租户管理员 | 建 Agent、配目录、发布、看用量与审计 | 控制台「工作室 / 各中心」 |
| 租户成员 | 用 Agent 跑任务、看自己的调用链 | 控制台「工作室」的 Agent 抽屉 |
| 平台运维 | 部署、扩缩容、配身份提供方与配额 | K8s + <BT`.env<BT` + Istio 策略 |

## 4. 能力清单

状态取值：**已完成**（有实测记录）/ **部分**（主链路可用，边界未覆盖）/ **规划中**。

### R-1 Agent 定义与生命周期

| # | 需求 | 验收方式 | 状态 |
| --- | --- | --- | --- |
| R-1.1 | 用结构化定义创建 Agent 草稿，字段有公开契约 | <BT`schema/agent-definition.v1.json<BT` + <BT`test_schema_contract.py<BT` | 已完成 |
| R-1.2 | 发布时把定义投影成 DeerFlow 的 AgentConfig + SOUL.md | 网关侧 <BT`deerflow.agents<BT` 里能看到 config 与 soul | 已完成 |
| R-1.3 | 改绑定后重新发布即时生效，不用重建 Agent | <BT`PUT /platform/v1/agents/{name}<BT` 后立即查网关 | 已完成 |
| R-1.4 | 绑定不成立时**拒绝发布**并说清是哪一条 | 返回 409 + <BT`the bindings cannot take effect: ...<BT` | 已完成 |
| R-1.5 | Agent 归档后不再接受新会话 | <BT`archive<BT` 后网关侧删除定义 | 已完成 |

### R-2 目录（模型 / MCP / Skill / 知识库）

| # | 需求 | 验收方式 | 状态 |
| --- | --- | --- | --- |
| R-2.1 | 平台目录是部署的**唯一真源**，改完热生效 | 三条通道都走管理端 API，改完不重启网关 | 已完成 |
| R-2.2 | 同步下发**全量并集**，Agent 侧用白名单收窄 | 绑定组只看到自己那几项；继承组看到全集 | 已完成 |
| R-2.3 | 跨租户引用会被拒 | 引用别的租户的 MCP server -> 409 | 已完成 |
| R-2.4 | 被停用的能力不能被绑定 | 停用后发布被拒，错误信息点名是哪一项 | 已完成 |
| R-2.5 | 模型目录支持平台级与租户级 | <BT`GET /platform/v1/catalog/models<BT` | 已完成 |
| R-2.6 | 知识库是租户资源，Agent 按**名字**绑定 | <BT`knowledge.bases<BT` -> dataset id | 已完成 |
| R-2.7 | 知识库 scope 按 DeerFlow 契约校验后才下发 | 平台侧复刻 <BT`knowledge_scope<BT` v1 并拒绝非法 scope | 已完成 |
| R-2.8 | 检索质量与召回策略归 provider，平台不重复实现 | 平台侧只有目录与投影，没有 RAG 代码 | 已完成 |
| R-2.9 | Skill 的审核态与灰度发布 | | 规划中 |

### R-3 身份与会话

| # | 需求 | 验收方式 | 状态 |
| --- | --- | --- | --- |
| R-3.1 | 身份提供方可插拔（标准 OIDC / 飞书 / 开发头） | <BT`app/auth/<BT` 下的 provider 接口 | 已完成（飞书已实测，Keycloak 待补） |
| R-3.2 | 会话由平台自己持有，可撤销、多副本共享 | 会话表 <BT`auth_sessions<BT`，登出即删 | 已完成 |
| R-3.3 | 回调 state 防 CSRF | 双重提交：平台写 HttpOnly Cookie 再比对 | 已完成 |
| R-3.4 | 外部身份映射到租户与角色 | <BT`identity_links<BT` + <BT`users.role<BT` | 已完成 |
| R-3.5 | 身份提供方不可用时不影响 DeerFlow 侧 | DeerFlow 只认内部令牌，零改动 | 已完成 |
| R-3.6 | 标准 OIDC（Keycloak）适配器 | | 规划中 |
| R-3.7 | 接口按 <BT`users.role<BT` 做权限判定 | | 规划中 |

### R-4 运行时治理与隔离

| # | 需求 | 验收方式 | 状态 |
| --- | --- | --- | --- |
| R-4.1 | 租户中间件注入网关进程（越权守卫 / 配额 / 审计） | <BT`extensions.middlewares<BT` | 已完成 |
| R-4.2 | 配额超限在模型调用前被拒 | 中间件拒绝并给出可读原因 | 已完成 |
| R-4.3 | 隔离四层叠加（身份 / 存储 / 运行时 / 网络） | 跨租户读他人 Agent -> 404；非授权服务间调用 -> 403 | 已完成 |
| R-4.4 | 网关只接受控制面身份，控制面只接受控制台与网关身份 | Istio AuthorizationPolicy + 实测矩阵 | 已完成 |
| R-4.5 | 沙箱网络白名单、宿主机 bash 关闭 | <BT`allow_host_bash=false<BT` + <BT`network.mode=allowlist<BT` | 部分（仅容器沙箱支持） |

### R-5 可观测性

| # | 需求 | 验收方式 | 状态 |
| --- | --- | --- | --- |
| R-5.1 | 控制面与运行时的事件落在同一条 trace | <BT`X-Trace-Id<BT` 贯通，实测一条链上多类 span | 已完成 |
| R-5.2 | 每条链路给出聚合（耗时 / 失败 / token） | <BT`GET /platform/v1/traces<BT` 返回聚合与 overview | 已完成 |
| R-5.3 | 支持按类型 / 状态 / Agent / 时间筛选 | 同上接口的查询参数 | 已完成 |
| R-5.4 | Prometheus 指标端点 | <BT`GET /platform/v1/metrics<BT` | 已完成 |
| R-5.5 | 控制台可观测性视图能直接看瀑布流 | 「可观测性」页的抽屉 | 已完成 |
| R-5.6 | 告警与看板 | | 规划中 |

### R-6 部署与治理

| # | 需求 | 验收方式 | 状态 |
| --- | --- | --- | --- |
| R-6.1 | 平台能在 K8s 上跑起来 | OrbStack 集群 apply 全部清单 | 已完成 |
| R-6.2 | 跨服务调用全 mTLS | 工作负载证书由 Istio CA 签发；网格外明文被重置 | 已完成 |
| R-6.3 | 多副本共享扩展配置与 Agent 定义 | 共享 PVC + <BT`agent_storage.backend=db<BT` | 已完成 |
| R-6.4 | 灰度切流 | canary VirtualService 已就位（权重 0），未实测 | 部分 |
| R-6.5 | Helm overlay（不重写上游 chart） | | 规划中 |

### R-7 未来能力

| # | 需求 | 状态 |
| --- | --- | --- |
| R-7.1 | Channel：租户连接管理 + 事件归一化 + 幂等 | 规划中 |
| R-7.2 | A2A：Agent 卡片 + 任务生命周期映射到 thread/run | 规划中 |
| R-7.3 | 知识库侧的 provider 接入（RAGFlow / LightRAG / Qdrant） | 规划中（平台侧已就绪） |

## 5. 质量约束

这些不是功能，是**不能破的约束**：

1. **零 fork**：不修改 DeerFlow 源码，所有接入走它已有的 API 与扩展点。
2. **不重复实现上游能力**：检索归 provider，运行时归 DeerFlow。
3. **密钥只存环境变量名**：目录表里存 <BT`secret_ref<BT`，不存密钥本体。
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