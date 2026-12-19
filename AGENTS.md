# AGENTS.md

给在这个仓库里工作的 AI：先读这三件事，再动手。

## 1. 怎么快速接手

1. `docs/handover.md` —— 当前状态、临时改动、坑（**先读**，会随时间更新）。
2. `docs/architecture.md` —— 拓扑与链路；`docs/adr/` —— 不可逆决策。
3. `docs/requirements.md` —— 能力清单与验收状态（改功能必须同步）。

## 2. 不能破的约束

- **零 fork DeerFlow**：Agent 运行时、MCP、Skill、知识库、渠道都在上游 DeerFlow 里，
  平台只做多租户、目录、观测、执行面。不要把上游能力在 `control-plane/` 里重写一遍。
- **密钥只存环境变量名**：仓库里只出现 `secret_ref` / Secret 的 key 名，
  绝不提交密钥值；日志、提交信息、文档同理。
- **新增 API 必须显式鉴权**：`require_permission("...:read|write")`，
  权限名同步加进 `control-plane/app/auth/roles.py` 的矩阵。
- **控制台会调的新路径要进网格白名单**：`deploy/istio/20-authorization-policy.yaml`
  的 console 规则，否则线上是 `403 RBAC: access denied`（本地 dev 模式看不出来）。
- **多副本一致**：指标与统计从落库数据算，不要依赖进程内状态。
- **失败要可读**：错误信息说清"谁拒绝、为什么"，别只回 500。

## 3. 怎么验证（这些命令真的跑过）

```bash
cd control-plane && ./.venv/bin/python -m pytest -q     # 462 passed, 12 skipped（5 个并发用例需 PLATFORM_TEST_DATABASE_URL，7 个真实 Gateway E2E 需 DEERFLOW_SRC）
make gateway-confirm-e2e DEERFLOW_SRC=/path/to/deer-flow # 飞书确认路径 B 对真实 Gateway 的 7 个场景（可选）
make harness-test        # DeerFlow / DSH / Pi × 4 用例，12 项
make sandbox-test        # 3 沙箱 × 3 框架矩阵 + 17 个单测
./scripts/k8s-verify.sh  # mTLS + 鉴权矩阵（探针缺失时会自动重建）
```

集群是 OrbStack 里的 K8s（namespace `agent-platform`）。控制面/控制台都用
`kubectl port-forward` 看：

```bash
kubectl port-forward -n agent-platform svc/platform-console 18090:3000    # 控制台
kubectl port-forward -n agent-platform svc/platform-control-plane 18081:8080
```

## 4. 容易踩的坑

- 先 `kubectl set env ... PLATFORM_IDENTITY_PROVIDER-` 再 `kubectl apply -f deploy/k8s/20-control-plane.yaml`，
  否则 `value` 与 `valueFrom` 并存会报错。
- 端口转发绑的是 Pod，**Pod 一换就断**；后台任务还有时限，用重连循环。
- `localhost:8080` 同时被 compose 的控制面容器发布；kubectl 转发绑 `127.0.0.1:8080`
  才抢得过来，转发一断就落到 compose 旧控制面（`server: uvicorn`、`/studio.js` 404）。
- 鉴权探针是 bare pod，睡一小时就退出；`k8s-verify.sh` 会自动重建。
- 控制台无构建步骤、发版后 URL 不变，改动必须靠 `Cache-Control: no-cache` 让浏览器复验
  （已在 `deploy/k8s/nginx-console.conf`）。
- 飞书登录用 `identity_links` 把外部企业映射到已存在的租户；首次登录会自动建一个
  `feishu-<tenant-key>` 租户。
