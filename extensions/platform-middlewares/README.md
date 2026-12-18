# platform-middlewares

平台注入到**原生 DeerFlow Gateway** 的中间件。通过 DeerFlow 的
`extensions.middlewares` 配置点加载，不修改 DeerFlow 源码。

## 安装

这些中间件运行在 DeerFlow 的 Python 进程里，因此要装进 Gateway 的镜像：

```bash
# 在 DeerFlow 仓库根目录
cd backend && uv pip install -e /path/to/extensions/platform-middlewares
```

## 启用

在 DeerFlow 的 `config.yaml` 中：

```yaml
extensions:
  middlewares:
    - class: platform_middlewares.tenant_guard:PlatformTenantGuardMiddleware
      apply_to: both
      kwargs:
        denied_tool_prefixes: ["bash_write_"]
    # Auth before Confirm: unauthorized tools never get a Feishu card.
    - class: platform_middlewares.authz:PlatformAuthMiddleware
      apply_to: both
      kwargs:
        control_plane_url: http://platform-control-plane:8080
        fail_open: false
    - class: platform_middlewares.confirm:PlatformConfirmMiddleware
      apply_to: both
      kwargs:
        control_plane_url: http://platform-control-plane:8080
        fail_open: false
    - class: platform_middlewares.quota:PlatformQuotaMiddleware
      apply_to: lead
      kwargs:
        control_plane_url: http://platform-control-plane:8080
        fail_open: false
    - class: platform_middlewares.audit:PlatformAuditMiddleware
      apply_to: both
      kwargs:
        control_plane_url: http://platform-control-plane:8080
```

`apply_to` 可选 `both`（默认）、`lead`、`subagent`。
`kwargs` 必须是 JSON 类型（对象、数组、字符串、数字、布尔或 null）。

## 契约

- 身份一律取自 DeerFlow 的 `resolve_runtime_user_id(runtime)`，
  绝不从模型输入或请求参数推导。
- `release_policy_parameters()` 声明策略身份——DeerFlow 的 assembly descriptor
  优先采信声明值，策略变更会改变 Agent 的行为指纹。
- 配额分两道：**准入**（run 提交时在控制面数据库里预留额度，账本不可达则拒绝，fail-closed，
  不在本中间件里）和**本中间件**（已准入 run 的每次模型调用前，问控制面「已确认消耗是否用尽」）。
  用尽时控制面回 429 + `reason`，原因原样进给用户的话里。
- 控制面不可达时，本中间件按 `fail_open` 决定：生产默认 **false**（fail-closed，与 Authz /
  Confirm 对齐）；`fail_open=True` 则放行已准入 run。两种情况的提示与日志都写明
  「控制面不可达 + 当前策略」。设计见 [ADR-0009](../../docs/adr/0009-预算预留结算.md)。

## 鉴权中间件（Auth Hook）

`PlatformAuthMiddleware` 在每次 tool call 前问控制面 `POST /platform/v1/authz/check`。
deny → ToolMessage error，**不**进入确认。控制面不可达默认 **fail-closed**（与 Confirm /
Quota 生产默认一致）；可用 kwargs / `PLATFORM_AUTHZ_FAIL_OPEN` 覆盖。链位必须在 Confirm 之前。
设计见 [ADR-0013](../../docs/adr/0013-tool-skill-mcp-auth-hooks.md)。

## 确认中间件（路径 B）

`PlatformConfirmMiddleware` 向控制面 check，回 `interrupt` 时自己调 LangGraph `interrupt()` 让 run 暂停，
点击或超时后在同一线程的检查点恢复。要点：

- 请求里带 `tool_call_id`（重放时控制面据此幂等）与 `capabilities: ["interrupt"]`；构造参数
  `interrupt_enabled=False` 或在子 Agent 里时能力为空，控制面按路径 A 处理。
- check 包在 `@task` 里（结果进检查点），`interrupt()` 不在任何 `try/except` 里。
- 只有 `confirmation_id` 对得上、`decision == approve`、且参数 digest 与批准时锁定的一致才执行工具。
- digest 算法（`json.dumps(sort_keys, ensure_ascii=False, default=str)` → sha256 前 32 位）与控制面
  `services/confirmations.args_digest` 必须一致，两边的单测各固定同一组向量。
- 真实 Gateway 端到端：`make gateway-confirm-e2e DEERFLOW_SRC=/path/to/deer-flow`（需 `uv sync` 过的上游
  `backend/.venv`，并 `uv pip install -e` 本包）。

## 注意

`ClarificationMiddleware` 必须始终位于 middleware 链末尾。DeerFlow 的插入逻辑会
自动把它顶回末尾，所以平台中间件不需要自己处理这件事。
