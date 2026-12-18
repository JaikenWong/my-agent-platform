# my-agent-platform 文档地图

多租户 Agent 平台：**包裹原生 DeerFlow 2.0，零 fork**。
平台做控制面（租户、目录、身份、配额、审计），执行面一行上游代码都没改。

## 按问题找文档

| 你想知道 | 看这篇 |
| --- | --- |
| **整体长什么样** | [architecture.html](architecture.html)（图文版，浏览器直接打开） |
| **告警规则、默认阈值、怎么对接 Prometheus** | [alerts.md](alerts.md) |
| **要做哪些功能、做到没有** | [requirements.md](requirements.md)（含能力状态图） |
| **为什么这么设计** | [architecture.md](architecture.md)（含 Mermaid 拓扑 / 链路 / 二次确认） |
| **飞书工具二次确认** | [architecture.md §7.3](architecture.md#73-工具二次确认飞书路径-a-mvp) · [handover.md §5](handover.md) |
| **平台和 DeerFlow 的接口细节、运行时限制** | [deerflow-integration.md](deerflow-integration.md) |
| **怎么跑起来、怎么验证、踩过哪些坑** | [local-runbook.md](local-runbook.md) |
| **控制台长什么样、每个视图干什么** | [console.md](console.md)（带真实界面截图） |
| **和星图平台对照后，本平台还差什么** | [design-review-vs-xingtu.md](design-review-vs-xingtu.md) |
| **怎样比较 Harness 和 Sandbox** | [harness-lab.md](harness-lab.md) |
| **做到哪一步了、接下来做什么** | [roadmap.md](roadmap.md) |
| **接手这个仓库（含当前运行状态与临时改动）** | [handover.md](handover.md) |
| **某个决策为什么这么定** | [adr/](adr/) |
| **Agent 定义的字段契约** | [schema/agent-definition.v1.json](../schema/agent-definition.v1.json) |

## 十分钟上手

```bash
# 0) 准备上游镜像（仓库里没有发布镜像）
cd /tmp && git clone --depth 1 https://github.com/bytedance/deer-flow.git
cd deer-flow && docker build --build-arg UV_EXTRAS=postgres \
  --build-arg UV_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
  -f backend/Dockerfile -t deerflow-backend:local .

# 1) 填 .env（模型厂商密钥 + 平台与网关的共享密钥）
cp .env.example .env && vi .env

# 2) 起栈
make up && make smoke

# 3) 打开控制台
open http://localhost:8080/
```

集群版（K8s + Istio）见 [local-runbook.md](local-runbook.md) 第 9 节：

```bash
make k8s-istio     # 装 Istio 控制面
make k8s-build     # 构建镜像
make k8s-up        # 下发清单
make k8s-verify    # 验 mTLS 与跨服务鉴权
```

## 代码地图

```
control-plane/          平台控制面（FastAPI）
  app/auth/             身份提供方适配器（dev / feishu / oidc）与会话
  app/channels/         渠道适配层（base + feishu）—— 只做验真与回包
  app/routers/          agents / catalog / traces / metrics / auth / channels ...
  app/services/         projection（定义->AgentConfig）/ catalog（下发）/ knowledge / observability / channels
  app/models.py         平台自己的表（platform_data schema）
extensions/platform-middlewares/   注入进 DeerFlow 进程的租户中间件
console/                控制台（无构建步骤的单页应用）
deploy/k8s/             K8s 清单     deploy/istio/  网格策略
deploy/local/           本地 compose 的 DeerFlow 配置
schema/                 Agent 定义的公开契约
docs/                   就是你现在看的这些
scripts/                构建 / 下发 / 验证脚本
```

## 文档维护约定

| 什么时候改 | 改哪里 |
| --- | --- |
| 加了一个功能 / 改了接口 | [requirements.md](requirements.md) 的能力清单 + [architecture.md](architecture.md) 对应章节 |
| 改了拓扑或主链路 | [architecture.md](architecture.md)（同步 Mermaid）+ [architecture.html](architecture.html) |
| 改了飞书确认 / 渠道主路径 | [architecture.md](architecture.md) §7.2–7.3 + [requirements.md](requirements.md) R-8.* + [handover.md](handover.md) |
| 发现了 DeerFlow 的新事实 | [deerflow-integration.md](deerflow-integration.md)（带源码路径） |
| 做了不可逆的决策 | 新增一个 [ADR](adr/) |
| 跑通了新东西 / 踩了新坑 | [local-runbook.md](local-runbook.md) |
| 阶段状态变了 | [roadmap.md](roadmap.md) |

## 已验证的基线（2026-12）

- 集群：OrbStack Kubernetes 1.36 + Istio 1.31.4，8 个工作负载 / 9 个 Pod（控制面 2 副本；
  `log-collector`、`loki` 无 sidecar，为 1/1）全部 Ready（2026-12-13 复核）
- mTLS：STRICT 生效，网格外明文被重置
- 鉴权矩阵：网关只认 control-plane 身份，控制面只认 console 与网关，其余 403 RBAC
- 知识库：登记 -> 按名字绑定 -> 发布 -> 网关侧确实是 `knowledge_scope`
- 身份：飞书 SSO 整条链路（登录 -> 回调 -> 会话 -> 带 Cookie 调业务 API）实测通过
- 渠道：飞书事件 -> 平台验签 -> 绑定路由 -> DeerFlow 真实运行 -> 回包，全程实测；
  无签名/错签名 401、重复事件不重复回包、未绑定给提示
- 二次确认：路径 A（`confirmation` + `PlatformConfirmMiddleware` + 飞书卡片 + digest 锁定另开一轮，后备）与
  路径 B（同一个 run 暂停 / 恢复，默认，[ADR-0012](adr/0012-飞书确认路径B暂停恢复.md)）已实现，控制台可编辑；集群实测未做
- 运行时鉴权：`authz` + `PlatformAuthMiddleware`（Auth→Confirm，fail-closed，deny+allowlist，Skill 调用时灰度再检，[ADR-0013](adr/0013-tool-skill-mcp-auth-hooks.md) / R-8.13）MVP 已实现，控制台「鉴权」可编辑
- 灰度：canary 切流 100-0 / 90-10 / 0-100 / 回滚四档实测
- 执行面：run 的时限与 CRUD 分开（30s / 600s），长任务不再"平台先放弃、网关继续烧"
- 发布物：镜像带不可变版本 tag；digest 固定机制就绪（实测：未推送的本地镜像用 digest 会 ImagePullBackOff）
- 对照评审：与星图平台的 12 条不变量逐条对照，6 条已符合、3 条有差距、3 条不适用
- 执行面：run 走队列（`FOR UPDATE SKIP LOCKED` + 租约），排队中的 run 扛得住平台停机
- 控制台：九个视图，其中六个有真实截图，见 [console.md](console.md)
- 日志：一行一个 JSON 对象进 Loki（Compose 与 K8s 两套采集拓扑），`GET /logs` 按租户过滤；
  集群实测 `{service="platform-control-plane"}` 命中且带 level / logger 标签
- 执行面：`run_events` 按 run 连续编号，`GET /runs/{id}/events?after=<seq>` 按水位续拉；
  集群实测 seq 1→2→3、`after=1` 得 [2,3]、`limit=1` 逐页翻完
- 目录生效：`GET /catalog/verify` 读回三个目录比对，集群实测「干净→注入不一致→`enabled_mismatch`→还原」
- 单测：控制面 376 个（另有 4 个需要 Postgres 的并发用例，设 `PLATFORM_TEST_DATABASE_URL` 后跑，合计 380）；中间件 13 个
