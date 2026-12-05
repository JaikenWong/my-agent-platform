# my-agent-platform

基于 **DeerFlow 2.0 Harness** 的多租户 Agent 平台。

平台负责「控制面」——租户、Agent 定义、模型目录、MCP/Skill 目录、配额与审计；
Agent 的实际运行仍然由**原生 DeerFlow Gateway** 承担，不修改 DeerFlow 源码（零 fork），
可自由跟随上游升级。

## 架构速览

```
浏览器 / IM / A2A
        │
   Istio Ingress (mTLS)
        │
   ┌────▼──────────────────────────┐
   │ platform-console (Next.js)    │  Agent 创建器、模型目录、MCP/Skill 目录
   └────┬──────────────────────────┘
        │
   ┌────▼──────────────────────────┐
   │ platform-control-plane        │  租户/RBAC、Agent 注册表、目录、配额、审计
   │ (FastAPI + Postgres)          │
   └────┬───────────────┬──────────┘
        │               │
 ┌──────▼────────┐  ┌───▼──────────────┐
 │ deerflow-     │  │ platform-adapters │
 │ gateway (N)   │  │ 知识库 / A2A /    │
 │ 原生 DeerFlow │  │ Channel 桥接      │
 └──────┬────────┘  └──────────────────┘
        │ 每个任务独立沙箱
 ┌──────▼────────┐
 │ sandbox pods  │
 └───────────────┘
```

租户隔离由三处叠加保证：**OIDC 身份映射**（租户用户 → DeerFlow `user_id`）、
**注入的租户中间件**（`extensions.middlewares`，Agent 创建时链路注入）、
**Istio AuthorizationPolicy**（网络层）。

## 文档

| 文档 | 内容 |
| --- | --- |
| [docs/architecture.md](docs/architecture.md) | 总体架构、租户模型、Agent 生命周期、部署与治理 |
| [docs/deerflow-integration.md](docs/deerflow-integration.md) | DeerFlow 2.0 复用面与扩展点的事实清单（含源码位置） |
| [docs/local-runbook.md](docs/local-runbook.md) | 已验证的本地闭环步骤与踩坑记录 |
| [docs/roadmap.md](docs/roadmap.md) | 分阶段实施计划 |
| [docs/adr/](docs/adr/) | 关键架构决策记录 |

## 仓库结构

```
console/               控制台（无构建步骤的单页应用，由控制面托管）
control-plane/          平台控制面（FastAPI + Postgres + SQLAlchemy）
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

控制台左导航分五个区：**工作室**（Agent 列表、详情与对话）、**MCP 中心**、
**Skill 中心**、**模型**、**可观测性**。

创建 Agent 走分步向导：**选模型 → 写提示词 → 挂 MCP 与 Skill → 确认**，
最后一步直接写入平台目录并发布到 DeerFlow。绑定建完还能改——Agent 抽屉里的
「编辑绑定」改完会重新发布。

绑定不是写进定义就算数：DeerFlow 的 MCP 与 Skill 都是「白名单 × 部署启停状态」
取交集，所以平台在发布前会校验，对不上的绑定直接拒绝发布，而不是发一个
用不了所选能力的 Agent。

可观测性页按 trace 聚合调用链：控制面 API 调用、DeerFlow 的 run 摘要，
以及运行时事件（`run.start` / `llm.ai.response` / `llm.tool.result` / `run.end`）。

## 许可

平台代码采用与 DeerFlow 一致的 MIT 许可。DeerFlow 本身版权归 ByteDance 所有。
