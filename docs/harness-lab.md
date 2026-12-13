# 多 Harness 对照测试

我们要回答两个问题。给定相同输入，框架能否正确组织会话并交付工具结果？换成真实模型后，哪个框架能以可接受的成本完成业务任务？本轮验证第一个问题。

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

这些结果只适用于本机框架核心。没有覆盖网关鉴权、多租户授权、系统提示词、进程重启恢复、模型自主选工具和真实推理质量。平台业务流量仍全部走 DeerFlow。

## 下一轮实验设计（待实现）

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

本地 OrbStack 的 provisioner 清单配置的是普通 Python 镜像，没有验证 AioSandbox 服务 API。gVisor、CubeSandbox、E2B 均未计入此次实测。后续测试远程服务时应额外区分服务排队、创建和销毁耗时。
