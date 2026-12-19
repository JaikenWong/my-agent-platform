# 交接文档

> 写给接手的 AI（或下一个开发者）：本文只讲**现在是什么状态、从哪下手、哪里有坑**。
> 设计与取舍不在这里，见 [architecture.md](architecture.md) 与 [adr/](adr/)。
>
> 最后更新 2026-12-19，含自托管 Langfuse LLM 观测 MVP（R-5.7）、Tool/Skill/MCP 运行时鉴权 Hook MVP（R-8.13）、Skill 审核态与租户灰度 MVP（R-2.9）、预算预留 → 结算（run 级，`services/budget.py`）、飞书二次确认路径 A（后备）与**路径 B（同 run 暂停 / 恢复，默认）**
> （`confirmation` + `PlatformConfirmMiddleware` + run 状态 `paused`）、控制台编辑二次确认与「卡片发送失败即拒绝」；告警与看板（R-5.6，`services/alerts.py`）；
> 拓扑 / 确认流 / 鉴权流见文内 Mermaid 与 [architecture.md](architecture.md)。

---

## 1. 一句话现状

最新镜像与回退说明见[交付计划](delivery-plan.md)。知识库增加离线引用评测、可撤销的租户内问答快照分享与复跑。工作室可比较版本并恢复到新版本，告警看板增加按 Agent、模型和框架查看用量的入口。早期部署标签仅记录当时的环境，升级前应核对集群现值。

控制面 + 控制台 + 网关中间件已经能在 OrbStack 的 K8s 集群上完整跑通：多租户、目录热生效、
身份、平台调用链 + Loki 日志、渠道、异步执行面都有实测记录。
可观测性新增 Langfuse 标签与平台运行直达入口（R-5.7）。现场 Langfuse v4 禁止 iframe，旧接口返回 404。已用 v2 observations 只读匹配已有的 4 条追踪、68 个节点。已在 OrbStack 的 agent-platform 命名空间滚动更新控制面和控制台到 `v20261219-60b8039`，更新了控制台到控制面的 Istio 白名单。飞书登录态下打开 [Langfuse 观测页](http://localhost:8080/#traces/langfuse) 已看到现场模型用量。见[部署说明](local-runbook.md)。

首次接入时控制面 revision 35、控制台 revision 11，上一个版本分别为 34 和 10。网关和 Langfuse 未重新发布。未登录访问 Langfuse API 返回 401，非控制台服务身份被网格拒绝（403）。本机默认 istioctl 1.18 无法解析集群 1.31.4 的代理配置，本次直接读取 Envoy 证书、监听器和上游 TLS 配置复核。
后续仅更新控制台到 `v20261219-a4dac5b`（revision 13）。已在登录态核对 Langfuse 列表与详情、平台运行明细与汇总，均使用工作室当前展示名。平台调用链可按展示名或内部标识搜索，汇总仍按内部标识区分 Agent。owner / admin 默认进入 Langfuse，member 默认进入平台调用链。`/#traces/platform` 可直接打开请求明细和按操作汇总。每次最多加载 500 条，按当前筛选结果计算失败调用数和 P95。已验证 8080 和 18090 的资源版本、飞书登录态下的默认标签与列表。前端回归测试用 `node --test scripts/test_console_traces.mjs`。

控制面与控制台随后更新至 `v20261219-41d7322`。 acme 在当前 Mac 登录会话中启用 [评测与对话执行机](native-runtime.md)，提供本机 GPT-OSS 模型。控制台从页面提交本机合成查询 9/9 通过，下载并导入后仍为 9/9。

新增 Agent Studio 浅色界面、状态筛选、排序、卡片与列表切换，以及评测中心。
三个 Harness 与三个执行环境的 36 项合成功能检查已通过，结果快照随前端分发，
另有 DeepSeek 同一合成订单查询实测 9/9 通过。评测中心可提交离线回放和比较历史，也可生成本机命令。命令带 `--live` 才调用付费模型。
回放需要为每个租户启动独立的 `scripts/harness-lab/worker.py --tenant <slug>`，连接控制面数据库。回放 API 已发布。acme 进程已在 OrbStack 接通，浏览器两轮各 9/9，取消和历史对比均验收。
详见 [harness-lab.md](harness-lab.md)。工作室 DSH 和 Pi 需要另启[独立对话执行进程](native-runtime.md)。临时 PostgreSQL + 模拟模型已验证两种框架和三种工具环境的两轮对话。该进程与评测回放互相独立，默认关闭。本机真实模型已测 DSH + Docker、Pi + Seatbelt 的双轮对话，两者均正确记忆前一轮标记。平台调用链读私有运行记录，Pi 382 Token 对上了预算账本。四个任务各两轮本机实测 72/72，详见[评测中心](harness-lab.md)。工作室已增加合成评测入口。
[A2A 单轮文本接口](a2a.md)支持发布者能力卡、幂等提交、查询与排队取消。工作室可导出上游工作流插件脚本。Skill 审核态与灰度（R-2.9）MVP 已落地。预算预留结算 run 级已实现，**cap 永不下发 DeerFlow**，模型调用层占用待做。

控制面常规测试 479 项，另有 9 个 Postgres 用例需 `PLATFORM_TEST_DATABASE_URL`，7 个真实 Gateway E2E 需 `DEERFLOW_SRC`。中间件 32 项，评测工具单测 20 项，`make harness-test` 12 项，沙箱矩阵 36 项。另有控制台 16 项、工作流插件交接 4 项。真实 AioSandbox 单独验证了两轮，见[评测说明](harness-lab.md)。
集群同日恢复连接，Pod 与 `/readyz`
的复核结果见第 2 节；报表里的时间戳以 JSON 自带字段为准。

```mermaid
flowchart LR
  subgraph done["已实测"]
    MT["多租户 / RBAC"]
    Cat["目录热生效"]
    Id["飞书 SSO"]
    Obs["调用链 + Loki"]
    Ch["飞书渠道"]
    Run["异步 run 队列"]
    CF["二次确认路径 A / B"]
    AZ["运行时鉴权 Auth Hook（MVP）"]
    SR["Skill 审核 + 租户灰度（MVP）"]
    Bud["预算预留结算（run 级）"]
    Alert["告警与看板"]
  end
  subgraph todo["仍待做"]
    A2A["A2A"]
    Eval["多任务重复实测"]
    LF["Langfuse 集群实测"]
  end
  done -.-> todo
```

---

## 2. 集群现在是什么状态（含三处临时改动，接手先看这段）

机器：本机 OrbStack（Kubernetes 1.36 + Istio 1.31.4），namespace `agent-platform`。
2026-12-13 复核：8 个工作负载 / 9 个 Pod 全部 Ready（控制面 2 副本；`log-collector`、
`loki` 无 sidecar，为 1/1），`/readyz` 返回 `ready: true`、`deerflow_agents_api: ok`。
OrbStack 重启后 `deerflow-gateway` 的 liveness/readiness 曾返回 500 并重启 4 次，
恢复后稳定在 2/2；再看到 1/2 先查这个容器的探针日志。

另外，LoadBalancer 地址 `192.168.139.2` 带 `Host: platform.example.com` 时返回空 502，
而同一网关经 `kubectl port-forward` 转发后各路径正常、Envoy 访问日志里没有对应 5xx——
失败在 OrbStack 的 LB 层（重启 ingress gateway 也没变）。但 `http://localhost/` 带同一个
`Host` **能**到控制台（200，`/auth/me` 200、`/agents` 401），所以入口本身是通的，坏的只是 VIP。
`public-url` 仍是 `http://localhost:8080`（飞书后台只登记了这个回调），换域名要两边同时改。

### 2.0 控制台部署快照

2026-12-13 已滚动更新控制台至本机构建镜像 `my-agent-platform-console:98ea493`
（前几版是 `3ee918f`、`a719098`、`b6e127d`、`studio-b944944eff`）。这一版四件事：
静态资源加 `Cache-Control: no-cache`（无构建、发版后 URL 不变，缺这个头会复用旧
`app.js`；ETag 仍在，重复访问走 304）；侧栏用户块在身份返回前保持隐藏
（HTML 带 `hidden`，`renderIdentity` 只在已登录或 dev 模式下显示），
免得把占位符 `alice/acme` 读成“旧身份”；统计栏先画三格内存数据、
Token 格显示“…”占位，`/usage` 回来再补数字，失败显示“—”；
`#stat-strip` 的 HTML 里就带四块骨架占位（`aria-busy`，`renderStats` 后替换并清除），
首屏不会先空一下。
Deployment 的变更发生在本机集群。仓库清单里本地镜像用 convenience tag
（`:latest` / `:platform` / `:local`）；`make k8s-up` 会改写成 `k8s-build`
刚打上的 `v<日期>-<sha>`。不要把未推送的本地镜像钉成 `@sha256:`，
OrbStack 重建后会 `ImagePullBackOff`。
本轮未更新控制面镜像，直接访问控制面的静态页面可能仍为旧版。

### 2.1 身份提供方是**飞书**（值在 Secret 的 `identity-provider` 里）

2026-12-13 实测：`/platform/v1/auth/login` 307 到飞书 authorize，点授权后回调，
`/auth/me` 返回 `authenticated: true`（租户 `acme`、`JaikenWong`、`owner`）。
无 Cookie 的业务请求一律 401，网格不再拒绝（`/platform/v1/auth*` 已在 console 白名单里）。

**租户映射**：首次登录会按 tenant key 建一个 `feishu-<key>` 租户；要让这个企业落到
已有租户，改 `platform_data.identity_links` 即可（表的注释就是这么设计的）。
2026-12-13 已把 `feishu|15e74974864ad75d` 指向 `acme`，重新登录后控制台能看到
`acme` 下的 6 个 Agent，`acme` 里新增了一个 `on_7ec2…` 的 owner 用户
（owner 来自 Secret 的 `admin-subjects`）。孤儿租户 `feishu-15e749…` 与它那条用户已在
2026-12-13 17:03 删除——先删 user 再删 tenant，其余 12 张带 `tenant_id` 的表对该租户都是 0 行。

```sql
update platform_data.identity_links
   set tenant_id = (select id from platform_data.tenants where slug = 'acme')
 where provider = 'feishu' and external_tenant = '15e74974864ad75d';
```

调试时临时切成 dev（浏览器会用 `X-Platform-Tenant/User` 占位身份）：

```bash
kubectl set env deploy/platform-control-plane -n agent-platform PLATFORM_IDENTITY_PROVIDER=dev
```

恢复飞书：先删掉这一项再 apply 清单（直接 apply 会因 value 与 valueFrom 并存而报错）：

```bash
kubectl set env deploy/platform-control-plane -n agent-platform PLATFORM_IDENTITY_PROVIDER-
kubectl apply -f deploy/k8s/20-control-plane.yaml
```

跳过 apply 也可以直接 `kubectl set env ... PLATFORM_IDENTITY_PROVIDER=feishu`，但那样 Deployment
里留的是字面量，下次 apply 仍会冲突。

### 2.2 有一个后台端口转发在跑（临时）

`http://127.0.0.1:18090/` → `svc/platform-console:3000`（控制台）。
`http://127.0.0.1:8080/` 也转发到同一个 Service：飞书回调地址取 Secret 里的
`public-url`（当前 `http://localhost:8080`），所以登录必须走 8080。
8080 同时被 compose 的控制面容器以 `0.0.0.0:8080` 发布，kubectl 转发绑的是
`127.0.0.1:8080`，对本机 `localhost` 优先；Pod 一被替换转发就断，`localhost:8080`
会落到 compose 那个旧控制面上（响应头 `server: uvicorn`、`/studio.js` 404），
这时候重开转发即可。

它比你想象的脆，两种断法都遇到过：

1. **绑定的 Pod 被替换就断**。`kubectl port-forward` 绑的是某一个 Pod，
   一次 console 滚动更新（例如别人改了控制台）就会 `lost connection to pod`。
2. **后台任务有时限**。不带 `timeout_ms` 起的后台命令默认 1 小时就被回收。

所以用**自动重连**的版本，而不是裸的 port-forward：

```bash
while true; do
  kubectl port-forward -n agent-platform svc/platform-console 18090:3000
  echo "[forward] exited, retrying in 2s"
  sleep 2
done
```

> 端口是 **3000**，不是 80 —— `platform-console` 这个 Service 暴露的是 3000。

### 2.3 OrbStack 的 vCPU 已改成 4，但要下次重启才生效

构建镜像 + 滚动更新同时做会把 1 核虚拟机压死（`kubectl` 报 TLS handshake timeout）。
`orb config set cpu 4` 已写入配置，**等下次 `orb stop && orb start` 生效**；当前仍是 1 核。

---

## 3. 三十秒自检

```bash
cd control-plane && ./.venv/bin/python -m pytest -q      # 期望 462 passed, 12 skipped（5 个需 Postgres，7 个需 DEERFLOW_SRC）
make k8s-image-test                                      # 含 Langfuse 清单与 Secret 保留单测，不连集群
kubectl get pods -n agent-platform                        # 期望全部 2/2 Running
kubectl port-forward -n agent-platform svc/platform-control-plane 18081:8080 &
curl -s http://127.0.0.1:18081/healthz                    # 期望 200
curl -s http://127.0.0.1:18081/readyz                     # 期望 deerflow_agents_api: ok
```

---

## 4. 代码地图（按「想改什么」找）

```
control-plane/app/
  main.py            装配：configure_logging 必须最先跑、路由注册、生命周期
  config.py          所有配置（PLATFORM_ 前缀的环境变量）
  models.py          平台自己的表，全部在 platform_data schema
  schemas.py         API 契约（extra="forbid"，改字段要同步测试）
  security.py        principal 解析 + require_permission
  middleware.py      trace id、租户上下文
  logs.py            JSON 日志格式 + contextvars（trace/tenant/agent/run）
  identity.py        租户/用户 → DeerFlow user id 的确定性映射

  deerflow/client.py 租户身份调网关（内部令牌 + owner 头 + CSRF）
  deerflow/admin.py  管理员身份调目录 API（会话 cookie）

  services/
    projection.py    平台定义 → AgentConfig + SOUL.md
    catalog.py       四本目录下发 + 读回校验（verify_*）
    knowledge.py     knowledge_scope 契约校验与投影
    runs.py          run 队列：submit / claim_next / mark_* / append_event / event_window
    conversation.py  从 run 结果抽答案（含「答案可能只是一次工具调用」那个坑）
    observability.py 从落库 span 聚合调用链与 metrics
    logs.py          Loki 查询：build_query / parse_lines / LogStore
    channels.py      渠道路由：绑定解析、事件去重、跑 run、回包
    confirmations.py 工具二次确认（路径 A / B：登记 pending、发卡片、pause→resume 命令、超时清扫、批准消费 digest）
    authz.py         运行时 tool/Skill/MCP 鉴权（check + 策略读写；Skill 调用时 covers_tenant）
    skill_review.py  Skill 审核状态机 + 租户灰度策略（决定谁能用哪个 skill）
    tracing.py       控制面 span 落库
    usage.py         token 用量快照（可 commit=False，与结算同事务）
    alerts.py        告警规则（纯函数）+ 看板：从 runs / pending_confirmations / 预算账本读事实，阈值来自 PLATFORM_ALERT_*
    budget.py        预算预留 → 结算账本（reserve / release / settle_actual / forfeit / hold / reap）
    tenants.py       slug ↔ UUID

  services/lab.py    评测租约和进度，API 在 routers/lab.py，执行进程在 scripts/harness-lab/worker.py

  routers/           每个文件一个 API 面
                     (agents / catalog / runs / traces / logs / channels / confirmations / auth / audit / quota / metrics / usage / alerts)

extensions/platform-middlewares/platform_middlewares/
  tenant_guard.py    越权守卫（注入 DeerFlow 进程）
  quota.py           在途配额检查（读 429 + reason；不可达按 fail_open，准入在控制面 services/budget.py）
  authz.py           运行时鉴权（Auth → Confirm；fail-closed；deny 不发卡）
  confirm.py         工具二次确认（路径 B：interrupt() 暂停；路径 A：拦截 + 飞书卡片 + 再开一轮）
  audit.py           工具调用回传平台

console/             无构建步骤的单页应用（app.js / index.html / styles.css）
deploy/local/        compose 用的 DeerFlow 配置 + Loki/Promtail 配置
deploy/k8s/          K8s 清单（编号即应用顺序；38-langfuse.yaml 是自托管 Langfuse）
docker-compose.langfuse.yml  本地 Langfuse 栈（profile langfuse）
deploy/istio/        网格策略（**授权白名单在这里**）
schema/              Agent 定义公开契约（与 schemas.py 有契约测试）
scripts/             构建 / 下发 / 验证脚本
```

---

## 5. 已完成 / 未完成

完整清单见 [requirements.md](requirements.md)（按 R-x.y 编号，每条带验收方式）。这里只列**没做完的**：

| 优先级 | 事项 | 现状 | 卡在哪 |
| --- | --- | --- | --- |
| 中 | 预算：模型调用层占用 | **run 级预留 → 结算已落地**（R-9.4 / R-9.5）。**Agent `token_budget` / 预留 cap 永不投影下发**；进程级 Gateway `token_budget` 仍是共享默认。单 run 可超预留 cap（按实际结算），并发靠 `reserved` 挡 | 见 [adr/0009](adr/0009-预算预留结算.md)「明确永不做」 |
| 中 | A2A（Agent 互调） | 一行代码都没有 | 产品决策：先做 Server 还是 Client、鉴权怎么做 |
| 中 | Skill 审核态与灰度 | **MVP 已落地**（R-2.9，[ADR-0011](adr/0011-skill-审核态与灰度.md)）：draft → pending → approved / rejected，批准后按租户灰度（all / 所属租户 + 名单），未批准不进部署开关与投影；owner 才有 `catalog:review`，默认禁止自审；控制台在「Skill 中心」。**未做集群实测**；灰度收窄不追溯已发布 Agent；审批人角色 / 灰度维度待拍板（见 §9） | 产品决策：审批人是谁、灰度除租户外还要不要别的维度 |
| 中 | 沙箱真隔离 | 现在是容器隔离（共享内核）。CubeSandbox 与 microsandbox 都评估过，见 [cubesandbox-deployment.md](cubesandbox-deployment.md) | 需要一台 x86_64 Linux + KVM；Apple Silicon 上只能容器隔离 |
| 中 | 飞书二次确认路径 B（同 run interrupt/resume） | **已实现（2026-12-16）；平台默认 `refuse`（路径 A），真实 Gateway E2E 7 场景通过，尚未在集群实测**：run 新增非终态 `paused`；worker 改"提交 → 轮询 → 暂停 → 恢复"；`PlatformConfirmMiddleware` 自己 `interrupt()`；超时清扫、同会话串行、预算 `hold`；Confirm/Quota 生产默认 `fail_open: false`。多副本/共享 checkpointer 验证后再考虑改回 `PLATFORM_CONFIRMATION_DEFAULT_MODE=resume` 或按 Agent 打开。设计见 [adr/0012](adr/0012-飞书确认路径B暂停恢复.md) | 多副本 Gateway resume 未验证；子 Agent 里的工具走路径 A |
| 中 | 运行时鉴权 Auth Hook（tool/Skill/MCP） | **MVP 已实现（2026-12-18）**：`authz` + `PlatformAuthMiddleware` + `/authz/check`；链位 Auth→Confirm；fail-closed；deny+allowlist；Skill 调用时灰度再检；控制台「鉴权」；`authz:read|write` + Istio。见 [adr/0013](adr/0013-tool-skill-mcp-auth-hooks.md)、R-8.13 | 租户底线 / 参数级 / MCP resource / 多规则完整 UI / 集群实测未做 |
| 低 | 告警与看板（余项） | **R-5.6 已落地**：5 条规则 + `/alerts` + `/alerts/dashboard` + 控制台「告警看板」+ `deploy/prometheus/` 规则文件，见 [alerts.md](alerts.md)。未做：控制面主动推送、按租户阈值、预算 `forfeited` 单独规则 | 见下方「待人类决策」第 4 条（Prometheus 抓取的身份） |

**路径 B 一眼图**（默认；对照 [architecture.md §7.3](architecture.md#73-工具二次确认飞书路径-a--路径-b)、需求 R-8.12）：

```mermaid
sequenceDiagram
  participant U as 飞书用户
  participant CP as control-plane
  participant W as worker
  participant MW as ConfirmMiddleware
  participant GW as 网关
  W->>GW: POST /runs（不阻塞）
  GW->>MW: 工具调用前
  MW->>CP: /confirmations/check（tool_call_id）
  CP-->>U: 交互卡片（仅原发言人）
  CP-->>MW: interrupt
  MW->>GW: interrupt() → waiting_for_input
  W->>CP: run → paused（释放 worker，预算 hold）
  U->>CP: 批准 / 拒绝（≤30s，超时由清扫写拒绝）
  CP->>CP: paused → queued（resume_command）
  W->>GW: POST /runs {command.resume}（同线程检查点）
  GW->>MW: 批准且 digest 一致 → 执行原工具；否则带原因返回
```

路径 A（`mode: refuse` / 自动退回）：本轮拒工具，点完另开一轮，对照 [architecture.md §7.3](architecture.md#73-工具二次确认飞书路径-a--路径-b)。

相关代码：`services/confirmations.py`、`routers/confirmations.py`、`platform_middlewares/confirm.py`、`channels/feishu.py`。
| 低 | 第二个渠道 / 渠道限流 | 只有飞书适配器 | 按需 |
| 低 | Helm overlay | 现在是自写清单 | 等上游 chart 稳定 |
| 低 | digest 固定清单 | 仓库镜像（Loki / Postgres / Redis 等）已钉 digest；本地构建镜像保持 tag，等推进仓库后再钉 | 本地 digest 会让 OrbStack `ImagePullBackOff` |
| 中 | Langfuse 权限复核 | 管理员已在 OrbStack 控制台看到现场模型用量。普通成员拒绝和跨租户隔离已有自动化测试 | 待用不同租户和普通成员的真实登录态复核 |

---

## 6. 六条硬约束（破了等于重写项目）

1. **零 fork**：不改 DeerFlow 源码。接入只走它已有的 API 与扩展点（`extensions.middlewares`、`/api/*`、`extensions_config.json`）。
2. **不重复实现上游能力**：检索归 DeerFlow 的 provider，运行时归 DeerFlow，平台只做控制面。
3. **密钥只存环境变量名**：目录表存 `secret_ref`，不存密钥本体。**文档、日志、提交里都不许出现密钥值。**
4. **多副本一致**：共享卷 + 共享数据库；指标从落库数据算，不靠进程内计数器。
5. **失败要可读**：越权、超限、绑定不成立都要给人看得懂的原因，不能是裸 500。
6. **新增 API 必须显式写 `require_permission(...)`**，否则默认放行。

---

## 7. 常见任务怎么做

### 加一个 API

1. `schemas.py` 定义请求/响应（注意 `extra="forbid"`）
2. `routers/*.py` 加路由，**必须**写 `require_permission("...:read|write")`，权限名同步加进 `auth/roles.py` 的矩阵
3. 业务放 `services/`，不要写在路由里
4. 补测试（`tests/test_<area>.py`，用假 session / 假 client，**不要连真库**）
5. **如果控制台会调它 → 同步加进 `deploy/istio/20-authorization-policy.yaml` 的 console 白名单**（见坑 1）

### 改数据库表

没有迁移框架。`db.init_schema()` 用 `create_all` 建**新表**；新**列**必须加到 `_apply_column_migrations()`
的幂等 ALTER 列表里。加新表后重启控制面即可（`run_events` 就是这么加的）。

### 加一个控制台视图

`console/app.js` 的视图是数据驱动的。新视图要同时加进 `scripts/console-shots.sh`（加一行 `shoot` 调用），
否则重跑时它不会被重新截图。每个视图的尺寸写在 `shoot` 里（抽屉 390×844、
评测中心 1280×650 @2x、其余 1440×920），`--only` 可以只跑一张；
移动宽度下抽屉的滑入动画不一定赶得上截图，拍出来只有列表时人工补。

### 重建并部署控制面镜像

```bash
# 只改控制面/控制台时不用重建网关，能省很多时间
VERSION="v$(date +%Y%m%d)-$(git rev-parse --short HEAD)"
docker build -f control-plane/Dockerfile \
  -t my-agent-platform-control-plane:$VERSION \
  -t my-agent-platform-control-plane:latest .
kubectl set image deploy/platform-control-plane -n agent-platform \
  control-plane=my-agent-platform-control-plane:$VERSION
kubectl rollout status deploy/platform-control-plane -n agent-platform --timeout=240s
# 验证跑的是新代码：Pod 的 imageID 要和 docker images 里的 ID 一致
```

全量（网关 / console / provisioner）用 `make k8s-build && make k8s-up`。
`k8s-build` 把版本写进 `.platform-image-version`（不入库），`k8s-up` 按这个
版本 tag 下发本地镜像；缺镜像会直接报 `missing local image …; run make k8s-build`。
同一天同一 commit 再构建时 tag 不变，若要强制滚动可设
`PLATFORM_IMAGE_VERSION=v<日期>-<sha>-rebuild` 后再 build / up。

### 验证一次真实运行

```bash
# dev 身份模式，或飞书登录拿 Cookie
curl -X POST http://127.0.0.1:18081/platform/v1/agents/channel-agent/runs \
  -H 'Content-Type: application/json' \
  -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice' \
  -d '{"message":"用一句话回答：1+1 等于几？"}'

# 取 run_id 后读事件流（水位续拉的完整验证见 runbook §15.6）
curl -s -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice' \
  'http://127.0.0.1:18081/platform/v1/agents/channel-agent/runs/<run_id>/events?after=0'
```

---

## 8. 已经踩过的坑（按触发频率排）

1. **新接口进控制台，Istio 白名单要同步加。** 症状：某个视图 `RBAC: access denied` 而旁边的正常。
   判据：**`RBAC: access denied` 是网格在说话，401/404 才是应用在说话。** 策略改动要十几秒才传播到 sidecar。
2. **节点日志外面还有一层 runtime 外壳。** K8s 采集器必须先用 `- docker: {}` 拆壳再 JSON 解析，
   否则 Loki 里存的是外壳、结构化标签取不到（Compose 那条走 Docker SD，不需要拆）。
3. **机器休眠后老 Pod 连不上库。** 判据：新 Pod 连库正常、老的不行 ⇒ 删 Pod 重建，不是数据库坏了。
4. **1 vCPU 上同时构建 + 滚动更新会把 OrbStack 拖死**（TLS handshake timeout）。分开做。
5. **`kubectl set env` 之后直接 apply 清单会失败**（`value` 与 `valueFrom` 并存）。先 `set env NAME-` 删掉那项再 apply。
6. **Istio 的 `paths` 是精确匹配，除非以 `*` 结尾。** 写 `/platform/v1/catalog` 会挡掉 `/catalog/models`。
7. **控制面就绪探针不能用 `/readyz`**（它会探网关，而网关又等控制面写 extensions 文档 → 互等）。用 `/healthz`。
8. **kubelet 探针会被 AuthorizationPolicy 拦**，三个 Deployment 都加了 `sidecar.istio.io/rewriteAppHTTPProbers: "true"`。
9. **二次确认与在途配额：生产默认 fail-closed。** Auth / Confirm / Quota 中间件在
   `deploy/k8s/10-config.yaml`、`deploy/local/config.yaml` 均为 `fail_open: false`：控制面不可达或
   超时/5xx 时**拒绝**工具 / 模型调用。控制面发卡片的上限 `PLATFORM_CONFIRMATION_CARD_TIMEOUT_SECONDS`
   （默认 3s）仍须小于中间件 5s 超时，别调大；发卡片失败（渠道没配 / 超时 / 飞书拒绝）仍直接
   `deny`（`send_failed` + `card_error`）。若要抖动容忍，显式把某一层的 `fail_open` 改回 `true`。
   改 `confirmation` 走 `PUT /agents/{name}/confirmation`（需 `confirmations:write`），保存即生效。

9b. **二次确认路径 B 的坑（2026-12-16，未在集群实测；平台默认已是路径 A / `refuse`）。**
   (a) 迁移是 `db._apply_column_migrations` 里幂等的 `ADD COLUMN IF NOT EXISTS`，没有 Alembic；`runs.status` 是 `String(16)`，`paused` 放得下。
   (b) 暂停中的 run 没有租约，`reap_expired` 不会动它；只有 `confirmations.sweep`（每个 worker 每 5s）会处理超时与超过
   `PLATFORM_CONFIRMATION_PAUSE_MAX_SECONDS`（900s）的暂停。看到一直 `paused` 先查 worker 有没有在跑、`GET /confirmations` 里该 run 的行。
   (c) 同一会话里 run 暂停时，新消息会带 `after_run_id` 排在它后面（上游不会拦同线程的新 run，会悄悄丢掉暂停），所以"点之前再发一句话"会等到点完才处理。
   (d) 中间件版本必须与控制面配套：旧中间件不带 `capabilities`，控制面会自动按路径 A 处理，不会出错，只是没有暂停。
   (e) 真实 Gateway E2E（`make gateway-confirm-e2e DEERFLOW_SRC=<上游 checkout>`）借用上游 `tests/test_hitl_approval_api.py` 的夹具，
   升级上游版本后先跑它：夹具改名或 interrupt 契约变了会在这里先红。上游 checkout 里先 `uv sync`。若网关报找不到 `platform_middlewares`，从本仓库根目录用 `PYTHONPATH="$PWD/extensions/platform-middlewares" make gateway-confirm-e2e DEERFLOW_SRC=/path/to/deer-flow`。
   (f) 多副本 Gateway 的 resume 没验证过：恢复请求必须到达能读到该线程检查点的 Gateway——**验证通过后再考虑把默认改回 `resume`**。
   (g) 按 Agent 打开路径 B：设 `confirmation.mode: resume`；全局打开：`PLATFORM_CONFIRMATION_DEFAULT_MODE=resume`。

10. **预算账本上线（2026-12-16 的改动，尚未在集群上实测）**：新表 `budget_reservations` 由控制面启动时 `create_all` 建出，不需要手动迁移；
   升级前已排队的 run 没有预留，结算时按「无预留」走旧路径（只记用量快照），不会报错。
   额度判定现在以 `reserved` 扣减，**突发多个 run 会被 429 拒绝**——先看 `GET /platform/v1/usage` 的 `charged` / `reserved` 与
   `GET /platform/v1/usage/reservations` 里每笔的 `outcome` / `reason`，别直接调大 `PLATFORM_DAILY_TOKEN_QUOTA`。
   `PLATFORM_DAILY_TOKEN_QUOTA=0` 关闭整套账本（不预留、不结算、不拒绝）。

10. **告警看板的几个口径**（2026-12-16，尚未在集群上实测）：规则与默认阈值见 [alerts.md](alerts.md)，全部从落库行实时算，无新表、无迁移。
   `/platform/v1/alerts*` 已进 Istio console 白名单；若只有「告警看板」报 `RBAC: access denied`，是策略没 apply（传播要十几秒）。
   `PLATFORM_ALERT_*` 的警告阈值大于严重阈值会让控制面**启动失败**（有意为之）。样本不足时规则是 `no_data` 而不是 `ok`。
   `/metrics` 现在每次抓取多做约 7~11 条查询（告警评估），租户多、抓取密时留意控制面库负载。
   非 dev 抓取：设 Secret `metrics-token` → `PLATFORM_METRICS_TOKEN`，请求带
   `Authorization: Bearer …` + `X-Platform-Tenant`；网格里用 SA `platform-metrics-scraper`。

11. **提交审核会把「登记前就在线」的 skill 关掉。** 部署自带、没有 `skill_catalog` 行的 skill 默认在线；
   第一次 `submit` 会建行并把部署开关推成 off，直到 owner 批准并重新启用（R-2.9）。
   上线前已有的行被迁移成 `approved` + 灰度 `all`，不受影响。灰度收窄不追溯已发布 Agent，要重新发布。

12. **本地镜像不要钉 digest。** `fbd851e` 曾把 `k8s-pin-digests.py --write` 的结果写进清单，
   本地镜像只有 config digest、没有 RepoDigest。OrbStack 重建后 kubelet 按 digest 去拉，
   四个本地工作负载 `ImagePullBackOff`。验收时靠 `kubectl set image` 改回
   `v20261219-ddf8493` 才起来。现在清单恢复 tag，`make k8s-up` 改写成刚构建的版本 tag；
   仓库镜像的 digest 钉扎不动。`scripts/k8s-pin-digests.py --write` 也不会再钉未推送的本地镜像。

13. **Loki 的 RWO 卷不能走默认 RollingUpdate。** `loki-data` 是 `ReadWriteOnce`。
   默认滚动会先起新 Pod，旧 Pod 还占着卷，新进程卡在
   `init compactor: failed to init delete store: timeout`，
   `make k8s-up` 等 Loki Ready 超时后以 2 退出。清单已声明
   `strategy: Recreate`；`k8s-up.sh` 改为 `kubectl rollout status deployment/loki`。
   清单未声明 strategy 时，`kubectl apply` 会保留集群上已有的手工 Recreate，
   所以仓库清单必须自己写上 Recreate。

14. **`make k8s-up` 不得把未设置的 Secret 键写成空。** `scripts/k8s-secrets.sh`
   曾用 `${PLATFORM_LOKI_URL:-}` / `${PLATFORM_METRICS_TOKEN:-}` 整份重写
   `platform-secrets`。`.env` 通常没有这两项，官方 `k8s-up` 就会把 Secret 的
   `loki-url`、`metrics-token` 覆盖成空：Loki Pod 仍 Ready，控制台日志页却报
   `PLATFORM_LOKI_URL is empty`。现在未设置或空的环境变量会保留集群里已有的值；
   `loki-url` 在环境和现场都为空时，落到集群内 Loki Service。要改这两项，在
   `.env` 或进程环境里给出非空值再跑 `k8s-secrets.sh`。其它可选键（模型凭据、
   飞书、`public-url` 等）同样不会被空环境变量抹掉。

15. **Langfuse 密钥空环境变量不能覆盖现场 Secret。** `k8s-secrets.sh` 对
    `langfuse-public-key` / `langfuse-secret-key` 以及 `langfuse-secrets` 里的键：
    环境变量非空才覆盖，未设置或空则保留现场值；两边都空才生成。
    Gateway 清单把 `LANGFUSE_TRACING` 设为 `true`，key 缺失时 DeerFlow 会拒绝启动。
    Langfuse Pod 不注入 sidecar，和 Loki 一样。UI 用
    `kubectl port-forward -n agent-platform svc/langfuse-web 13000:3000`，
    不要嵌进控制台。ClickHouse / Postgres / MinIO 的 RWO 卷走 Recreate。
    web / worker 必须设 `HOSTNAME=0.0.0.0`：Kubernetes 会把 `HOSTNAME`
    写成 Pod 名，进程只绑那个名字，kubelet 探 Pod IP 会 connection refused。

16. **飞书映射出的 DeerFlow `user_id` 不能超过 64。** 上游 `threads_meta.user_id`
    是 `VARCHAR(64)`。飞书登录用租户 UUID + union_id，旧映射会长到 90 以上，
    控制台对话 `POST /api/threads` 返回 500。平台现在把超长 id 收成
    `{namespace}-{sha256}`；不超过 64 的旧短 id 不动。登录和会话解析会刷新
    `users.deerflow_user_id`。超长旧 id 写不进 DeerFlow，没有上游线程要搬。
    控制台同步对话还要走发布者的 DeerFlow 身份，和排队 run 一样，否则
    飞书用户会在自己的桶里找不到别人发布的 Agent。

更多（认证、CSRF、渠道验签、schema 冲突等）见 [local-runbook.md](local-runbook.md) 第 7 / 9.7 / 11 / 13 节。

---

## 9. 待人类决策的几件事（别自己定）

1. **预算相关剩余待拍板点**（预留→结算本身已做；在途 `fail_open` 生产默认已改为 `false`，见 ADR-0009）：
   ① ~~网关中间件 `fail_open`~~ **已拍板 fail-closed（2026-12-18 生产默认策略包）**。
   ② 派发后失败 / 超时：用量能读就按实际结算（回补差额），读不到才扣满——要不要改成一律扣满（星图口径）或一律返还？
   ③ 单 run 预留额 `PLATFORM_RUN_TOKEN_RESERVE` 默认 10 万 token（日额度默认 1000 万），按真实 run 体量调。
2. **沙箱用哪个？** 容器隔离（现在）够用就到此为止；要硬件隔离必须有一台 x86_64 Linux。
3. **A2A 的产品形态**：先做 Server 还是 Client、鉴权怎么做。
4. **告警的出口与频率**（R-5.6 已落地，见 [alerts.md](alerts.md)）：
   ① ~~Prometheus 机器令牌~~ **已落地**：`PLATFORM_METRICS_TOKEN` / Secret `metrics-token` + SA `platform-metrics-scraper`。
   ② 默认阈值（窗口 1 小时、失败率 20%/50%、interrupted ≥1/≥3、确认超时 30%/60%、卡片发送失败 ≥1/≥5、预算 80%/100%）是按现有流量估的，上线后按真实量调；
   ③ 要不要让控制面自己往飞书推送告警（现在只靠 Alertmanager）。
5. **Skill 审核的产品形态**（已按最小默认实现，见 [ADR-0011](adr/0011-skill-审核态与灰度.md) 的「待定点」）：
   审批人现在是租户内「另一位 owner」，是否该上收到平台运维角色；灰度现在只有租户一个维度；
   单 owner 租户要不要放开自审（`PLATFORM_SKILL_REVIEW_ALLOW_SELF_APPROVAL`）；
   未登记的部署自带 skill 是否强制纳入审核；要不要审批通知；skill 内容变更要不要重新送审。
6. **Path B 何时改回平台默认 `resume`**：等集群多副本 Gateway / 共享 checkpointer 验证通过（当前默认 `refuse`）。

## 10. 文档地图

| 想知道 | 看 |
| --- | --- |
| 功能做到没有、怎么验收 | [requirements.md](requirements.md)（含能力状态图与 R-8.12 确认流） |
| 为什么这么设计 | [architecture.md](architecture.md)（Mermaid 拓扑/链路；图文版 [architecture.html](architecture.html)） |
| 飞书工具二次确认（路径 A / B） | [architecture.md §7.3](architecture.md#73-工具二次确认飞书路径-a--路径-b) + [adr/0012](adr/0012-飞书确认路径B暂停恢复.md) + 上文 §5 一眼图 |
| 运行时鉴权 Auth Hook | [architecture.md §7.4](architecture.md#74-运行时鉴权tool--skill--mcp-auth-hook) + [adr/0013](adr/0013-tool-skill-mcp-auth-hooks.md) |
| 和 DeerFlow 的接口事实与限制 | [deerflow-integration.md](deerflow-integration.md) |
| 怎么跑、怎么验、踩过什么坑 | [local-runbook.md](local-runbook.md) |
| 自托管 Langfuse 怎么起来 | [architecture.md §10.0](architecture.md#100-langfusellm-观测)、[local-runbook.md](local-runbook.md) |
| 控制台每页干什么 | [console.md](console.md)（真实截图在 `docs/screenshots/`） |
| 告警规则、阈值、Prometheus 对接 | [alerts.md](alerts.md) |
| 做到哪一步、接下来做什么 | [roadmap.md](roadmap.md) |
| 单个决策的理由 | [adr/](adr/) |
| 沙箱替换的评估结论 | [cubesandbox-deployment.md](cubesandbox-deployment.md) |

**维护约定**：加了功能改 `requirements.md` + `architecture.md`；踩了新坑写进 `local-runbook.md`；
做了不可逆决策新增 ADR。**文档里过期的数字比没有更糟**——至少把计数改掉。

---

## 11. 交接检查清单

- [ ] `pytest -q` 462 passed, 12 skipped
- [ ] `make k8s-image-test` 通过
- [ ] `kubectl get pods -n agent-platform` 全部 Ready（`log-collector`、`loki` 无 sidecar，为 1/1；其余 2/2）
- [ ] `/readyz` 返回 `deerflow_agents_api: ok`
- [ ] 确认 `PLATFORM_IDENTITY_PROVIDER` 是你要的模式（**当前是 dev，要改回 feishu**）
- [ ] `git status` 干净，`origin/main` 与本地一致（本文件对应的代码基线是 `61a06c2`）
