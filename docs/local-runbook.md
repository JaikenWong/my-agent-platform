# 本地运行手册

本文是**已实际跑通**的本地闭环步骤与踩坑记录。闭环在两个 DeerFlow 镜像上各验证过一遍：
当前上游源码构建的镜像，以及机器上遗留的旧镜像。所有内容基于一次完整的
`make up` -> `POST /platform/v1/agents` -> 发布 -> 真实对话 的实跑验证。

## 1. 前置条件

| 依赖 | 说明 |
| DeerFlow 镜像 | 当前上游源码构建；机器上若有旧镜像可用薄补丁补齐 Postgres 依赖 |
| --- | --- |
| Docker | 本次验证用 OrbStack 29.8.2 |
| Python 3.12+ | 控制面本地开发与测试 |
| 一个可用的 LLM 凭据 | 本次用 `DEEPSEEK_API_KEY`，走 DeepSeek 官方 OpenAI 兼容端点 |

## 2. 准备 DeerFlow 镜像

**上游没有发布可直接拉取的镜像**（`ghcr.io/bytedance/deer-flow` 不存在），
必须从源码构建：

```bash
git clone --depth 1 https://github.com/bytedance/deer-flow.git
cd deer-flow
docker build --build-arg UV_EXTRAS=postgres \
  --build-arg UV_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
  -f backend/Dockerfile -t deerflow-backend:local .
```

`UV_EXTRAS=postgres` 会装上 `asyncpg`、`psycopg[binary]`、`psycopg-pool` 与
`langgraph-checkpoint-postgres`。**缺 `langgraph-checkpoint-postgres` 时网关会在
启动时直接抛 ImportError**（`No module named 'langgraph.checkpoint.postgres'`），
因为 Postgres checkpointer 依赖它。

如果机器上已有旧的 DeerFlow 镜像，可以用一层薄补丁补齐 Postgres 依赖，
省掉一次全量构建：

```bash
cat > Dockerfile <<'EOF'
FROM deer-flow-dev-gateway:latest
USER root
RUN uv pip install --python /app/backend/.venv/bin/python \
    "psycopg[binary]>=3.3.3" "psycopg-pool>=3.3.0" asyncpg \
    "langgraph-checkpoint-postgres>=3.1.3,<3.2"
EOF
docker build -t deer-flow-dev-gateway:pg .
```

> 注意：旧镜像里没有 `config.example.yaml`，无法核对 `config_version`；
> `config_version` 只是软告警，不影响启动。

## 3. 配置

复制 `.env.example` 为 `.env` 并填写：

```bash
cp .env.example .env
```

| 变量 | 用途 |
| --- | --- |
| `DEEPSEEK_API_KEY` | 模型凭据，被 `deploy/local/config.yaml` 以 `$DEEPSEEK_API_KEY` 引用 |
| `AUTH_JWT_SECRET` | 网关的 JWT 签名密钥 |
| `DEER_FLOW_INTERNAL_AUTH_TOKEN` | 控制面调用网关的内部调用令牌，两侧必须一致 |
| `PLATFORM_DEERFLOW_SERVICE_EMAIL` / `_PASSWORD` | 控制面用于持有 CSRF cookie 的服务账号 |
| `DEER_FLOW_IMAGE` | 网关镜像标签 |

模型在 `deploy/local/config.yaml` 里声明：

```yaml
models:
  - name: deepseek-chat
    display_name: DeepSeek Chat
    use: langchain_deepseek:ChatDeepSeek
    model: deepseek-chat
    api_key: $DEEPSEEK_API_KEY
    max_tokens: 4096
    context_window: 65536
    supports_thinking: false
    supports_vision: false
```

模型名必须是 DeerFlow `models[]` 里的 profile 名；Agent 定义只引用这个**名字**，
不存 endpoint 与密钥。

## 4. 启动

> DeerFlow 的 extensions 文档（`extensions_config.json`）是**运行时状态**，不入库。
> 控制面在启动时于共享卷里生成它（DeerFlow 把 `DEER_FLOW_EXTENSIONS_CONFIG_PATH` 当作操作员断言，
> 文件缺失会直接启动失败），之后每次目录同步由网关重写。

```bash
make up
```

四个服务：`postgres`、`redis`、`deerflow-gateway`（8001）、`control-plane`（8080）。

就绪检查：

```bash
curl -s http://localhost:8080/readyz
# {"deerflow_base_url":"...","internal_auth_configured":true,
#  "deerflow_agents_api":"ok","ready":true}
```

`deerflow_agents_api` 不是 `ok` 时，控制面无法发布 Agent。

## 4.1 控制台

控制台是**无构建步骤**的单页应用（`console/` 三个静态文件），由控制面直接托管：

| 地址 | 内容 |
| --- | --- |
| `http://localhost:8080/` | 控制台：Agent 列表、创建、发布、归档、对话 |
| `http://localhost:8080/docs` | 控制面 API 文档 |
| `http://localhost:8001/docs` | DeerFlow 网关 API 文档 |

控制台顶部的「租户 / 用户」会作为 `X-Platform-Tenant` / `X-Platform-User`
请求头发给控制面——这是 OIDC 接入前的占位实现。

镜像里通过 `PLATFORM_CONSOLE_DIR` 指定静态目录；开发时用 compose 的
构建上下文（仓库根目录）把 `console/` 一起打进镜像。

## 5. 跑闭环

```bash
make smoke
```

或手工三步：

```bash
# 1) 建草稿
curl -X POST http://localhost:8080/platform/v1/agents \
  -H 'Content-Type: application/json' \
  -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice' \
  -d '{"name":"greeter","system_prompt":"You are a concise assistant.",
       "model":{"ref":"deepseek-chat","thinking_enabled":false}}'

# 2) 发布到 DeerFlow
curl -X POST http://localhost:8080/platform/v1/agents/greeter/publish \
  -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice'

# 3) 真实对话
curl -X POST http://localhost:8080/platform/v1/agents/greeter/chat \
  -H 'Content-Type: application/json' \
  -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice' \
  -d '{"message":"Introduce yourself in one sentence and compute 17*23."}'
```

实测返回：

```json
{"thread_id": "bbe24145-1614-4610-b5b3-723ab7198b97", "status": "completed",
 "reply": "I'm greeter, a concise open-source super agent for the my-agent-platform smoke test. 17 x 23 = 391."}
```

## 5.1 验证目录下发

控制台的「目录」页可以直接验证三条下发链路。

```bash
# 本地栈自带的验证素材
ls deploy/skills/public/          # 两个 skill
ls deploy/mcp/platform-echo/      # 一个手写的 stdio MCP server
```

**MCP**（最完整的一条，能一路走到模型调用工具）：

```bash
curl -X POST http://localhost:8080/platform/v1/catalog/mcp \
  -H 'Content-Type: application/json' \
  -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice' \
  -d '{"installation_id":"platform-echo","transport":"stdio",
       "command":"python","args":["/app/mcp/platform-echo/server.py"],
       "enabled":true}'
```

然后建一个勾选了这个 MCP 的 Agent，让它调用 echo 工具。

**模型**：

```bash
curl -X POST http://localhost:8080/platform/v1/catalog/models \
  -H 'Content-Type: application/json' \
  -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice' \
  -d '{"name":"my-model","provider":"deepseek","model":"deepseek-chat",
       "secret_ref":"DEEPSEEK_API_KEY"}'
```

**Skill**：

```bash
curl -X PUT http://localhost:8080/platform/v1/catalog/skills/platform-echo \
  -H 'Content-Type: application/json' \
  -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice' \
  -d '{"enabled":false}'
```

下发后可以直接看 DeerFlow 的落地文件：

```bash
cat deploy/local/extensions_config.json
```

> 两个前置条件：stdio MCP 的 `command` 必须在
> `DEER_FLOW_MCP_STDIO_COMMAND_ALLOWLIST` 里（本地栈默认已含 python），
> 控制面容器要能读到目录行引用的密钥环境变量。
## 5.2 验证能力绑定真的生效

绑定写进定义不等于生效。DeerFlow 的 MCP 与 Skill 都是两层（白名单 × 部署启停），
取交集，所以要**从 Agent 那一侧**验证。

```bash
# 1) 看 DeerFlow 侧解析出的可见集合（最直接）
docker compose exec -T postgres psql -U platform -d platform \
  -c "select name, config->>'mcp_plugins' as mcp, config->>'skills' as skills from deerflow.agents"

# 2) 让 Agent 自己报——白名单会收窄它看到的东西
curl -X POST http://localhost:8080/platform/v1/agents/NAME/chat \
  -H 'Content-Type: application/json' \
  -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice' \
  -d '{"message":"list the skill names available to you"}'

# 3) 让 Agent 真的调一次工具，看 trace 里有没有 tool result
curl -sS http://localhost:8080/platform/v1/traces \
  -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice' \
  | python3 -m json.tool | head -60
```

**对照组**：留一个不绑定的 Agent 在同一个部署里，它会看到全部目录项；
绑定的那个只看到白名单里的。两边一比就说明白名单确实在收窄。

### 绑定改了就地生效

```bash
# 改绑定并重新发布（名字不可改，其余字段都可以）
curl -X PUT http://localhost:8080/platform/v1/agents/NAME \
  -H 'Content-Type: application/json' \
  -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice' \
  -d @agent.json
```

控制台里对应的是 Agent 抽屉里的「编辑绑定」。

### 绑定不生效时平台会拦下来

白名单指向一个在中心里已停用的条目时，发布会被拒绝而不是静默放过：

```
the bindings cannot take effect: skill 'platform-echo' is disabled in the Skill center; enable it first
```
## 6. 已验证的行为

| 验证项 | 结果 |
| --- | --- |
| 真实模型调用 | 网关日志出现 `POST https://api.deepseek.com/v1/chat/completions "HTTP/1.1 200 OK"` |
| DeerFlow 侧 Agent 定义 | `public.agents` 中存在该行，`user_id` 为 `platform-acme-alice-<digest>` |
| 多轮上下文 | 复用 `thread_id` 继续提问，模型记得前文 |
| 租户隔离 | 另一个租户列出为空、访问该 Agent 得到 404 |
| 用量记账 | `platform_data.usage_records` 记录该线程的累计 token |
| 配额查询 | `/platform/v1/quota/<deerflow_user_id>` 返回 `resolved: true` 与已用 token |
| 审计 | `platform_data.audit_logs` 记录 `agent.create_draft` / `agent.publish` |

## 7. 踩坑记录

### 7.1 平台的 Postgres schema 不能和数据库角色同名

Postgres 默认 `search_path` 是 `"$user", public`。`"$user"` 会解析成**与当前
连接角色同名的 schema**，并且它排在 `public` **前面**。

平台最初把自己的表放在名为 `platform` 的 schema，而数据库角色也叫 `platform`，
于是所有使用默认 `search_path` 的连接都会先命中平台的表，
DeerFlow 的 `agents` 查询报：

```
psycopg.errors.UndefinedColumn: column agents.user_id does not exist
```

修复：平台 schema 改名 `platform_data`（与角色名错开），并用 `database.postgres_schema` 把 DeerFlow 自己的表也放进独立 schema。实测两者互不干扰：
`database.postgres_schema` 把 DeerFlow 自己的表也放进独立 schema。

> 提醒：只有较新的上游才会在**同步**引擎（`app_sync_sqlalchemy_url`，供
> `agent_storage.backend: db` 使用）上应用 `postgres_schema`。旧版本只对异步
> 引擎生效，此时设了反而会让同步 agent store 找不到表。

### 7.2 CSRF 双提交保护对内部调用同样生效

DeerFlow 对所有 `POST/PUT/DELETE/PATCH` 要求 `csrf_token` cookie 与
`X-CSRF-Token` 头**同时**存在且一致——**包括**带内部令牌的调用。

所以控制面需要持有一个 csrf cookie：用一个**服务账号**登录一次即可拿到
（`POST /api/v1/auth/login/local` 返回的 `Set-Cookie` 里带 `csrf_token`）。
服务账号不存在时先调 `POST /api/v1/auth/register` 建一个。

好消息是内部令牌的优先级**高于**会话 cookie（`AuthMiddleware` 里
`internal_user` 先于 `access_token` 判定），所以带着服务账号会话的同时继续
发送内部令牌 + `X-DeerFlow-Owner-User-Id`，租户归属不会丢。

### 7.3 中间件必须实现异步钩子

网关是**异步**驱动 agent 的。只实现同步 `wrap_model_call` 而不实现
`awrap_model_call`，运行会以这句话失败：

```
Asynchronous implementation of awrap_model_call is not available.
```

同理，工具钩子要成对提供 `wrap_tool_call` 与 `awrap_tool_call`。
本平台的三个中间件（租户守卫 / 配额 / 审计）都已实现两套。

### 7.4 extensions.middlewares 的两种写法

- 纯类路径（字符串）：`platform_middlewares.quota:PlatformQuotaMiddleware`
  —— 所有版本都认，但**不能带构造参数**。
- 映射形式：`{class, kwargs, apply_to}` —— 只有较新的上游认，可以带 kwargs 和
  `apply_to: lead|subagent|both`。

本地栈跑的是旧镜像，所以 `deploy/local/config.yaml` 用字符串形式，
中间件从环境变量 `PLATFORM_CONTROL_PLANE_URL` 取控制面地址；
`deploy/k8s/10-config.yaml` 面向当前上游，用映射形式。

### 7.5 健康检查端点

旧镜像只有 `GET /health`，当前上游多了 `GET /health/ready`（会探活数据库、
checkpointer、Redis、provisioner）。compose 的健康检查写成两个都试。

### 7.6 邮箱域名不能是保留名

服务账号邮箱的 `.local` 后缀会被 `EmailStr` 拒绝
（`special-use or reserved name`），用 `.dev` 之类的普通域名即可。

## 8. 常用排查命令

```bash
docker compose ps -a
docker compose logs deerflow-gateway --tail 50
docker compose logs control-plane --tail 50
curl -s http://localhost:8080/readyz

# 看平台自己的表
docker compose exec -T postgres psql -U platform -d platform \
  -c 'select * from platform_data.agents'
  -c 'select action, resource_id from platform_data.audit_logs'
  -c 'select run_id, model, input_tokens, output_tokens from platform_data.usage_records'
```
