# ADR-0001：包裹原生 DeerFlow Gateway，不 fork

- 状态：已接受（2026-12）
- 相关：[architecture.md 第 2.3 节](../architecture.md)

## 背景

平台需要一个多租户 Agent 运行时。可选路径有三条：
(a) fork DeerFlow 改造；(b) 自建 Runtime Service，把 DeerFlow 当库嵌入；
(c) 包裹原生 Gateway。

## 决策

采用 (c)。平台自研控制面，运行时用未修改的 DeerFlow Gateway。

## 依据

源码核验后有三条决定性事实：

1. `create_deerflow_agent()` 是纯参数工厂，不读 YAML、不依赖进程级全局状态。
   嵌入方案技术上可行，但要求平台自己接管会话、流式、checkpoint 与沙箱生命周期——
   等于重写 DeerFlow 的一半，且每次上游升级都要重新对齐。
2. DeerFlow 自带完整的 Agent 定义 CRUD（`/api/agents`），字段覆盖
   prompt / tools / MCP / skill / 模型行为。平台要补的是租户维度，不是定义面本身。
3. `agent_storage.backend=db` 让 Agent 定义落 Postgres 跨节点共享，
   多副本部署天然一致，无需自建同步机制。

## 后果

**得到**：上游可自由升级；平台代码不承担 harness 的复杂度；沙箱、记忆、子 Agent、
Channel 等能力开箱可用。

**付出**：接受 DeerFlow 的运行时语义，无法自由改变执行模型；
部分配置是进程级的（`config.yaml`、`extensions_config.json`），
租户级差异化只能靠 per-agent 字段收敛；
上游 API 变更需适配（已用 client 适配层 + 契约测试隔离）。

## 被否决的替代方案

- **(a) fork**：升级成本随时间线性增长，且会把上游 bug 修复挡在门外。
- **(b) 自建 Runtime**：控制力最强，但要自己实现流式、checkpoint、沙箱编排，
  在 P0 阶段会把交付时间拉长一个数量级。若将来出现「必须改变执行模型」的硬需求，
  可基于 `create_deerflow_agent` 的纯参数接口另开一条 Runtime 路径——
  届时决策可逆，因为接口本身是稳定的。
