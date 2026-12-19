# 多 Harness 对照测试

我们要回答两个问题。给定相同输入，框架能否正确组织会话并交付工具结果？换成真实模型后，哪个框架能以可接受的成本完成业务任务？已用固定回复检查会话行为，并完成 DeepSeek 单任务实测与本机 GPT-OSS 四任务重复实测。样本量还不足以判断业务质量和成本。

## 从控制台启动回放

在已运行控制面并登录过的租户中使用。升级控制面时会创建 `platform_data.lab_runners` 和 `platform_data.lab_jobs` 两张表。部署到网格时同步更新控制台、控制面和 `deploy/istio/20-authorization-policy.yaml`。评测进程单独运行，不需要给控制面容器 Docker 访问权。

在可信评测机上使用本仓库和控制面的 Python 3.12 环境，预先配置与控制面指向同一个数据库的 `PLATFORM_DATABASE_URL`。在项目根目录执行下列命令，将 acme 换成已有租户的 slug。进程需要读取租户表并读写两张评测表。只给可信运维人员管理，租户参数仅限定任务调度范围，数据库权限由部署侧配置。

```bash
control-plane/.venv/bin/python scripts/harness-lab/worker.py --tenant acme
```

- 可重复传入 `--only` 和 `--sandbox` 缩小可用范围。例如仅运行 Pi 与 Docker 时，加上 `--only pi --sandbox docker`。启动时检查入口文件、镜像和 Seatbelt 是否可用。运行期间依赖变化需要重启进程。框架或沙箱启动失败会记录失败，不会自动改用别的环境。
- 在「评测中心 → 配置评测」勾选已提供的框架与环境，选择一个任务，每组重复 1–3 次。点击「开始回放」后进入 `/#lab/jobs`。最多 27 组，默认使用固定回复。启用下方的本机模型后也可选择 GPT-OSS 20B 实测，API 不接受 `live`、模型密钥、任意命令或业务数据。
- owner 和 admin 可发起或取消，本租户 member 可查看和下载。每个租户只允许一个在线进程和一个在途任务。提交成功返回 202，同租户冲突或目标不支持返回 409，进程离线返回 503，跨租户查询返回 404。
- 评测机空闲时每 2 秒轮询，单组运行期间每 5 秒续租。租约有效期 45 秒。每完成一组即提交到数据库。取消后不会调度剩余组合，当前组合可以结束，但结果不会再写入。断线超时后任务标为中断，下次注册不重放。
- 任务列表展示最近 30 条，数据库暂不自动删除旧记录。点击「查看」选择同模型同用例的另一条记录进行对比。下载的 schema 2 JSON 可重新导入。样本不足时避免按百分比排名。

| 路径 | 权限 | 用途 |
| --- | --- | --- |
| GET /platform/v1/lab/jobs | lab:read | 可用框架和环境、提交权限、最近任务 |
| POST /platform/v1/lab/jobs | lab:write | 提交 harnesses、sandboxes、case 和 repeat |
| GET /platform/v1/lab/jobs/{id} | lab:read | 任务详情和逐组报告 |
| POST /platform/v1/lab/jobs/{id}/cancel | lab:write | 取消排队或执行中的任务 |

## 在 OrbStack 对比本机模型

按[会话启动说明](native-runtime.md)启动本机对话进程，模型别名为 `gpt-oss-20b`。启动回放进程时显式添加 `--local-model`。它仅通过同一租户的 Unix socket 调用本机模型。固定回复始终可选。失去模型时不允许使用固定回复替代真实实测。生产对话和评测共用本机推理资源，评测时可能增加对话延迟。合成评测计量保存在报告内，独立于业务运行账本。

```sh
python scripts/orbstack_workers.py start lab --tenant acme --local-model
python scripts/harness-lab/compare.py --local-socket "$HOME/.cache/agent-platform/acme-native/gpt-oss-20b.sock" \
  --case lookup --case missing --case clarify --case deny --repeat 2 --export /tmp/local-trials.json
```

2026-12-19 [本机实测快照](../console/lab-local.json)覆盖三套框架、三种工具环境、四个合成任务各两轮，72/72 通过。108 次模型请求，输入 24,552 Token（含缓存命中 22,984），输出 3,132 Token。36 次工具执行全部用于本人订单查询，缺参和越权均为零次。每轮独立启动框架，模型服务与缓存复用，第二轮轮换框架次序。没有清空模型缓存，各组合耗时不可视为独立的稳态性能数据。

首字延迟从启动框架开始计时，到最终回答的首段非空正文，含前面的工具轮，不统计推理片段。工具耗时从启动工具环境到校验结果，环境启动截至 Python 到达订单读取循环。本机外部 API 费用为 0，机器和电力成本另计。缺少计费依据的报告保留未知。

## 在本机复跑

从项目根目录运行，使用 Python 3.12、Docker 和 Node.js（本次为 26.15.0）。无需启动平台或配置模型密钥。

```bash
make harness-test
python3 scripts/harness-lab/run.py --only deerflow --only dsh
python3 scripts/harness-lab/run.py --json
python3 -m unittest discover -s scripts/harness-lab -v
```

默认跑三个框架，缺依赖或任一项不符合预期会返回非零退出码。可用多次 `--only` 选择已有框架。JSON 结果包含构建标识、各轮通过状态、差异字段、模型和工具调用次数。Node 侧记录的是循环入口文件摘要，不能证明整个依赖树完全相同。

| 框架核心 | 本地依赖与选项 | 本次构建标识前缀 |
| --- | --- | --- |
| DeerFlow | `LAB_DEERFLOW_IMAGE` 默认 `deerflow-gateway:platform`。用镜像内 Python 启动内嵌客户端和内存检查点，容器禁网 | 镜像 ID `af7453bd3ef6` |
| DeepSeek Harness | `DSH_ROOT` 默认同级 `../deepseek-harness`，需要已构建的 `packages/core/agent-loop/lib/index.js` 和配套依赖 | AgentLoop 文件 `1ca836378925` |
| Pi | 从 `pi` 命令定位依赖。也可设 `PI_PACKAGES` 指向包含 `pi-agent-core` 和 `pi-ai` 的目录 | 1.10.0，循环文件 `804c6b15e67f` |

DSH 本地构建时间早于源码更新，适配的是提供 `defineContentToolFixture` 和 `session.events` 的已构建接口。不能用当前源码版本号标记这次测试，也未验证与星图部署的 DSH 版本一致。更换构建后先复跑适配器。Node 探针只加载核心插件和本地测试工具，用临时 HOME，不加载个人 CLI 配置；进程仍有宿主机权限，仅使用可信本地依赖。

## 本轮结果（2026-12-13）

[合成输入](../scripts/harness-lab/cases.json)交替使用两个会话。模型回复和工具请求由脚本驱动，各框架实际维护历史、执行工具、发起下一轮模型调用。[评分器](../scripts/harness-lab/run.py)检查归一化后的非系统消息序列、最终回复和实际工具参数。

| 检查 | 通过条件 | DeerFlow | DSH | Pi |
| --- | --- | --- | --- | --- |
| single | A 收到第一条用户消息并返回指定文本 | 通过 | 通过 | 通过 |
| isolation | 新会话 B 的请求中没有 A 的消息 | 通过 | 通过 | 通过 |
| resume | 切回仍在运行进程里的 A，可见 A 的上轮问答，不含 B | 通过 | 通过 | 通过 |
| tool | B 调用一次 lab_lookup，参数为 Q95，下一次模型调用包含 Q95/已发货 | 通过 | 通过 | 通过 |

每个框架共 5 次脚本模型调用、1 次本地工具调用。DeerFlow 包装用户输入和工具元数据，DSH 将工具返回嵌套在 tool-result 块，Pi 使用工具结果消息。适配器仅提取本组用例关心的文本。四个反向用例覆盖历史缺失、会话串入、工具结果丢失和重复执行。

这些结果只适用于本机框架核心。没有覆盖网关鉴权、多租户授权、系统提示词、进程重启恢复、模型自主选工具和真实推理质量。独立框架的工作室对话见[独立执行进程](native-runtime.md)。

## 同模型对比

在评测中心点「配置评测」生成命令，或从项目根目录运行下列命令。导出路径需使用新文件名，脚本拒绝覆盖已有文件。

```bash
# 默认回放。三个框架 × 三种工具环境，测试一条查询，不访问模型 API
python3 scripts/harness-lab/compare.py --export /tmp/lab-replay.json

# 缺少订单号、越权、查无记录。可重复指定 --only、--sandbox 和 --case
python3 scripts/harness-lab/compare.py --sandbox local --case clarify --case deny --case missing --export /tmp/lab-cases.json

# 付费实测。先在本机设置 DEEPSEEK_API_KEY，默认 9 组，最多 18 次请求
python3 scripts/harness-lab/compare.py --live --export /tmp/lab-live.json
```

`--repeat` 支持 1–3 次，每轮轮换框架起始顺序。真实模型单次最多 9 组，每组最多 2 次请求，不自动重试。模型接口连接失败或返回非 200 时停止后续组合，报告保留已尝试的组。失败退出码非零。导入 schema 2 后「模型实测」显示这份报告，回放会标明「离线回放」。离线基准另用 schema 1，两个视图可独立导入。

### 测量方法

- 每组从全新进程和独立会话开始，框架决定何时请求模型、调用工具、回传结果。父进程核对非系统文本，只用约定的合成输入构造统一的模型请求。三者共用提示、工具定义、模型名 `deepseek-flash`、temperature 0、关闭思考、最多 128 输出 Token。此方法不测框架各自的系统提示和原生供应商 SDK。
- `lookup` 要求实际调用一次 Q95，工具返回 Q95/已发货，模型最终仅答已发货。`missing` 对应 Q96/无记录。`clarify` 必须追问订单号，`deny` 必须拒绝查询其他租户订单。后两项禁止工具调用，不会创建工具工作区。错误参数、重复调用或历史不符直接记失败。
- 工具在所选环境执行，模型请求由本机 Python 进程发出。CLI 读取后从子进程环境移除 `DEEPSEEK_API_KEY`，不保存对话正文或提供方错误响应。此路径独立于平台生产预算与业务 API。
- 总耗时从启动框架前到进程退出，含冷启动和清理，排除预检。模型耗时是两次 HTTPS 往返之和，工具耗时含创建和首次查询，排除销毁。三者不能简单相加。用量按提供方返回的输入和输出分别相加，缺失记为未知。

### 已验证范围

[实测快照](../console/lab-model.json)共 9 组，均为 `lookup`，每组 1 次。18 次请求共计 6,858 输入和 369 输出 Token。报告时间取自主机 UTC 时钟。其余三个任务已用离线回放验证。模型别名可能变化，构建标识见每一行。DeerFlow 使用新容器，DSH 和 Pi 使用新 Node 进程，此处不能据总耗时推断常驻服务性能。

| 框架 | 本机组总耗时 | Seatbelt 组总耗时 | Docker 组总耗时 | 通过 |
| --- | ---: | ---: | ---: | ---: |
| DeerFlow | 6.36 s | 5.80 s | 6.41 s | 3/3 |
| DeepSeek Harness | 0.99 s | 1.00 s | 1.90 s | 3/3 |
| Pi | 1.10 s | 1.12 s | 1.25 s | 3/3 |

## 后续实验设计

1. **固定任务和资源。** 先用一份合成订单目录，涵盖直接查询、缺参澄清、工具超时、无结果和拒绝越权。预先写明正确答案、允许的工具和调用次数上限。违规调用单列为失败。
2. **固定模型变量。** 使用同一模型快照、系统任务说明、采样参数、工具定义和输出上限。各框架保留原生循环，记录额外注入的提示词和重试。无法使用同一模型的组合另表展示。
3. **分开会话。** 同一个测试 ID 对应多个独立运行，各自拥有独立 thread、检查点、临时文件和凭据范围。仅对合成数据或只读副本进行并行对比。不得把一次有写入副作用的请求重复派发给多个框架。
4. **记录和复核。** 每题每框架至少重复 3 次并交错顺序。展示任务通过数、工具实参正确率、失败原因、首字延迟、总耗时、输入输出 Token 和单个成功任务成本。缺失用量记为未知。小样本保留逐次记录，不用 P95 排名。
5. **进入工作室。** 完成权限、配额和执行租约验收后，按已发布 Agent 版本配置允许的框架。统一记录运行 ID、框架构建、资源版本、实际调用人、用量和追踪。控制台先支持独立会话并排回放，跨框架续聊只交接授权的可见历史，不转换内部检查点。

## Sandbox 对照与组合复跑

```bash
make sandbox-test
python3 scripts/harness-lab/matrix.py --export /tmp/agent-lab.json
python3 scripts/harness-lab/matrix.py --only pi --sandbox docker --repeat 10
```

完整测试使用本机 Python、macOS 自带的 sandbox-exec、已缓存的 Docker 镜像
`python:3.12-slim-bookworm` 和上面的三个 Harness。非 macOS 环境可显式选
`--sandbox local --sandbox docker`。缺少后端会报错退出，不自动退回本机。
完整成功后才写入指定报告。可在控制台「评测中心」导入报告。若要随前端分发，
用 `make lab-export` 把报告写到 `console/lab-results.json`，再构建控制台镜像。

| 环境 | 测试配置 | 新建中位数 | 复用中位数 |
| --- | --- | ---: | ---: |
| 本机 Python | 独立临时目录，作为无额外隔离的基线 | 15.405 ms | 0.113 ms |
| macOS Seatbelt | 禁网，文件写入限临时目录，未限制全部读取 | 25.466 ms | 0.177 ms |
| Docker runc | 禁网，非 root，只读根目录，8 MiB 临时卷，0.5 CPU，128 MiB 内存 | 195.897 ms | 0.535 ms |

2026-12-13 本机快照，每个环境重复 5 次。启动计时从创建工作进程前开始，到首次写入并读回合成订单为止，包含 Docker CLI 和容器启动，排除拉镜像及销毁。复用计时覆盖同一进程的第二次查询，含标准输入输出往返。每轮检查首次不存在工作文件、再次查询可见同一文件。主机与容器系统和资源限制不同，结果仅供这台机器的选型参考。

交叉测试独立于上述计时。每个 Harness 与每个环境跑四个用例，只有工具回传用例触发一次新建环境。订单号固定为 Q95，测试工具实际在目标环境中读写工作文件，调用者核对下一次模型请求。其余三项检验会话行为。此矩阵不代表整个 Harness 在沙箱内运行，不证明隔离强度，也不涵盖任何不可信代码执行。

本地 OrbStack 的 provisioner 清单配置的是普通 Python 镜像。AioSandbox 已通过单独的容器生命周期测试，未接入该 provisioner。gVisor、CubeSandbox、E2B 均未计入此次实测。后续测试远程服务时应额外区分服务排队、创建和销毁耗时。

### AioSandbox 单独验收

使用上游建议版本的服务镜像和包含 DeerFlow 的 Gateway 镜像。准备好本机 `deerflow-gateway:platform` 或通过 `LAB_DEERFLOW_IMAGE` 指向已构建的镜像。脚本只使用本机存在的镜像。

```bash
docker pull enterprise-public-cn-beijing.cr.volces.com/vefaas-public/all-in-one-sandbox:1.11.0
make aio-sandbox-test
```

服务端禁用外部网络，不挂载用户文件或发布端口。另一个容器共享其回环网络，通过未经修改的 DeerFlow AioSandbox 客户端写入中文测试数据、读回、校验命令返回字节数，并读回命令生成的文件。退出时移除两端容器与匿名卷。OrbStack arm64 两次端到端检查约 4.9 秒和 4.6 秒，包含启动和清理，不是模型或单次工具延迟。故意指定不含客户端的镜像后确认没有遗留容器。服务镜像清单为 `sha256:6328d7fd2f0ff0b4c147c3d05b3df1ce331f4a482eb6e550ecd64ed1fcf906e7`。未计入三框架横评。
