# ADR-0002：共享 Gateway + 租户中间件做隔离

- 状态：已接受（2026-12）
- 相关：[architecture.md 第 3 节](../architecture.md)

## 背景

多租户隔离可以按物理粒度做：每个租户一套部署（强隔离、贵），
或者所有租户共享一套运行时，靠软件隔离（便宜、弱）。

## 决策

采用共享 Gateway。隔离由四层叠加保证：

1. **身份**：OIDC 校验后 `bind_authenticated_user(user_id)`，
   租户映射为 `make_safe_user_id(f"{tenant}:{user}")`。
2. **存储**：`agents` 表 `(user_id, name)` 唯一约束，跨租户读他人 Agent 得到 404。
3. **运行时**：通过 `extensions.middlewares` 注入租户中间件，
   做越权守卫、集群级配额熔断与审计。
4. **网络**：Istio AuthorizationPolicy。

## 依据

- DeerFlow 原生按 `user_id` 分桶：Agent 定义、记忆、上传物、子 Agent 目录
  都按用户隔离。租户只是 `user_id` 的一种编码方式，不需要额外机制。
- `extensions.middlewares` 是上游正式支持的注入位（`ConfiguredMiddlewareSpec`，
  支持 `apply_to: lead|subagent|both` 与 JSON kwargs），无需改上游代码。
- DeerFlow 的 middleware 链有固定语义（`ClarificationMiddleware` 必须在最后、
  `@Next`/`@Prev` 锚点冲突会报错），自建隔离层容易踩到这些不变量。

## 后果

**得到**：单套运行时摊薄成本；租户新增无需部署变更；配额可在集群维度统一计量。

**付出**：进程级配置（`config.yaml`、`extensions_config.json`）无法按租户差异化，
租户差异必须靠 per-agent 白名单收敛；若出现需要独占配置的大客户，
需为其分配独立 Gateway 副本（这构成一个后期的混合形态，但不影响当前架构）。

## 何时重新评估

出现以下任一情况时重新评估：
- 某租户要求物理隔离（合规/数据驻留）
- 单个租户负载需要独占资源池
- 进程级全局配置导致的租户串扰无法用白名单收敛
