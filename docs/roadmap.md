# 实施路线图

每阶段都以「可演示」为完成标准，不以「代码写完」为标准。

## P0 — 单租户闭环（最小可跑）

目标：用平台 API 创建一个 Agent，并在真实 DeerFlow 上跑完一次对话。

- [ ] control-plane 骨架：FastAPI + SQLAlchemy + Postgres
- [ ] DeerFlow 网关客户端适配层（封装 `/api/agents`、`/api/threads`、runs）
- [ ] Agent 定义 schema（`schema/agent-definition.v1.json`）与到 AgentConfig + SOUL.md 的投影
- [ ] 发布流程：draft -> published，调用 `POST /api/agents`
- [ ] 本地编排：docker-compose 起 deerflow-gateway + postgres + redis
- [ ] `agents_api.enabled=true` 开启，`AUTH_JWT_SECRET` 显式设置

验收：`POST /platform/v1/agents` 创建后，用同一身份发起一次 DeerFlow 会话并拿到结果。

## P1 — 多租户与安全基线

- [ ] 租户 / 成员 / RBAC 表与 API
- [ ] 身份映射：`make_safe_user_id(f"{tenant}:{user}")` + 缓存
- [ ] OIDC：control-plane 作为 Provider，DeerFlow 侧零改动对接
- [ ] `agent_storage.backend=db` 切换，验证多副本一致
- [ ] 租户中间件（注入 `extensions.middlewares`）：越权守卫、配额熔断、审计埋点
- [ ] 安全基线：`allow_host_bash=false`、沙箱网络 allowlist、MCP 注册权限收口

验收：两个租户互相看不到对方的 Agent；越权调用被中间件拒绝并记审计。

## P2 — 目录化与下发链路（已完成）

- [x] 模型目录：平台模型 + 租户 BYOK，下发到 DeerFlow 托管模型
- [x] MCP 目录：租户级 server 注册、凭据引用（只存环境变量名）、transport 白名单校验
- [x] Skill 目录：部署内 skill 的启用状态
- [x] 下发器：经 DeerFlow 管理端 API 下发，不用改配置文件
- [x] 热生效验证：三条链路都不重启网关即生效
- [ ] 剩余：skill 审核态与灰度、目录的租户间共享规则

验收已通过：在控制台改 MCP 启用状态、加入模型、切换 skill，Gateway 无需重启即生效。
三条链路各自的实测记录见 [local-runbook.md](local-runbook.md)。

## P3 — K8s 与 Istio 治理

- [ ] 基于 `deploy/helm/deer-flow` 的平台 overlay（不重写 chart）
- [ ] sandbox-provisioner 的 K8s RBAC 与 `PROVISIONER_API_KEY` 注入
- [ ] 多副本下的 `ownership.type=redis`、RWX 持久卷、`AUTH_JWT_SECRET` 显式注入
- [ ] Istio：PeerAuthentication STRICT、AuthorizationPolicy、VirtualService、DestinationRule
- [ ] 可观测性：`X-Trace-Id` 打通到平台用量与审计

验收：跨服务调用全 mTLS；非授权服务间调用被拒；灰度网关版本可切流。

## P4 — 能力扩展

- [ ] 知识库：租户知识库目录 -> `knowledge_scope` 投影
- [ ] Channel：租户连接管理 + 事件归一化 + 幂等
- [ ] A2A：`platform-adapters/a2a`，A2A Task <-> thread/run 映射

## 风险检查点

每个阶段结束前复核：

1. DeerFlow 上游是否有破坏性变更（看 `CHANGELOG.md` 与 `config_version`）
2. 平台自研部分是否越界成了「另一个编排引擎」
3. 凭据是否全部以引用形式存在，明文没有落库
4. 审计是否覆盖了所有配置变更路径
