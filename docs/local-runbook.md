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

## 4.0 自托管 Langfuse（LLM 观测）

控制台「可观测性」提供平台调用链和 Langfuse 标签。完整正文和工具参数由授权运维登录原生 Langfuse 查看。
控制面直跑需提供 `PLATFORM_LANGFUSE_BASE_URL`、`PLATFORM_LANGFUSE_PUBLIC_KEY` 和 `PLATFORM_LANGFUSE_SECRET_KEY`。地址填写服务根地址。Compose 和 K8s 已映射网关使用的项目凭据，轮换密钥后需要重启控制面与网关。
上线时一并更新控制面、控制台和 Istio 控制台白名单。owner / admin 访问 `GET /platform/v1/langfuse`，缺少项目配置时返回 503，项目凭据被拒时返回 502。若列表为空，确认该租户有已写入平台 run 记录的 DeerFlow 对话，等待 tracer 上报后再刷新。

Compose（先 `make up`，再起 Langfuse 栈）：

```bash
# 在 .env 里填写 LANGFUSE_* 。公钥以 pk-lf- 开头，私钥以 sk-lf- 开头。
# ENCRYPTION_KEY 用 openssl rand -hex 32。
make langfuse-up
# UI: http://localhost:3000
```

然后把 `.env` 里的 `LANGFUSE_TRACING=true`，并保证 `LANGFUSE_PUBLIC_KEY` /
`LANGFUSE_SECRET_KEY` 与 Langfuse 项目 key 一致，再重建网关与控制面。

```bash
docker compose up -d --build --force-recreate deerflow-gateway control-plane
```

K8s / OrbStack：`make k8s-up` 会 apply `deploy/k8s/38-langfuse.yaml`。
web / worker 清单里有 `HOSTNAME=0.0.0.0`；缺了它进程只绑 Pod 名，探针失败。
`scripts/k8s-secrets.sh` 写入 `platform-secrets` 的 `langfuse-public-key` /
`langfuse-secret-key`，以及 `langfuse-secrets` 里的基础设施密钥。环境变量未设置
时保留现场值。打开 UI：

```bash
kubectl port-forward -n agent-platform svc/langfuse-web 13000:3000
```

清单和文档只出现 key 名，不写密钥值。本仓库的 Langfuse MVP 不要对别人的现场
集群直接 apply，除非你就是在那套环境上做验收。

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

## 9. K8s + Istio（已在 OrbStack 集群实测）

本节是 P3 的实测记录：清单真的 apply 到了 OrbStack 的 Kubernetes 集群，
mTLS 与跨服务鉴权都用真实请求验证过。

### 9.1 装 Istio 控制面

```bash
make k8s-istio
```

两个要点：

- **版本要对得上**。OrbStack 的 Kubernetes 是 1.36，Istio 1.18 只支持
  1.24–1.28，`istioctl install` 会直接拒绝；这里用 **1.31.4**
  （支持 1.32–1.37）。`scripts/k8s-istio.sh` 会按需下载发行包。
- **资源请求要调小**。OrbStack 默认只给虚拟机 1 个 vCPU
  （`orb config show` 里的 `cpu: 1`），不调小排不下：
  istiod 200m、sidecar 10m、ingress 网关 50m。

### 9.2 构建镜像并下发

```bash
make k8s-build
make k8s-up
```

`k8s-up.sh` 的顺序有讲究：命名空间 → Secret → 配置与共享卷 → 数据面 →
控制面 → 网关 → 日志通道（Loki + collector）→ Langfuse → 控制台/provisioner → 最后 Istio 策略。
网关用 initContainer 等控制面把 extensions 文档写到共享卷上，
所以不会因为缺文件启动失败。
Loki 挂 `loki-data`（ReadWriteOnce），Deployment 使用 `Recreate`；
`k8s-up` 用 `kubectl rollout status deployment/loki` 等滚动结束
（Recreate 期间会短暂没有 Ready Pod）。

本地镜像（控制面 / 控制台 / 网关 / provisioner）在清单里写 convenience tag。
`k8s-build` 额外打 `v<日期>-<sha>`，并把版本写入 `.platform-image-version`；
`k8s-up` 下发前把这四个镜像改写成该版本 tag。未推送的本地镜像不要写成
`@sha256:`，OrbStack 会 `ImagePullBackOff`。Postgres / Redis / Loki 等仓库
镜像继续用 digest。

镜像有三个：

| 镜像 | 构成 |
| --- | --- |
| `deerflow-gateway:platform` | 上游 `deerflow-backend:local` + 平台中间件包 + 本地 skill/MCP 素材 |
| `my-agent-platform-control-plane:latest` | 控制面 + 控制台静态资源 |
| `my-agent-platform-console:latest` | nginx + 控制台静态资源 + 反代配置 |

### 9.3 验证 mTLS

```bash
make k8s-verify
```

实测结果：

| 验证项 | 结果 |
| --- | --- |
| 生效的 PeerAuthentication | `Workload mTLS mode: STRICT` |
| 工作负载证书 | `issuer=O=cluster.local`，SAN `spiffe://cluster.local/ns/agent-platform/sa/deerflow-gateway` |
| 网关入站监听 | `{"destinationPort": 8001, "transportProtocol": "tls"}`，带 `envoy.filters.http.rbac` |
| 客户端锁定服务端身份 | `tlsMode: istio`（ISTIO_MUTUAL），`matchSubjectAltNames: spiffe://cluster.local/ns/agent-platform/sa/platform-control-plane` |
| 网格外的明文请求 | `Recv failure: Connection reset by peer`（STRICT 真的生效） |

### 9.4 验证跨服务鉴权

四个探针各带一种身份（`deploy/k8s/probes/probe-pods.yaml`）：

| 探针身份 | 网关 `/api/agents` | 控制面 `/platform/v1/agents` | 控制面 `/platform/v1/catalog/models` | 控制面 `/platform/v1/quota` | 控制台 `/` |
| --- | --- | --- | --- | --- | --- |
| `mesh-outsider` | 403 | 403 | 403 | 403 | 403 |
| `platform-control-plane` | **401** | 403 | 403 | 403 | 403 |
| `platform-console` | 403 | **401** | **401** | 403 | 403 |
| `deerflow-gateway` | 403 | 403 | 403 | **200** | 403 |

- 401 而不是 403：说明请求**穿过了网格策略**，是应用自己的鉴权拒绝的。
- 403 的响应体是 `RBAC: access denied`，来自 Envoy。
- 控制台那一列全是 403：控制台只接受 ingress 网关的身份，
  外部流量必须走 `deploy/istio/05-gateway.yaml` 里的 Gateway。
- `platform-console` 那一行的 401 是 **应用**拒绝的：集群的控制面切成了飞书身份模式，
  开发头不再算数（`{"detail":"not signed in"}`）。
  换回 `PLATFORM_IDENTITY_PROVIDER=dev` 时这一格是 200。
- `platform-console` 只能调控制台的几个入口（agents / catalog / runtime /
  traces / usage / channels），配额与审计回调只留给网关身份。
  注意这些路径是**前缀**（`/platform/v1/catalog*`）：Istio 的 `paths` 精确匹配，
  写成 `/platform/v1/catalog` 会把 `/platform/v1/catalog/models` 挡在网格外。
- 同样的调用，**带着合法内部令牌但换一个身份**，网关同样返回 403：
  说明拦截发生在网格层，而不是靠令牌本身。
  ```bash
  TOKEN=$(kubectl get secret platform-secrets -n agent-platform \
    -o jsonpath='{.data.deerflow-internal-auth-token}' | base64 -d)
  # control-plane 身份 -> 200
  kubectl exec -n agent-platform probe-control-plane -- curl -s -m 20 \
    -o /dev/null -w '%{http_code}\n' -H "X-DeerFlow-Internal-Token: $TOKEN" \
    http://deerflow-gateway.agent-platform.svc.cluster.local:8001/api/agents
  # 换成 mesh-outsider 身份 -> 403 RBAC: access denied
  kubectl exec -n agent-platform probe-outsider -- curl -s -m 20 \
    -H "X-DeerFlow-Internal-Token: $TOKEN" \
    http://deerflow-gateway.agent-platform.svc.cluster.local:8001/api/agents
  ```

### 9.5 浏览器链路

```bash
kubectl port-forward -n istio-system svc/istio-ingressgateway 18080:80
curl --noproxy '*' -H 'Host: platform.example.com' http://127.0.0.1:18080/
curl --noproxy '*' -H 'Host: platform.example.com' -H 'X-Platform-Tenant: acme' \
  http://127.0.0.1:18080/platform/v1/agents
```

控制台页面、静态资源、平台 API 全部 200，
链路是「浏览器 → ingress 网关 → 控制台 → 控制面」，每一跳都在网格里走 mTLS。

### 9.6 集群里的完整闭环

控制面 → 网关这条被允许的 mTLS 链路，跑一遍真实发布：

```bash
kubectl port-forward -n agent-platform svc/platform-control-plane 18081:8080

# 1) 登记模型并下发到网关
curl -X POST http://127.0.0.1:18081/platform/v1/catalog/models \
  -H 'Content-Type: application/json' -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice' \
  -d '{"name":"openrouter-free","provider":"openai-compatible",
       "model":"nvidia/nemotron-3.5-lightning:free",
       "base_url":"https://openrouter.ai/api/v1","secret_ref":"OPENROUTER_API_KEY"}'

# 2) 建草稿 3) 发布
curl -X POST http://127.0.0.1:18081/platform/v1/agents \
  -H 'Content-Type: application/json' -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice' \
  -d '{"name":"k8s-greeter","system_prompt":"You are a concise assistant.",
       "model":{"ref":"openrouter-free"}}'
curl -X POST http://127.0.0.1:18081/platform/v1/agents/k8s-greeter/publish \
  -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice'
```

实测：`/readyz` 返回 `"deerflow_agents_api":"ok","ready":true`（这就是控制面
用内部令牌调网关的 agent API 成功），发布后 DeerFlow 侧确实落了行：

```
select name, user_id, left(soul, 60) from deerflow.agents;
    name     |               user_id                |             soul
-------------+--------------------------------------+------------------------------
 k8s-greeter | platform-acme-alice-dd8bd4655fc06f94 | You are a concise assistant.
```

平台表与 DeerFlow 表在同一个 Postgres 里、schema 互不遮蔽。

### 9.7 这轮踩到的坑

1. **`kubectl apply` 会把 Namespace 的标签抹掉。**
   `k8s-secrets.sh` 原来用 `kubectl create namespace --dry-run=client | kubectl apply -f -`
   建命名空间，而它生成的 YAML 里没有 `istio-injection: enabled`，
   apply 之后标签消失，整个命名空间根本没进网格
   （`istioctl x describe pod` 会说 "not part of mesh"）。
   现在只在命名空间不存在时 `kubectl create`，不再 apply。
2. **网关的端口是 8001，不是 2026。** 2026 是上游 compose 里 nginx 的端口；
   镜像的 CMD 起的是 `uvicorn ... --port 8001`。原清单写的是 2026。
3. **控制面的就绪探针不能用 `/readyz`。** `/readyz` 会去探网关，
   而网关又等控制面先写出 extensions 文档 → 互相等待。
   控制面用 `/healthz`，网关用 `/health/ready`。
4. **kubelet 探针会被 AuthorizationPolicy 拦。** 探针来自节点、没有网格身份，
   所以三个 Deployment 都加了
   `sidecar.istio.io/rewriteAppHTTPProbers: "true"`，
   让 kubelet 直接探应用容器。
5. **provisioner 要读 namespace。** 这是集群级权限，namespaced Role 给不了，
   单独给一个只读 namespace 的 ClusterRole。
6. **网关要有自己的 ServiceAccount。** 否则它的身份是 `default`，
   AuthorizationPolicy 里的 `sa/deerflow-gateway` 永远匹配不上。
7. **控制台反代必须保留上游的 Host 头。**
   `proxy_set_header Host $host;` 会把 Host 改成浏览器的
   `platform.example.com`，网格就找不到目标服务，
   流量掉到 passthrough cluster，明文被 STRICT 的一侧重置 → 503。
   改成 `proxy_set_header Host $proxy_host;` 之后恢复 200。
8. **单 vCPU 节点排不下。** OrbStack 默认 `cpu: 1`，
   清单里的 requests 是按单节点开发集群调的；生产集群要按真实规格调大。
9. **策略更新有传播窗口。** `kubectl apply` 之后一两秒内，
   某个副本可能还在用旧策略，会看到忽 200 忽 403。
10. **宿主机有 HTTP 代理**（`http_proxy`），直接 curl LoadBalancer 的 IP
    会被代理接管并返回 502；用 `--noproxy '*'` 或 port-forward。
11. **在 1 vCPU 的虚拟机上同时做镜像构建和滚动更新，会把 OrbStack 拖死**：
    Docker 守护进程无响应、`kubectl` 报 TLS handshake timeout。
    恢复：`orb stop && orb start`（集群的 Pod 会自己回来，compose 的容器要
    `docker compose up -d` 再拉一次）。根治办法是给虚拟机多分几个 vCPU。
12. **AuthorizationPolicy 的 `paths` 是精确匹配，除非以 `*` 结尾。**
    策略里写 `/platform/v1/catalog` 只放行这个路径本身，
    控制台真正调的 `/platform/v1/catalog/models` 会被网格 403
    （返回体是 `RBAC: access denied`，不是应用的 JSON 错误，容易被当成应用故障）。
    现在写的是 `/platform/v1/catalog*`，并把子路径加进了
    `scripts/k8s-verify.sh` 的矩阵，防止再犯。
13. **机器休眠后，老 Pod 与 Postgres 的连接会僵死。**
    现象：笔记本休眠几小时后恢复，集群里的老 Pod 连不上数据库——
    网关就绪探针持续 503，日志里是
    `ConnectionResetError: Connection reset by peer`（发生在 SSL 升级阶段），
    控制面同样 `connection_lost()`。
    判据：**新建的 Pod 连库正常**（`select count(*) from platform_data.tenants` 有值），
    老的不行 ⇒ 是老 Pod 的连接陈旧，**不是数据库坏了**。
    处理：重建 Pod（`kubectl delete pod -l app=platform-control-plane`、
    `kubectl delete pod -l app=deerflow-gateway`）即恢复。
    > 这条容易误判成"数据库挂了"，先看 Postgres 自己的日志：
    > 它里面如果出现几天的空档，说明机器确实休眠过。
    > 判据"新 Pod 连库正常、老的不行"可以用这个探针复现：
    > ```bash
    > kubectl apply -f scripts/fixtures/db-probe.yaml
    > kubectl logs db-probe -n agent-platform
    > kubectl delete pod db-probe -n agent-platform
    > ```

14. **新接口进控制台，必须同时加进 Istio 的 console 白名单。**
    `control-plane-ingress` 只放行 console 身份访问显式列出的前缀。
    日志通道加好之后，`/platform/v1/logs` 不在列表里，控制台日志页直接回
    `RBAC: access denied`——而旁边的调用链页正常，很容易误判成应用故障。
    `/platform/v1/metrics` 也是同样漏掉的（控制台「指标」按钮调它）。
    判据：从控制台代理过一遍所有视图用到的路径，404/401 是应用在说话，
    `RBAC: access denied` 是网格在说话。改完策略要等十几秒才传播到 sidecar。
15. **Loki 的 RWO 卷不能 RollingUpdate。** OrbStack 上 `make k8s-up` 曾连续两次
    卡在 Loki：新 Pod 日志是 `init compactor: failed to init delete store: timeout`，
    脚本等 Ready 超时后退出 2。根因是 `loki-data` 为 ReadWriteOnce，默认滚动会让
    新旧 Pod 同时挂同一块盘。现场把 Deployment 改成 Recreate 能起来，但仓库清单
    若不声明 `strategy`，下次 apply 也不会把策略写回去。现在
    `deploy/k8s/36-loki.yaml` 固定 `Recreate`，`k8s-up.sh` 等
    `deployment/loki` 的 rollout。
16. **`k8s-secrets.sh` 不得用空环境变量覆盖已有 Secret。** `.env` 没有
    `PLATFORM_LOKI_URL` / `PLATFORM_METRICS_TOKEN` 时，旧脚本会把 Secret 的
    `loki-url`、`metrics-token` 写成空。Loki 本身 Ready，控制台日志页却报日志库
    未配置。现在未设置或空的值会保留现场 Secret；`loki-url` 两边都空时使用
    集群内 Loki Service。非空环境变量仍然覆盖。

## 10. 知识库中心与可观测性

### 10.1 知识库中心

知识库是**租户资源**：平台登记「租户名 ↔ provider 的 dataset id」，
Agent 按**名字**绑定，平台在发布时解析成 dataset id 并校验归属。

```bash
# 1) 登记一个知识库
curl -X POST http://localhost:8080/platform/v1/catalog/knowledge-bases \
  -H 'Content-Type: application/json' \
  -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice' \
  -d '{"name":"handbook","display_name":"员工手册",
       "description":"入职与报销制度",
       "dataset_id":"ds-handbook-1","provider":"ragflow","enabled":true}'

# 2) 看目录
curl http://localhost:8080/platform/v1/catalog/knowledge-bases \
  -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice'

# 3) 建 Agent 时按名字绑
curl -X POST http://localhost:8080/platform/v1/agents \
  -H 'Content-Type: application/json' \
  -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice' \
  -d '{"name":"kb-agent","system_prompt":"回答时先查员工手册。",
       "model":{"ref":"openrouter-free"},
       "knowledge":{"bases":["handbook"]}}'

# 4) 发布
curl -X POST http://localhost:8080/platform/v1/agents/kb-agent/publish \
  -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice'
```

实测：发布后 DeerFlow 侧的 agent config 里出现了

```json
"knowledge_scope": {
  "mode": "selected",
  "version": 1,
  "dataset_ids": ["ds-handbook-1"]
}
```

绑定无效时发布会被拒（409，错误信息说清是哪一条）：

```
the bindings cannot take effect: knowledge base 'nope' is not in the knowledge center
the bindings cannot take effect: knowledge base 'handbook' is disabled in the knowledge center; enable it first
```

控制台左导航新增「知识库」页：登记、启停、看每个知识库被几个 Agent 绑了；
创建向导与 Agent 抽屉里的「编辑能力绑定」都能勾选。

### 10.2 调用链的聚合与指标

```bash
# 汇总 + 列表（可按类型/状态/Agent/时间筛）
curl 'http://localhost:8080/platform/v1/traces?kind=run&status=error&since=2026-12-06T00:00:00Z' \
  -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice'

# Prometheus 指标
curl http://localhost:8080/platform/v1/metrics \
  -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice'
```

指标全部从落库的 span 与用量记录算出来，多副本口径一致、重启不丢。
控制台「可观测性」页现在是：筛选（类型/状态/时间）+ 汇总条（调用链/运行/失败/token/p95）
+ 链路列表（每条带耗时、span 数、token）+ 抽屉里的瀑布流；「指标」按钮直接看 Prometheus 原文。

> 坑：`loadCatalogs()` 早期用 `Promise.all`，一个目录接口抖动就把四个目录全清空。
> 现在每个目录各自 catch，一个失败只影响自己。

## 11. 飞书单点登录

### 11.1 飞书侧要做的四件事

1. 开发者后台 → **企业自建应用**，拿到 app_id（`cli_xxx`）与 app_secret。
2. 开发配置 → **安全设置** → 重定向 URL，填
   `<平台对外地址>/platform/v1/auth/callback`，必须与平台算出来的完全一致
   （协议、端口、结尾斜杠都算）。
3. 权限管理 → 申请权限并**发布版本**（不发布，权限不生效）。
   只做登录与身份识别时，`authen` 的用户信息接口本身不需要额外权限；
   想按部门映射租户才需要通讯录权限。
4. 记住用户的 `union_id`（或 `open_id`），它进 `PLATFORM_ADMIN_SUBJECTS` 就是平台管理员。

### 11.2 平台侧的配置

```bash
# 本地栈（compose）
PLATFORM_IDENTITY_PROVIDER=feishu
PLATFORM_PUBLIC_URL=http://localhost:8080
FEISHU_APP_ID=cli_xxx
FEISHU_APP_SECRET=xxx
PLATFORM_ADMIN_SUBJECTS=on_xxxxxxxx

# 集群（K8s）
kubectl set env deployment/platform-control-plane -n agent-platform \
  PLATFORM_IDENTITY_PROVIDER=feishu \
  PLATFORM_PUBLIC_URL=https://platform.example.com \
  PLATFORM_ADMIN_SUBJECTS=on_xxxxxxxx
kubectl rollout restart deployment/platform-control-plane -n agent-platform
```

app_id / app_secret 走环境变量进 Secret（`scripts/k8s-secrets.sh` 会带上），不进数据库。

### 11.3 接口

```bash
curl -i http://localhost:8080/platform/v1/auth/login       # 307 到飞书
curl -s http://localhost:8080/platform/v1/auth/me            # 现在的身份
curl -X POST http://localhost:8080/platform/v1/auth/logout  # 撤销会话
```

### 11.4 填好凭据后一条命令验配置

```bash
FEISHU_APP_ID=cli_xxx FEISHU_APP_SECRET=xxx ./scripts/k8s-feishu-verify.sh
```

它会：把凭据写进集群的 Secret、把控制面切到 feishu provider、打印平台拼出来的
授权链接，然后**直接问飞书"这个回调地址登记了吗"**——回调地址没登记时飞书会直接
报错，脚本能分辨是"应用 id 不对"还是"回调地址没登记"。这一步不需要人登录。

### 11.5 不用真凭据也能验整条链路

`deploy/k8s/fixtures/feishu-mock.yaml` 是一个飞书接口的替身，
回答登录时要用的三个调用，因此整条链路可以离线验证：

```bash
kubectl apply -f deploy/k8s/fixtures/feishu-mock.yaml
kubectl set env deployment/platform-control-plane -n agent-platform \
  PLATFORM_IDENTITY_PROVIDER=feishu \
  PLATFORM_FEISHU_APP_ID=cli_mock \
  PLATFORM_FEISHU_APP_SECRET=mock-secret \
  PLATFORM_FEISHU_AUTHORIZE_ENDPOINT=http://feishu-mock:8080/authorize \
  PLATFORM_FEISHU_API_BASE=http://feishu-mock:8080 \
  PLATFORM_PUBLIC_URL=http://127.0.0.1:18081
```

实测结果（集群里）：

```text
GET  /platform/v1/auth/login      -> 307 到飞书，带上 client_id/redirect_uri/state
GET  /platform/v1/auth/callback   -> 307 回控制台 + platform_session Cookie
GET  /platform/v1/auth/me         -> {"authenticated":true,"provider":"feishu",
                                     "tenant":"feishu-tk_mock","user":"on_mock",
                                     "role":"owner"}
GET  /platform/v1/agents          -> 200（只带 Cookie，不带任何身份头）
GET  /platform/v1/agents(无会话)   -> 401
```

### 11.7 真实飞书登录的实测结果

用真实的自建应用凭据跑通后的记录：

```text
GET /platform/v1/auth/login    -> 307 到飞书（带 client_id / redirect_uri / state）
飞书登录页                    -> 回调带真实 code 回到平台
GET /platform/v1/auth/callback -> ok（换 user_access_token -> 读 user_info）
GET /platform/v1/auth/me        -> {"authenticated":true,"provider":"feishu",
                                    "tenant":"feishu-15e74974864ad75d",
                                    "user":"on_7ec2b37096eb1f41dde5877ecab65d7c",
                                    "display_name":"JaikenWong","role":"member"}
随后控制台的每个业务调用           -> ok（只带会话 Cookie，不带任何身份头）
```

服务端三处对得上：users 表新增一行（external_subject 就是 union_id）、
auth_sessions 新增一条会话、trace 里回调与后续调用都是 ok。

三个要知道的细节：

1. **邮箱是空的**。飞书只在应用申请了「获取用户邮箱信息」权限时才返回邮箱；
   平台不拿邮箱当登录凭证（它是管理员导入的、用户没实时验证过），
   所以主体用 union_id。要邮箱就去后台加权限。
2. **租户是自动建的**，slug 形如 `feishu-<tenant_key>`。
   想并到已有租户，就改 `platform_data.identity_links` 里那一行映射。
3. **角色来自 `PLATFORM_ADMIN_SUBJECTS`**（填 union_id）。
   不在名单里就是 member：能用本租户的 Agent，但不能改部署级目录。
   角色在每次登录时刷新。

> 坑：飞书的 `tenant_access_token` 接口把 token 放在**顶层**，
> 而 `authen/v1/*` 的接口放在 `data` 里。
> 解析时如果只认 `data`，登录会以「没拿到应用令牌」失败（401）。
> 写 mock 的时候也要按真实形状写，否则单测会跟着错、根本测不出来。
## 12. 标准 OIDC（Keycloak）与接口权限

### 12.1 接一个标准 OIDC 提供方

```bash
PLATFORM_IDENTITY_PROVIDER=oidc
PLATFORM_OIDC_ISSUER=https://keycloak.example.com/realms/<realm>
PLATFORM_OIDC_CLIENT_ID=platform
PLATFORM_OIDC_CLIENT_SECRET=...
```

在 Keycloak 侧：建 realm → 建 client（授权码流程 + PKCE）→
重定向 URL 填 `<平台地址>/platform/v1/auth/callback` →
给用户加角色（平台从 `realm_access.roles` 里读：`owner` / `admin` / `member`）。

平台做的事：discovery → 授权 URL（带 nonce + PKCE S256）→
换 token → **用 JWKS 验 id_token 签名** → 校验 issuer / audience / 过期 / nonce →
必要时再取 userinfo → 映射租户与角色 → 建会话。

issuer 是**钉死**的：提供方的 metadata 如果指向另一个 issuer，平台直接拒绝。

### 12.2 不用真 Keycloak 也能验整条链路

```bash
# 一个标准 OIDC 的替身（discovery + JWKS + token + userinfo）
control-plane/.venv/bin/python deploy/k8s/fixtures/oidc-mock.py --port 8099 \
  --issuer http://host.docker.internal:8099/realms/acme

PLATFORM_IDENTITY_PROVIDER=oidc \
PLATFORM_OIDC_ISSUER=http://host.docker.internal:8099/realms/acme \
PLATFORM_OIDC_CLIENT_ID=platform PLATFORM_OIDC_CLIENT_SECRET=mock-secret \
  docker compose up -d --force-recreate control-plane

# 模拟浏览器（curl 把 host.docker.internal 指回本机）
curl --noproxy '*' --resolve host.docker.internal:8099:127.0.0.1 -L \
  -c /tmp/jar.txt -b /tmp/jar.txt http://localhost:8080/platform/v1/auth/login
curl --noproxy '*' -b /tmp/jar.txt http://localhost:8080/platform/v1/auth/me
```

实测：

```text
GET /platform/v1/auth/login   -> 307 到提供方（带 client_id / redirect_uri / state / nonce / code_challenge）
提供方 -> 回调               -> 307 回控制台 + platform_session Cookie
GET /platform/v1/auth/me      -> {"authenticated":true,"provider":"oidc","tenant":"oidc-acme",
                                  "user":"alice-oidc","role":"admin"}
GET /platform/v1/agents       -> 200（只带 Cookie，不带任何身份头）
```

### 12.3 接口权限

权限矩阵在 `control-plane/app/auth/roles.py`，逐路由声明：

| 角色 | Agent | 目录 | 知识库 | 调用链 | 审计 |
| --- | --- | --- | --- | --- | --- |
| `owner` | 全部 | 全部 | 全部 | 读 | 读 |
| `admin` | 全部 | 全部 | 全部 | 读 | 读 |
| `member` | 读/写/发布 | 只读 | 只读 | 读 | — |

拒绝的样子：

```text
POST /platform/v1/catalog/models  (member)
  -> 403 {"detail":"the role 'member' is not allowed to catalog:write"}
```

> 坑：新增路由**必须**显式写 `require_permission(...)`，
> 否则默认放行。评审时检查这一条。

### 12.4 几个要点（两种提供方都适用）

- 飞书返回的邮箱是管理员导入的、用户没有实时验证过，**不要拿它当登录凭证**；
  平台用 `union_id` 做主体标识。
- 回调的 `state` 用双重提交校验（平台自己写进 HttpOnly Cookie 再比对），
  否则登录接口可以被 CSRF。
- 会话存在数据库里而不是自签 JWT：登出能立刻撤销，多副本也不用额外存储。
- 切回占位头模式：`PLATFORM_IDENTITY_PROVIDER=dev`，
  控制台会自动继续发 `X-Platform-*` 头。

## 13. 渠道适配层（飞书机器人 → 平台对话）

### 13.1 它做什么

外部 IM 的消息进平台，平台按**绑定**找到租户与 Agent，用 DeerFlow 真实跑一次，
再把答案发回原来的会话。四步：

1. **验真**：飞书事件订阅的回调带签名（`X-Lark-Signature`）或 Verification Token，
   两者都没有配置时**一律拒绝**。
2. **路由**：绑定决定这个会话属于哪个租户、哪个 Agent。
   消息里的任何字段都不参与归属判断。
3. **运行**：用**发布者**的 DeerFlow 身份跑（DeerFlow 按用户隔离 Agent 定义），
   复用同一个 thread 保持上下文。
4. **回包**：回到原会话；没绑定的话回一句提示，并把会话记进"已发现的会话"。

> 设计取舍见 [adr/0007](adr/0007-channel-adapter-layer.md)。

### 13.2 飞书后台要配的四件事

飞书开发者后台 → 事件订阅 → 订阅方式选「发送至开发者服务器」：

| 项 | 值 |
| --- | --- |
| 请求地址 | `${平台地址}/platform/v1/channels/feishu/events` |
| Verification Token | 随便填，填了要同步到平台配置 |
| Encrypt Key | 填了平台就用签名校验；不填也能用 Token 校验 |

平台侧对应配置（都在 `.env` / K8s Secret 里，不进数据库）：

```bash
PLATFORM_CHANNEL_FEISHU_ENABLED=true
FEISHU_VERIFICATION_TOKEN=...
FEISHU_ENCRYPT_KEY=...
PLATFORM_FEISHU_APP_ID=...          # 与登录同一个应用即可
PLATFORM_FEISHU_APP_SECRET=...
```

回调地址在控制台「渠道」页也会显示（`GET /platform/v1/channels` 返回 `webhook_url`）。

### 13.3 绑定一个会话

```bash
H='-H Content-Type:application/json -H X-Platform-Tenant:acme -H X-Platform-User:alice'

# 1) 先有一个已发布的 Agent
curl -sS -X POST $H http://localhost:8080/platform/v1/agents -d '{
  "schema_version":"1.0","name":"channel-agent",
  "system_prompt":"你是渠道验证助手。用一句话回答用户的问题。",
  "model":{"ref":"deepseek-chat"}}'
curl -sS -X POST $H http://localhost:8080/platform/v1/agents/channel-agent/publish

# 2) 绑定：会话 oc_channel_test 由 channel-agent 回答
curl -sS -X POST $H http://localhost:8080/platform/v1/channels/bindings -d '{
  "channel":"feishu","chat_id":"oc_channel_test","external_user_id":"","agent":"channel-agent"}'
```

`external_user_id` 留空表示群里所有人都能触发；填了就只有那个人能触发。

### 13.4 实测记录（本地栈，真实 DeerFlow 运行）

用一个记录回包的假飞书（`deploy/k8s/fixtures/feishu-mock.py`）验证整条链路，
把平台的渠道 API base 指到它：

```bash
python3 -c "import http.server, importlib.util; spec = importlib.util.spec_from_file_location('m','deploy/k8s/fixtures/feishu-mock.py'); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); http.server.HTTPServer(('0.0.0.0',8099), m.Handler).serve_forever()" &
# .env 里：PLATFORM_CHANNEL_FEISHU_API_BASE=http://host.docker.internal:8099
```

发一个真实形状的飞书事件（带正确签名）：

```python
import hashlib, json, urllib.request

TOKEN, KEY = "local-test-token", "local-test-encrypt-key"
body = json.dumps({
  "schema": "2.0",
  "header": {"event_id": "evt-local-2", "event_type": "im.message.receive_v1", "token": TOKEN},
  "event": {
    "sender": {"sender_id": {"union_id": "on_local_user"}, "sender_type": "user"},
    "message": {"message_id": "om_local_2", "chat_id": "oc_channel_test",
                "chat_type": "group", "message_type": "text",
                "content": json.dumps({"text": "用一句话介绍你自己"})},
  }}).encode()

req = urllib.request.Request("http://localhost:8080/platform/v1/channels/feishu/events", data=body, method="POST")
req.add_header("X-Lark-Request-Timestamp", "1700000000")
req.add_header("X-Lark-Request-Nonce", "n2")
req.add_header("X-Lark-Signature", hashlib.sha256(f"1700000000n2{KEY}".encode() + body).hexdigest())
print(urllib.request.urlopen(req).read())
```

实测结果：

| 场景 | 结果 |
| --- | --- |
| URL 校验握手 | `200 {"challenge":"ch-local-1"}` |
| 事件回调（有绑定） | `200 {"ok":true}`，假飞书收到回包：`我是渠道验证助手，专门帮你快速验证和确认信息渠道是否畅通。` |
| 第二轮（同一会话） | 复用同一个 thread，回答里带着上一轮上下文 |
| 不带签名 | `401 {"detail":"the callback carries no signature headers"}` |
| 签名不对 | `401 {"detail":"the callback signature does not match"}` |
| 未绑定的会话 | 回一句「这个会话还没有绑定平台 Agent…」 |
| 重复事件 | `200 {"ok":true,"duplicate":true}`，回包数不变 |

平台侧的落库（`platform_data`）：

```text
channel_bindings: feishu | oc_channel_test | thread e12eeaf5-… | enabled=t
channel_chats:    1（那条没绑定的会话）
audit_logs:       channel.message × 2, channel.replied × 2
usage_records:    run_id=e12eeaf5-… model=deepseek-flash in=11667 out=46
trace_records:    api(POST …/channels/feishu/events) → run → event(llm.human.input / llm.ai.response / run.end)
```

### 13.5 集群里怎么验

```bash
# 凭据进 Secret（不进仓库）
FEISHU_VERIFICATION_TOKEN=... FEISHU_ENCRYPT_KEY=... PLATFORM_CHANNEL_FEISHU_ENABLED=true ./scripts/k8s-secrets.sh
kubectl apply -f deploy/k8s/     # 控制面带上渠道配置
kubectl rollout restart deploy/platform-control-plane -n agent-platform

# 从集群外打进去（控制台是唯一对外工作负载，回调经它转发）
kubectl port-forward -n agent-platform svc/platform-console 8080:80
```

Istio 侧放行的是 `/platform/v1/channels*`（控制台身份 → 控制面），
其余身份仍然是 403。

集群里的实测记录（2026-12）：

| 场景 | 结果 |
| --- | --- |
| URL 校验握手（经控制台转发） | `200 {"challenge":"ch-cluster-1"}` |
| 事件回调（有绑定） | `200 {"ok":true}`，集群里的假飞书收到回包：`我是 channel-agent，用于验证渠道链路是否通畅的助手；你提问，我便用一句话作答。` |
| 落库 | `channel_bindings` 记下 thread `f98e194a-…`；`audit_logs` 有 channel.message / channel.replied；`usage_records` 记 deepseek-flash（in 5701 / out 22）；trace 里有 run 与 event span |

集群里用的是**假飞书**（`deploy/k8s/fixtures/feishu-mock.yaml`，不在 `k8s-up.sh` 里），
控制面的 `PLATFORM_CHANNEL_FEISHU_API_BASE` 指向它，所以回包能在集群里看到。
接真的机器人时把 Secret 里的 `feishu-channel-api-base` 清空（回到 open.feishu.cn），
再把 `feishu-verification-token` / `feishu-encrypt-key` 换成飞书后台里的真值。

> 顺带修掉一个老问题：控制台调用 `/platform/v1/catalog/models` 这类**子路径**，
> 以前会被网格 403（策略的 paths 是精确匹配）。见第 9.7 节的第 12 条。

### 13.6 几个要点

- **回调地址必须能被飞书访问**：当前部署里它走
  「飞书 → ingressgateway → console(nginx) → control-plane」，
  控制面本身不对外（Istio 策略只放行控制台与网关身份）。
- **别把 IM 的密钥写进代码或数据库**：只进环境变量与 K8s Secret。
- **事件里的 `token` 在 schema 2.0 里在 `header` 下**，老 schema 在顶层；
  平台两处都读（这是实测踩出来的）。
- **同一个应用既能做登录又能做机器人**：`app_id` / `app_secret` 共用，
  但 Token 与 Encrypt Key 是事件订阅独有的。
- **渠道对话照样计入租户配额**：配额由网关里的平台中间件在模型调用前判定，
  渠道运行走的是同一条路径。

## 14. 发布与回滚

### 14.1 发布物要有不可变身份

清单里写 `:latest` 时，`kubectl rollout undo` 回到的 ReplicaSet 用的是同一个引用，
**节点上跑的是哪一版从引用里判断不出来**——回滚名义上存在，实际拿不回旧版本。

```bash
# 构建：每个镜像带一个不可变版本 tag（v<日期>-<git 短 sha>）
make k8s-build
# 输出形如：==> the image version is v20261212-9d5d917
```

版本 tag 里的 git sha 就是这次发布的身份，回滚时把它填回去即可。

### 14.2 digest 固定：机制有了，但本地构建阶段还不能启用

```bash
# 只读检查（CI 用）：还有可变 tag 就退出码 1
python3 scripts/k8s-pin-digests.py --check

# 就地改写成 image@sha256:...
python3 scripts/k8s-pin-digests.py --write
```

**实测结论（2026-12）**：这些镜像只在本地构建、**从未推到仓库**，
kubelet 拿到 digest 引用会去找仓库拉，本地镜像无法按 digest 命中：

| 引用 | 结果 |
| --- | --- |
| `image: my-agent-platform-console:latest` | ✅ Pod 起来并执行成功（`nginx version: nginx/1.31.10`） |
| `image: my-agent-platform-console:latest@sha256:51d2b3…` | ❌ `ImagePullBackOff` |

所以**镜像进仓库之前用版本 tag 兜底**，进仓库之后再启用 digest 固定。
仓库镜像可以钉 digest；`k8s-pin-digests.py --write` 遇到没有 RepoDigest 的
本地镜像会跳过。`make k8s-up` 负责把本地引用改成刚构建的版本 tag。

### 14.3 回滚分四张面

| 面 | 本平台 | 回滚动作 |
| --- | --- | --- |
| ① 数据库 schema | **没有这一面**（平台无 schema 迁移） | 无需回滚 |
| ② 配置 | K8s Secret / ConfigMap | `scripts/k8s-secrets.sh` 覆盖回旧值 |
| ③ 运行时数据 | 共享 PVC、DeerFlow 的 agent storage、Sandbox 归属 | 谨慎：Agent 定义在库里，回滚镜像不回滚定义 |
| ④ 仓库外入口 | 公网 ALB / 证书 / DNS | 平台管不了，要另外的台账 |

### 14.4 发布以成功回执为准

镜像构建成功 ≠ 发布成功。本平台的回执是两件事：

```bash
make k8s-build && make k8s-up    # 清单 apply + 等所有 Pod Ready
make k8s-verify                  # mTLS + 跨服务鉴权矩阵 + 渠道闭环
```

两者都过了，这次发布才算数。缺一步就当没发布。

## 15. 异步运行面（ADR-0008 的实测）

### 15.1 三段分离现在长什么样

```
POST /platform/v1/agents/{name}/runs   -> 202 {run_id, status: queued}
GET  /platform/v1/agents/{name}/runs/{id} -> {status, reply, thread_id, trace_id, ...}
```

请求只负责**写下 run** 就返回；控制面里的 worker 从数据库里领取（`FOR UPDATE SKIP LOCKED`）
并跑完。渠道对话也走这条路：run 里带着 channel 上下文，worker 跑完直接把答案回包。

同步接口 `POST /platform/v1/agents/{name}/chat` **保持可用**（短问题的快路径）。

### 15.2 状态机

```
queued --claim--> running --+--> succeeded
                           +--> failed
                           +--> interrupted   （租约过期；不自动重放）
```

### 15.3 实测：排队中的 run 扛得住平台停机

```bash
./scripts/fixtures/run-survival-probe.sh
```

脚本做三件事：停掉控制面 → 直接往库里写一个 `queued` 的 run（模拟"请求已经落库、
进程却没了"）→ 再写一个租约已过期的 `running` → 启动控制面等 worker 处理。

实测结果（2026-12）：

| run | 结局 | 说明 |
| --- | --- | --- |
| 停机时排队的 | **succeeded** | 平台起来后 worker 把它捡起来跑完，答案正常回写 |
| 租约过期的 | **interrupted** | `the worker lease expired; the run is not replayed automatically` |

第二条是**故意的**：在飞中的任务可能已经产生了副作用（工具调用、扣款），
自动重放就是把副作用做两遍。所以它停在 `interrupted`，由人或客户端决定要不要重来。

### 15.4 渠道回包现在由 worker 发出

```bash
./scripts/fixtures/feishu-mock.sh start
python3 scripts/fixtures/feishu-event-probe.py \
  http://localhost:8080/platform/v1/channels/feishu/events evt-local-async-2 oc_channel_test
./scripts/fixtures/feishu-mock.sh replies
```

实测：事件 → `200 {"ok":true}` → run 入队 → worker 跑完 → 假飞书收到
"我是渠道验证助手，用一句话帮你确认渠道状态和信息是否畅通。"

### 15.5 参数

| 配置 | 默认 | 含义 |
| --- | --- | --- |
| `PLATFORM_RUN_WORKERS` | 2 | 同时跑几个 run |
| `PLATFORM_RUN_POLL_INTERVAL_SECONDS` | 1.0 | 队列空时的轮询间隔 |
| `PLATFORM_RUN_LEASE_SECONDS` | 300 | 租约时长（过期即 interrupted） |

### 15.6 只跟流也能拿到答案（ADR-0008 第二片）

run 的每一步都落进 `platform_data.run_events`，按 run 从 1 连续编号。客户端记住上次读到的
`next`，断线后从这里续拉，既不重放也不丢步：

```bash
H='-H X-Platform-Tenant: acme -H X-Platform-User: alice'

# 第一次：从 0 开始
curl -s "http://localhost:8080/platform/v1/agents/channel-agent/runs/$RUN/events?after=0" $H
# {"run_id":"...","next":3,"more":true,"events":[
#   {"seq":1,"kind":"run.queued","payload":{"agent":"channel-agent","chars":11}},
#   {"seq":2,"kind":"run.started","payload":{"lease_owner":"worker-1"}},
#   {"seq":3,"kind":"run.succeeded","payload":{"reply":"我是…","thread_id":"…"}}]}

# 断线重连：接着上次的水位
curl -s "http://localhost:8080/platform/v1/agents/channel-agent/runs/$RUN/events?after=3" $H
# {"run_id":"...","next":3,"more":false,"events":[]}
```

要点：

- **答案在终态事件里**（`run.succeeded` 的 `reply`、`run.failed` 的 `error`），所以只订阅流
  的客户端不必再取一次 run。
- 状态与事件**在同一个事务里提交**，流不会描述一个行上没有的状态。
- 只有持租约的 worker 会写一个正在跑的 run，编号的读-写没有竞争者。
- `more=false` 且 `events=[]` 表示「到这里为止，暂时没有新的」，不是「流已经关闭」；
  终态可以从 `kind` 判断。

顺手验一下目录到底生效没有：

```bash
curl -s "http://localhost:8080/platform/v1/catalog/verify" $H | python3 -m json.tool | head -20
# 或在下发的同时读回：
curl -s -X POST "http://localhost:8080/platform/v1/catalog/sync?verify=true" $H
```

### 15.7 一个真实的坑：模型的回答可能只是一次工具调用

集群实测时出现过「run 成功、但答案是空的」。查下来是**模型没有直接回答，
而是发起了一次工具调用**（比如澄清工具）：

```text
messages[3] type=ai    len=0  tool_calls=1     <- 助手消息只有工具调用，没有正文
messages[4] type=tool len=162                 <- 工具的输出（模型要问用户的问题）
```

原来的 `extract_reply` 只认 `ai` 消息里的正文，于是这条 `len=0` 的消息被跳过，
最后什么都没剩下——用户看到的是**空答案**。

现在的规则：**最后一条有正文的助手消息优先；没有的话退回最后一条工具输出**
（对澄清工具来说，那就是模型要问用户的问题）。见
`control-plane/app/services/conversation.py` 的 `extract_reply`，
回归测试在 `tests/test_conversation.py`。

> 这条坑对**同步** `/chat` 接口同样成立：模型只要走一次工具，答案就会空。

## 16. 控制台截图（文档用）

控制台的说明文档（[console.md](console.md)）里放着真实界面截图。改完控制台界面后
重跑一次，脚本里列出的那几个视图会按各自尺寸刷新：

```bash
./scripts/console-shots.sh
```

脚本做的事：起一个一次性控制面容器（开发身份模式，免登录），把**控制台目录的临时副本**
挂进去——截图用的临时页面只进副本，不进产品——然后用无头 Chrome 逐个视图截图，
最后清理容器。尺寸按视图写在 `shoot` 里（抽屉 390×844、评测中心 2560×1300、
其余 1440×920），`--only` 只跑一张；移动宽度下抽屉的滑入动画不保证赶上截图。

| 视图 | 文件 | 脚本重跑 |
| --- | --- | --- |
| 工作室 | `docs/screenshots/console-agents.png` | 是 |
| 评测中心 | `docs/screenshots/console-lab.png` | 是（2560×1300） |
| Agent 抽屉 | `docs/screenshots/console-agent-drawer.png` | 是（390×844，见上） |
| 渠道 | `docs/screenshots/console-channels.png` | 是 |
| 可观测性 | `docs/screenshots/console-traces.png` | 是 |
| 知识库 | `docs/screenshots/console-knowledge.png` | 是 |
| 模型 | `docs/screenshots/console-models.png` | 是 |

除评测中心外，其余截图的数据来自本地开发栈；换环境重跑会得到内容不同、版式一致的图。
评测中心默认读随前端打包的模型实测快照（`console/lab-model.json`）。截图脚本选择 Sandbox 对比，使用 `console/lab-results.json`，不随本地栈的数据变化。
