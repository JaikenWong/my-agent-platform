# 实施路线图

每阶段都以「可演示」为完成标准，不以「代码写完」为标准。

## P0 — 单租户闭环（已完成）

目标：用平台 API 创建一个 Agent，并在真实 DeerFlow 上跑完一次对话。

- [x] control-plane 骨架：FastAPI + SQLAlchemy + Postgres
- [x] DeerFlow 网关客户端适配层（封装 `/api/agents`、`/api/threads`、runs）
- [x] Agent 定义 schema（`schema/agent-definition.v1.json`）与到 AgentConfig + SOUL.md 的投影
- [x] 发布流程：draft -> published，调用 `POST /api/agents`
- [x] 本地编排：docker-compose 起 deerflow-gateway + postgres + redis
- [x] `agents_api.enabled=true` 开启，`AUTH_JWT_SECRET` 显式设置

验收已通过：`POST /platform/v1/agents` 创建后，用同一身份发起一次 DeerFlow 会话并拿到结果。
实测记录见 [local-runbook.md](local-runbook.md)。

## P1 — 多租户与安全基线（大部分完成）

- [x] 租户 / 成员表与 slug -> UUID 解析
- [x] RBAC API：基于 `users.role` 的接口鉴权（权限矩阵在 `app/auth/roles.py`，逐路由声明）
- [x] 身份映射：`make_safe_user_id(f"{tenant}:{user}")` + 缓存
- [x] 身份面：**可插拔 provider**（`dev` / `feishu` / `oidc`），飞书与标准 OIDC 都已端到端验证；
  会话存数据库（可撤销、多副本共享）、回调 state 双重提交、租户映射表；
  DeerFlow 侧零改动，占位头降级为开发模式
- [x] Keycloak 适配器（标准 OIDC：discovery + JWKS + PKCE + issuer 固定校验）
- [x] `agent_storage.backend=db` 切换，验证多副本一致
- [x] 租户中间件（注入 `extensions.middlewares`）：越权守卫、配额熔断、审计埋点
- [x] 安全基线：`allow_host_bash=false`、MCP 注册权限收口、目录归属校验
- [ ] 沙箱网络 allowlist：**只有容器沙箱（AioSandbox）支持**，本地开发用宿主机沙箱，隔离不了

验收已通过：两个租户互相看不到对方的 Agent；白名单指向别的租户的 server 会被拒绝发布。

## P2 — 目录化与下发链路（已完成）

- [x] 模型目录：平台模型 + 租户 BYOK，下发到 DeerFlow 托管模型
- [x] MCP 目录：租户级 server 注册、凭据引用（只存环境变量名）、transport 白名单校验
- [x] Skill 目录：部署内 skill 的启用状态
- [x] 下发器：经 DeerFlow 管理端 API 下发，不用改配置文件
- [x] 热生效验证：三条链路都不重启网关即生效
- [x] extensions 文档改为启动时生成，不入库
- [x] 多租户隔离修复：同步下发全量目录，靠白名单收窄 + 发布时校验归属
- [x] 可观测性：调用链按 trace 聚合（耗时/失败/token）+ 筛选 + Prometheus 指标端点
- [x] skill 审核态与灰度（MVP：状态机 + 按租户灰度 + 审计，见 [ADR-0011](adr/0011-skill-审核态与灰度.md)；产品形态待定、未做集群实测）
- [x] 告警与看板（R-5.6）：5 条基于落库数据的规则 + 控制台「告警看板」+ Prometheus 规则文件，见 [alerts.md](alerts.md)

验收已通过：在控制台改 MCP 启用状态、加入模型、切换 skill，Gateway 无需重启即生效。
三条链路各自的实测记录见 [local-runbook.md](local-runbook.md)。

## P3 — K8s 与 Istio 治理（已在真实集群 apply 并验证）

- [x] K8s 清单：namespace、ConfigMap、共享卷、控制面、网关、控制台、sandbox-provisioner、数据面
- [x] 镜像：上游网关镜像 + 平台中间件层、控制面镜像、nginx 控制台镜像、provisioner 镜像
- [x] 共享卷：extensions 文档由控制面生成到 PVC，网关用 initContainer 等它出现再启动
- [x] sandbox-provisioner 的 K8s RBAC（Pod/Service/PVC + 读 namespace）与 `PROVISIONER_API_KEY` 注入
- [x] 多副本：`ownership.type=redis`、共享 PVC、`AUTH_JWT_SECRET` 显式注入
- [x] Istio 1.31.4 控制面：PeerAuthentication STRICT、AuthorizationPolicy、VirtualService、DestinationRule
- [x] 实测 mTLS：工作负载证书由 Istio CA 签发（SPIFFE 身份），入站只接受 TLS，客户端锁定服务端身份
- [x] 实测鉴权：网关只接受 control-plane 身份；控制面只接受 console 与网关身份；其余一律 403 RBAC
- [x] 灰度切流实测：canary 权重 100-0 / 90-10 / 0-100 / 回滚四档，按 sidecar 访问日志计数
- [ ] 剩余：基于 `deploy/helm/deer-flow` 的 overlay（当前是自写清单）、多节点 RWX 存储

验收已通过：清单 apply 到 OrbStack 集群，跨服务调用全 mTLS，非授权服务间调用被拒。
实测记录见 [local-runbook.md](local-runbook.md) 第 9 节。

## P4 — 能力扩展

- [x] 知识库：**平台侧已完成** —— 租户知识库目录、按名字绑定、`knowledge_scope` 投影、
  归属与启停校验、控制台知识库中心。检索侧仍由 DeerFlow 的 provider 负责
  （平台不重复实现 RAG 链路）
- [x] Channel：**平台侧已完成** —— 可插拔适配层（飞书）、验真（签名 / Verification Token /
  解密）、绑定路由、事件去重、平台对话与回包、控制台「渠道」页。
  设计取舍见 [adr/0007](adr/0007-channel-adapter-layer.md)
- [x] A2A 单轮任务到 thread/run 的映射、能力发现、幂等和排队取消。
- [ ] A2A 独立适配服务、流式推送与服务身份。

## P5 — 执行面与发布的一致性

这一阶段的来源是与星图平台的**对照评审**
（[design-review-vs-xingtu.md](design-review-vs-xingtu.md)）：
借鉴不变量与语义，不借鉴技术栈。

- [x] run 的时限与 CRUD 的时限分开（`PLATFORM_DEERFLOW_RUN_TIMEOUT_SECONDS`，默认 600s）
- [x] **执行面三段分离的第一片**：`platform_data.runs` 队列 + `SKIP LOCKED` 领取 + 租约 +
      `POST /agents/{name}/runs`（202）+ `GET /runs/{id}`；渠道对话改走 worker 回包。
      实测：停机时排队的 run 起来后跑完；在飞中的 run 租约过期 → interrupted（不自动重放）
- [x] 执行面三段分离的第二片：`platform_data.run_events` 按 run 从 1 连续编号，
      `GET /platform/v1/agents/{name}/runs/{id}/events?after=<seq>` 按水位续拉并返回
      `next` / `more`；终态事件直接带 reply / error，只跟流也能拿到答案
      （[adr/0008](adr/0008-执行面三段分离.md)）
- [x] 镜像带不可变版本 tag（`v<日期>-<git 短 sha>`）
- [x] digest 固定机制就绪（`scripts/k8s-pin-digests.py --check/--write`），等镜像进仓库后启用
- [x] 预算预留 -> 结算（run 级），`charged` 与 `reserved` 分列；cap 下发 SDK 与模型调用层占用待做（[adr/0009](adr/0009-预算预留结算.md)「实现状态」）
- [x] 目录同步的消费证据链：`GET /platform/v1/catalog/verify` 读回三个目录逐条比对
      （missing / enabled_mismatch / model_mismatch / unexpected），
      `POST /catalog/sync?verify=true` 在同一次调用里给出结论；某个目录读不到时
      报告该目录而不是整体 502
- [x] 独立的日志采集与检索链路：一行一个 JSON 对象 + Loki + 采集器（Compose 与 K8s
      两套拓扑），`GET /platform/v1/logs` 按租户过滤（[architecture.md §10.1.3](architecture.md)）

## P6 — 多 Harness 评测与企业应用交付（拟议方向）

交付顺序和逐项验收见[星图方向的交付计划](delivery-plan.md)。

- [x] 用 [Harness 对照测试](harness-lab.md)验证 DeerFlow、DeepSeek Harness 和 Pi 三套执行循环的基本行为。
- [x] 评测中心比较本机进程基线、Seatbelt 和 Docker，按框架验证订单工具回传。
- [x] 在具备完整服务镜像的环境中单独验证 AioSandbox 的创建、文件读写、执行和销毁。
- [x] 试用前先验收私有资源权限、空 MCP 选择范围、配额拒绝和长任务租约续期。
- [x] 同一 DeepSeek 模型和同一工具授权下，跑通三个框架与三个工具环境，按次记录失败、用量及模型、工具和总耗时。
- [x] 租户回放队列，支持进度、取消、报告下载及相同组合的历史对比。
- [x] 本机多任务两轮实测 72/72，记录首字延迟、缓存命中、外部 API 费用。远程账单缺失时标为未知。
- [x] [工作室选择框架](native-runtime.md)，DSH / Pi 私有对话支持只读工具和独立预算结算。
- [x] 控制台内嵌 Langfuse 模型用量和工具树，限制租户权限。
- [x] 工作室进入评测中心比较合成任务，核对独立框架追踪。生产会话未接入回放。
- [x] 版本历史、差异、恢复到新版本，账本用量分组和预算告警。
- [x] 合成差旅问答引用核对，分享与撤销。
- [x] 工作室可导出工作流，在上游插件验证交接和暂停。
- [ ] 验收生产检索、审批快照和个人会话下的插件执行。

## 风险检查点

每个阶段结束前复核：
