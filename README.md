# my-agent-platform

基于 **DeerFlow 2.0 Harness** 的多租户 Agent 平台。

平台负责「控制面」——租户、Agent 定义、模型目录、MCP/Skill 目录、配额与审计；
Agent 的实际运行仍然由**原生 DeerFlow Gateway** 承担，不修改 DeerFlow 源码（零 fork），
可自由跟随上游升级。

## 架构速览

完整图文版：**[docs/architecture.html](docs/architecture.html)**（浏览器直接打开）。

```mermaid
flowchart LR
  B["浏览器 / 控制台"] -->|"会话 Cookie"| C["control-plane<br/>目录 · 身份 · 配额 · 审计"]
  IM["外部 IM<br/>飞书机器人"] -->|"回调 + 验签"| C
  C -->|"内部令牌 + owner 头"| G["deerflow-gateway<br/>原生 DeerFlow，零改动"]
  G -->|"每个任务一个 Pod"| S["沙箱"]
  C -.->|"中间件注入"| G
  C --- DB[("Postgres + Redis<br/>两边共用")]
  G --- DB
```

平台只占左边一列：**控制面**。右边是上游 DeerFlow 的执行面，
平台通过它**已经有的** HTTP API 与扩展点接入，没有改过一行 DeerFlow 代码。

租户隔离由四层叠加保证：**身份**（会话 → 租户用户 → DeerFlow `user_id`）、
**存储**（`agents` 表 `(user_id, name)` 唯一约束）、
**运行时**（注入的租户中间件）、
**网络**（Istio AuthorizationPolicy）。

## 文档

| 文档 | 内容 |
| --- | --- |
| [docs/handover.md](docs/handover.md) | **交接文档**：当前运行状态、临时改动、坑与待决策 |
| [docs/README.md](docs/README.md) | **文档地图**：按问题找文档、十分钟上手 |
| [docs/architecture.html](docs/architecture.html) | **架构图文版**：拓扑、五条链路、隔离四层 |
| [docs/console.md](docs/console.md) | **控制台说明**：工作室、评测中心、资源和运维视图 |
| [docs/requirements.md](docs/requirements.md) | 需求清单与逐条验收状态 |
| [docs/architecture.md](docs/architecture.md) | 总体架构、租户模型、Agent 生命周期、部署与治理 |
| [docs/deerflow-integration.md](docs/deerflow-integration.md) | DeerFlow 2.0 复用面与扩展点的事实清单（含源码位置） |
| [docs/local-runbook.md](docs/local-runbook.md) | 已验证的本地闭环步骤与踩坑记录 |
| [docs/roadmap.md](docs/roadmap.md) | 分阶段实施计划 |
| [docs/adr/](docs/adr/) | 关键架构决策记录 |

## 仓库结构

```
console/               控制台（无构建步骤的单页应用，由控制面托管）
control-plane/          平台控制面（FastAPI + Postgres + SQLAlchemy）
  app/channels/         渠道适配层：外部 IM 的消息进平台，按绑定选 Agent
extensions/
  platform-middlewares/ 以 DeerFlow AgentMiddleware 形式注入的租户/配额/审计中间件
schema/                 Agent 定义 JSON Schema（平台侧契约）
deploy/
  k8s/                  Kubernetes 部署清单
  istio/                Istio 流量治理与鉴权策略
  local/                本地开发用的 DeerFlow 配置
docs/                   设计文档与 ADR
```

## 本地启动

```bash
make up           # 拉起 postgres + redis + deerflow-gateway + control-plane
make smoke        # 端到端冒烟：建 Agent -> 发布 -> 真实对话
make test         # 控制面与中间件单测
make lint         # ruff 检查
make schema-check # 校验发布的 JSON Schema 与 pydantic 模型一致
make help         # 全部目标
```

控制面默认监听 `http://localhost:8080`。打开就能看到控制台：

| 地址 | 内容 |
| --- | --- |
| `http://localhost:8080/` | 控制台 |
| `http://localhost:8080/docs` | 控制面 API 文档（Swagger UI） |
| `http://localhost:8001/docs` | DeerFlow 网关自身的 API 文档 |

就绪探针 `/readyz` 会实际探测 DeerFlow 的 agent 管理 API 是否可用。

控制台按工作空间、资源管理、监控与运维分组。工作室管理 Agent，评测中心对照
Harness 和 Sandbox 的离线检查与 DeepSeek 实测结果，支持在线发起合成任务回放、跟踪进度、下载报告、对比历史和生成复跑命令。资源页管理模型、MCP、Skill、知识库和渠道。
可观测性页可以从平台调用链进入 [Langfuse 模型用量和工具树](docs/local-runbook.md)，日志页用于排障。复跑方式见[评测说明](docs/harness-lab.md)。

创建 Agent 时可选择[按租户启用的 DSH 或 Pi](docs/native-runtime.md)。默认的 DeerFlow 流程为**选模型 → 写提示词 → 挂 MCP、Skill 与知识库 → 确认**，
最后一步直接写入平台目录并发布到 DeerFlow。绑定建完还能改——Agent 抽屉里的
「编辑绑定」改完会重新发布。

绑定不是写进定义就算数：DeerFlow 的 MCP 与 Skill 都是「白名单 × 部署启停状态」
取交集，所以平台在发布前会校验，对不上的绑定直接拒绝发布，而不是发一个
用不了所选能力的 Agent。

可观测性页按 trace 聚合调用链：控制面 API 调用、DeerFlow 的 run 摘要，
以及运行时事件（`run.start` / `llm.ai.response` / `llm.tool.result` / `run.end`），
并给出每条链的耗时、失败数与 token；指标另有 Prometheus 端点 `/platform/v1/metrics`。

平台已在 Kubernetes + Istio 1.31.4 上实测：跨服务调用全 mTLS，
非授权服务间调用返回 403。身份面支持飞书 SSO（登录 → 回调 → 会话 → 带 Cookie 调业务 API
已端到端验证），开发模式仍可用占位头。

## 许可

平台代码采用与 DeerFlow 一致的 MIT 许可。DeerFlow 本身版权归 ByteDance 所有。
