# ADR-0003：Agent 定义存储使用 DeerFlow 的 db 后端

- 状态：已接受（2026-12）
- 相关：[architecture.md 第 4 节](../architecture.md)

## 背景

Agent 定义需要跨节点共享：Gateway 副本写、graph 子进程读。
DeerFlow 提供两种存储后端：`file`（默认，落文件目录）与 `db`（Postgres/SQLite）。

## 决策

生产环境使用 `agent_storage.backend=db`，`database.backend=postgres`。
平台自身的租户、成员、RBAC、配额数据另起 schema（`platform_*` 前缀表），
不复用 DeerFlow 的 `agents` 表存平台元数据。

## 依据

- `make_agent_store()` 对 `db` 后端有硬校验：`database.backend` 必须是
  `sqlite` 或 `postgres`，`memory` 直接拒绝。
- `get_agent_store()` 的跨进程保证依赖 graph 子进程同样能解析到
  `config.yaml` 并读到 `backend: db`——因此 `config.yaml` 必须挂进所有副本。
- `config` 列为单个 JSON 文档，新增 AgentConfig 字段无需迁移。
- 平台元数据与 DeerFlow 表分离，避免上游升级时 schema 冲突。

## 后果

- 需要 Postgres 成为强依赖，`file` 后端仅保留本地开发用。
- 平台控制面若要与 DeerFlow 共享同一份 Agent 定义，可以直接读写 `agents` 表，
  但更推荐通过 DeerFlow 的 HTTP API 写，让上游的受管字段与保留字段语义生效。
