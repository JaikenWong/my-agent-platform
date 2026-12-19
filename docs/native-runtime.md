# 工作室的独立执行框架

工作室默认通过 DeerFlow Gateway 创建和运行 Agent。需要用 DSH 或 Pi 做多轮对话时，管理员可以为一个租户启动独立执行进程。已有 Agent 和会话保留原框架，换框架需创建新 Agent。合成任务和跨框架报告仍走[评测中心](harness-lab.md)。

## 开通

1. 先启动当前版本控制面，完成建表并确保目标租户已存在。在受信任的执行机安装控制面的 Python 3.12 依赖、Node.js 以及所选框架。DSH 需要已构建的 `DSH_ROOT`，Pi 需要可执行的 `pi` 或 `PI_PACKAGES`。目录约定见[评测说明](harness-lab.md)。
2. 在执行进程的环境中设置 `PLATFORM_DATABASE_URL`、OpenAI 兼容接口的 `NATIVE_MODEL_BASE_URL`（包含版本路径）与 `NATIVE_MODEL_API_KEY`。远端仅支持 HTTPS，本机回环地址支持无密钥 HTTP。该进程直接访问平台数据库，需要按控制面同等信任等级管理。`--tenant` 限制正常调度范围，数据库账户本身的权限仍由部署方控制。
3. 在仓库根目录使用安装了上述依赖的 Python 运行下列命令。示例只打开 Pi，工具默认关闭。两种框架都已安装时可以省略 `--only`。

```bash
python extensions/native-runtime/worker.py --tenant acme --model "$MODEL_ID" --only pi
```

按需添加 `--sandbox seatbelt`（macOS）或 `--sandbox docker`（需本地已有 `python:3.12-slim-bookworm` 镜像），可以同时指定。仅执行机需要对应的沙箱权限。一个租户一次只允许一台在线执行机。

4. 用 owner 或 admin 登录，进入「工作室 → 创建 Agent」，选择在线框架、设置提示词和工具环境、确认发布。抽屉对话会调用配置的模型，可能产生费用。仅创建人可读取该 Agent 和运行结果。模型来自执行机，浏览器无法指定模型服务地址、命令或密钥。

## 能力和边界

- `GET /platform/v1/runtime/targets` 需要 `runtime:read`。写入、发布或调用独立框架还会检查 `runtime:write`。定义使用 `runtime.harness`（`pi` 或 `dsh`）、`runtime.sandbox`（`disabled`、`seatbelt` 或 `docker`）和 `memory_enabled=false`。私有文本对话最多带入最近八轮成功记录，单条输入和系统提示词各限 16000 字。
- 每轮单独启动框架进程。Python 进程负责模型通信和核对工具回传，每轮最多请求模型两次。沙箱仅承载无参数的只读工具 `text_stats`，统计本轮消息的字符、行和 UTF-8 字节数。框架进程在宿主运行。MCP、Skill、知识库、飞书和审批仍由 DeerFlow 提供。
- 控制台使用 `POST /agents/{name}/runs` 和状态轮询（前缀 `/platform/v1`）。同步 `/chat` 也会入队。每轮持久化版本、框架入口指纹、模型、工具环境和调用次数。版本、入口指纹或 Docker 镜像变化后需要开启新会话。请在升级框架时重启执行进程。
- 控制面在提交时预留预算，按 run ID 分别写入实际用量。执行机租约 45 秒，最长排队 120 秒。失联后由控制面标记中断，未派发则释放，派发后用量未知则按预留上限结算。中断的请求不会自动重发。
- 独立框架在平台调用链展示每步耗时、工具环境和用量，按租户和执行人过滤。追踪不含用户正文或模型回答。Langfuse 视图展示 DeerFlow tracer 上报并匹配的调用。

## 离线验证

两套框架均已安装时运行以下命令。可以省略本机缺少的沙箱参数。脚本用 HTTP 模拟响应检查真实框架循环、工具回传和每轮用量，无需项目密钥或数据库。

```bash
python extensions/native-runtime/check.py seatbelt docker
cd control-plane && python -m pytest tests/test_native.py -q
```

## OrbStack 会话内启动

使用控制面的 Python 3.12 环境，在仓库根目录运行。需要本机 OrbStack 的 agent-platform 访问权限、已安装的两个框架、Docker 以及支持 Unix socket 和空闲休眠的 llama-server。指定可信的本地模型权重和程序路径。模型别名要与实际权重相符。

```sh
python scripts/orbstack_workers.py start lab --tenant acme
python scripts/orbstack_workers.py start native --tenant acme --server "$LLAMA_SERVER" --gguf "$GGUF_PATH" --model gpt-oss-20b
python scripts/orbstack_workers.py status native --tenant acme
python scripts/orbstack_workers.py status lab --tenant acme
```

执行进程由当前登录会话的 launchd 管理。退出登录后需重新启动。启动器固定使用 orbstack 上下文，动态分配回环端口转发 PostgreSQL，读取 platform-secrets 的 platform-database-url 键。仅在进程内改写连接地址。只应在受信任的执行机上启用，部署账户有数据库访问权。此入口适用于与控制面默认预算参数一致的本机部署。更改预算后需同步执行机配置。

独立推理服务只监听用户私有目录内的 Unix socket，空闲 300 秒后休眠。运行记录中的本机 API 费用为 0，不含机器和电力成本。其他未提供账单的模型显示未知。启动日志在 `~/.cache/agent-platform/<tenant>-<kind>/status.log`。status 报告进程状态，控制台在线标志以数据库租约为准。进程意外中断后 launchd 会重启，旧租约最长 45 秒到期，已派发对话不会重试。

停止前等当前任务完成。更新代码后先停止再启动相应进程。

```sh
python scripts/orbstack_workers.py stop native --tenant acme
python scripts/orbstack_workers.py stop lab --tenant acme
```
