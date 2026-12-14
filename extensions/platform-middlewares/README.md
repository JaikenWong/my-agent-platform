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
    - class: platform_middlewares.confirm:PlatformConfirmMiddleware
      apply_to: both
      kwargs:
        control_plane_url: http://platform-control-plane:8080
        fail_open: true
    - class: platform_middlewares.quota:PlatformQuotaMiddleware
      apply_to: lead
      kwargs:
        control_plane_url: http://platform-control-plane:8080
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
- 配额中间件在控制面不可达时默认 **fail-open**（配额服务故障不应拖垮所有租户），
  可用 `fail_open=False` 反转。

## 注意

`ClarificationMiddleware` 必须始终位于 middleware 链末尾。DeerFlow 的插入逻辑会
自动把它顶回末尾，所以平台中间件不需要自己处理这件事。
