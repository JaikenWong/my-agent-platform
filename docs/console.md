# 控制台说明

> 控制台是平台的控制面入口：没有构建步骤的单页应用，由控制面托管。
> 浏览器只跟**控制台**说话，控制台再以**控制面自己的身份**调平台 API——
> 控制面本身不对外暴露（见 [architecture.md 第 9 节](architecture.md)）。

工作室、对话抽屉和评测中心截图来自改版后的本机验证。其他视图截图保留旧版操作示例。
`./scripts/console-shots.sh` 在本地栈可用时能重跑：每个视图按自己的尺寸出图
（Agent 抽屉 390×844、评测中心 1280×650 @2x = 2560×1300、其余 1440×920），
`--only a,b` 只跑点名的视图，`--open NAME` 指定抽屉里要开的 Agent（缺省开第一张卡）。
抽屉那张在 390 宽度下点击未必能等到抽屉滑入，拍出来可能只有列表，需要时人工补一张。

## 评测中心

侧栏「评测中心」默认展示[本机四任务实测](../console/lab-local.json)，可切换至[DeepSeek 实测](../console/lab-model.json)。在「模型实测」选择任务和指标，可看各组合通过数、中位数及逐次记录。总耗时包含进程和框架冷启动，模型请求列只统计模型接口的往返时间。

「配置评测」可选择框架、工具环境、任务和次数。租户有在线评测进程时，owner 和 admin 直接点击「开始回放」。没有连接时，可以展开「本机命令与报告导入」，复制命令在本机执行后导入 JSON。默认离线回放。已开通租户本机模型时可选 GPT-OSS 20B 实测。DeepSeek 仅生成本机命令，密钥只在终端设置。同任务对比按环境和轮次展示回答、调用顺序、首字延迟、用量、环境启动与费用来源。

「任务记录」展示本租户最近 30 个任务。刷新 `/#lab/jobs` 仍可跟踪进度。点击「查看」后，在右上角选择同一用例的另一条记录为基线。系统只展示双方都有的组合，列出构建标识、通过数和通过样本总耗时中位数。取消后已保存的结果仍可下载。

![任务记录](screenshots/console-lab-jobs.png)

![模型实测](screenshots/console-lab-model.png)

另外两个标签读取[离线快照](../console/lab-results.json)。在 Sandbox 对比中切换新建和复用耗时，在 Harness 对比中查看各项通过数。导入 JSON 只改变当前页面内存，刷新后恢复内置结果。详见[复跑方法](harness-lab.md)。
工作室支持按发布状态筛选、搜索模型或名称、排序、卡片与列表切换。其余资源页的旧版截图仅作操作参考。

![评测中心](screenshots/console-lab.png)

## 1. 工作室：Agent 的定义与发布

![工作室](screenshots/console-agents.png)

| 区域 | 说明 |
| --- | --- |
| 顶部汇总条 | Agent 总数、已发布数、本租户 token、可用模型数 |
| 卡片列表 | 每个 Agent 的名字、模型、状态（`PUBLISHED` / `DRAFT` / `ARCHIVED`）与最后修改时间 |
| 右上「创建 Agent」 | 走四步向导：选框架和模型 → 写提示词 → 挂能力 → 确认，确认后直接发布 |

默认框架为 DeerFlow。管理员启用[独立执行进程](native-runtime.md)后，创建向导还会提供 DSH 或 Pi。独立框架只展示该租户允许的模型及只读工具环境，对话后显示模型和工具实际调用次数。

下图展示 DeerFlow 的 Agent 抽屉。

![Agent 抽屉](screenshots/console-agent-drawer.png)

抽屉里的「二次确认」按钮打开策略编辑弹窗：启用开关、工具名（精确）、工具名前缀（开头匹配）、等待点击秒数（5–300）、卡片文案，
字段在浏览器里先校验、服务端再校验一次；弹窗下方是这个 Agent 最近的确认记录（含「卡片未送达」及原因）。
保存即生效、不需要重新发布；写权限是 owner / admin，member 只读。

新建 Agent 可分别设置中文展示名和内部标识。DeerFlow 的 MCP、Skill 各有「继承部署默认」开关。新建时默认关闭继承，空列表表示禁用。编辑已有 Agent 时保留原先的继承状态，清空显式选择后不会变成全量授权。「对比框架」使用合成任务，不读取 Agent 的会话或提示词。

抽屉里能看到**这个 Agent 实际生效的东西**：模型、描述、MCP/Skill 白名单、系统提示词，
以及「生效的绑定」（白名单 + 部署层启用状态）。这里看到的不是用户填的原始表单，
而是**投影之后**的样子——发布失败或绑定不成立时，差异一眼可见。
抽屉底部可以直接对话（走同步接口），也可以「编辑绑定」或「归档」。

接口：`GET /platform/v1/agents`、`POST /platform/v1/agents`、`PUT /platform/v1/agents/{name}`、
`POST /platform/v1/agents/{name}/publish`、`POST /platform/v1/agents/{name}/chat`。

## 2. 渠道：外部 IM 的会话绑到 Agent

![渠道](screenshots/console-channels.png)

渠道页分三块：

1. **渠道卡片**：飞书机器人的状态、**回调地址**（要登记到飞书后台的那个）、app id（打码）。
2. **会话绑定**：一个会话（`oc_xxx`）由哪个 Agent 回答、限不限定某个人（`全员` 或某个 union id）、
   对应的 DeerFlow thread、上次活动时间。开关可以停用，删除即解绑。
3. **已发现的会话**：机器人收到过消息但还没绑的会话。点「绑定」直接接一个 Agent——
   **不用去飞书里翻 chat id**。

绑定决定了归属：一个会话只属于一个租户，绑定里记「渠道 / 会话 / 外部用户 / Agent / 线程」。
消息本身不决定归属。

接口：`GET /platform/v1/channels`、`GET /platform/v1/channels/bindings`、
`POST /platform/v1/channels/bindings`、`PATCH|DELETE /platform/v1/channels/bindings/{id}`、
`GET /platform/v1/channels/chats`。

## 3. 可观测性：调用链、日志与指标

租户所有者和管理员点击「可观测性」默认进入 [Langfuse · 模型与工具](http://localhost:8080/#traces/langfuse)，普通成员默认进入平台调用链。Langfuse 可切换模型与工具摘要和完整调用树。Token 汇总只计 generation，避免父节点重复计算。默认匹配最近 30 条运行中的最多 8 个会话，每个会话查询前 100 条观测。详情最多取 6 条追踪，每条最多查询 100 个节点。数据缺失时先检查[部署接线](local-runbook.md)。

Langfuse 列表、详情和平台调用链使用工作室当前的 Agent 展示名。悬停在名称上可查看内部标识。未配置展示名或找不到对应 Agent 时，显示记录中的内部标识。平台调用链支持按展示名和内部标识搜索。

### 3.1 平台调用链

直接打开 `/#traces/platform`。在所选时间范围内加载最近 500 条调用，搜索、筛选、排序与汇总均以已加载的调用为准。每页显示 20 行。

- **请求明细**显示请求方法、操作名、路径或 Agent、结果、节点数、耗时和时间。点击表头按时间或耗时排序。按接口、Agent 运行、含运行事件、状态过滤，或搜索路径、Agent、状态码、Trace ID。
- **按操作汇总**按请求方法与完整路径合并接口调用，按 Agent 内部标识合并运行，同名 Agent 分别统计。显示调用次数、失败次数、P95 耗时与最后调用时间。点击一行查看它的明细，点击「清除操作筛选」返回全部明细。
- 点击明细行可复制完整 Trace ID。多节点调用展开瀑布图与运行事件。DeerFlow 运行行上的「Langfuse」可查找匹配的模型调用。DSH、Pi 的私有运行可按模型、框架或工具环境搜索，展开查看模型及工具步骤、Token、耗时和 API 费用来源。失败数按调用计数，同一条调用含多个失败节点也只计一次，未知状态单独显示。

### 3.2 日志

- **独立通道**：日志存 Loki，调用链存 Postgres，**两通道完全独立**，一方挂了不影响另一方。
- **筛选**：按服务（control-plane / gateway）、级别、关键词、trace_id、时间窗。
- **关联**：在平台调用链展开一行复制 Trace ID，或用日志里的 Trace ID 搜索平台调用链。
- **租户隔离**：查询自动带上当前租户标签，跨租户不可见。

指标全部从落库的 span 与用量算出来，不依赖进程内计数器——多副本口径一致，重启不丢。
`GET /platform/v1/metrics` 给的是 Prometheus 文本格式。

### 3.3 告警看板（R-5.6）

![告警看板](screenshots/console-alerts.png)

- **规则卡片**：预算接近/耗尽、run 失败率、飞书确认超时率、确认卡片发送失败、租约过期 interrupted；
  每张卡给出当前值、警告/严重阈值、可读说明，触发时附最近几条原因（失败 run 的 error、卡片的发送错误）。
- **看板**：触发中的告警数、窗口内已结束 run 与失败率、在途 run、预算占用；run 结果按时间的堆叠柱图；
  失败最多的 Agent；预算与确认分布。
- **侧栏红点**：触发中的规则数，红色表示有严重项；打开页面时每 30 秒刷新。
- 规则、阈值与配置见 [alerts.md](alerts.md)。

## 4. 知识库：租户可绑的知识库目录

![知识库](screenshots/console-knowledge.png)

平台登记**名字 ↔ provider 的 dataset id**，Agent 按名字绑定；
检索由 DeerFlow 侧的 provider 完成，平台不重复实现 RAG 链路。
新建知识库只要填名字与 dataset id。

## 5. 模型 / MCP / Skill 中心

![模型](screenshots/console-models.png)

- **模型**：平台的模型目录（平台级 + 租户 BYOK），改完同步即在 DeerFlow 生效，不用重启网关。
- **MCP 中心**：server 的注册、启用状态与凭据引用（只存环境变量名）。
- **Skill 中心**：部署内技能的审核状态（草稿 / 待审 / 已批准 / 已拒绝）、灰度范围、启用开关与审核记录；提交审核、批准（owner，可选灰度）、拒绝/撤销（必填原因）、调整灰度都在卡片上。未批准的 skill 在 Agent 向导与绑定编辑器里不可选，并显示原因。

这三页调的是同一套「目录 + 下发」接口：平台目录是部署的**唯一真源**，
下发时走全量并集，Agent 侧再用白名单收窄。

## 6. 权限

控制台**只是显示授权结果**，判定一律在服务端：

| 角色 | Agent | 目录 | 知识库 | 渠道 | 调用链 | 审计 |
| --- | --- | --- | --- | --- | --- | --- |
| `owner` | 全部 | 全部 | 全部 | 全部 | 读 | 读 |
| `admin` | 全部 | 全部 | 全部 | 全部 | 读 | 读 |
| `member` | 读/写/发布 | 只读 | 只读 | 只读 | 读 | — |

角色来自身份提供方（飞书 / OIDC 的 claim）或管理员名单，客户端不能自称。
拒绝的样子：`403 {"detail":"the role 'member' is not allowed to catalog:write"}`。

## 7. 截图怎么来的（怎么重跑）

```bash
./scripts/console-shots.sh
```

脚本会起一个**一次性控制面容器**（开发身份模式，免登录），把控制台目录的临时副本
挂进去——截图用的临时页面只进副本，**不进产品**——然后用无头 Chrome 逐个视图截图，
最后清理容器。改完控制台界面后重跑一次，七个视图各自按自己的尺寸刷新
（抽屉 390×844、评测中心 2560×1300、其余 1440×920）；只想刷一张就加 `--only`。

截图落在 `docs/screenshots/`：

| 文件 | 视图 |
| --- | --- |
| `console-agents.png` | 工作室 |
| `console-lab.png` | Harness 与 Sandbox 评测中心 |
| `console-agent-drawer.png` | Agent 抽屉（生效的绑定 + 对话） |
| `console-channels.png` | 渠道 |
| `console-traces.png` | 可观测性（调用链） |
| `console-knowledge.png` | 知识库 |
| `console-models.png` | 模型 |
