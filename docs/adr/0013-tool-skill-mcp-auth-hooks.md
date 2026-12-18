# ADR-0013：Tool / Skill / MCP 运行时鉴权 Hook

- 状态：**已接受；MVP 已实现（2026-12-18）**
- 相关：[R-8.13](../requirements.md) · [architecture.md](../architecture.md) ·
  [ADR-0002](0002-shared-gateway-tenant-middleware.md) · [ADR-0006](0006-role-and-permission-model.md) ·
  [ADR-0011](0011-skill-审核态与灰度.md) · [ADR-0012](0012-飞书确认路径B暂停恢复.md)
- 设计全文：Project Library `docs/tool-skill-mcp-auth-hooks.md`

## 背景

投影白名单与静态 `PlatformTenantGuardMiddleware` 不足以表达「渠道用户 × MCP 写工具」这类运行时策略。
二次确认（R-8.12）回答的是「允许调，但要不要人点一下」；本决策补的是「这一次 tool call，这个主体能不能用这个能力」。

## 决策

1. **零 fork**：只挂 `extensions.middlewares` 的 `PlatformAuthMiddleware`（`wrap_tool_call` /
   `awrap_tool_call`）+ 控制面 `POST /platform/v1/authz/check`；策略在 Agent 定义 `authz` 字段，
   **不投影**到 DeerFlow（与 `confirmation` 同模式）。
2. **流水线**：`tenant_guard → auth → confirm → quota → audit`。Auth deny **不**建
   `pending_confirmations`、**不**发飞书卡。
3. **控制面不可达**：**fail-closed**（deny）。生产默认与 Confirm / Quota 对齐为 fail-closed
   （2026-12-18 策略包）；可用 `PLATFORM_AUTHZ_FAIL_OPEN` / kwargs `fail_open` 覆盖。
4. **MVP 策略范围**：仅 Agent `authz`（无租户底线表）。未配置 `authz` 的 Agent 不启用策略（放行）；
   一旦配置，`default_effect` 默认 **deny**（allowlist：未声明允许的一律拒绝）。
5. **Skill runtime gate**：调用时再检 `approved && covers_tenant`；灰度收窄**立即**对调用生效
   （补 ADR-0011「收窄不追溯」）。
6. **权限**：`authz:read` / `authz:write`（owner/admin 可写；member 只读）。Istio console/gateway
   白名单 `/platform/v1/authz*`；`/agents/{name}/authz` 已由 `agents*` 覆盖。
7. **不做（MVP）**：参数级策略、MCP resource/prompt 级、租户底线表、`effect: confirm` 桥接。

## 后果

- 高敏 Agent 可立即用 deny + allowlist；存量未配 `authz` 的 Agent 行为不变。
- Auth 与 Confirm 正交可组合；错误文案含主体、规则、工具名、Agent。
- 决策写入 `audit_logs`（`authz.decision`），多副本从落库聚合，不依赖进程内存。

## 已知限制

- 控制台 MVP 编辑单条 allow 规则（完整多规则 UI 后续）。
- Skill↔tool 映射靠命名约定（同名 / `skill_` / `skill.` 前缀）与规则里的 `skills` 列表。
- MCP resources 直读仍不可见（无上游 hook）；参数级延后。
