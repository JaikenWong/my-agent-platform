# A2A 单轮文本任务

本阶段采用 [A2A HTTP+JSON 规范](https://a2a-protocol.org/latest/specification/) 的单轮文本子集。适配层是控制面的独立路由，复用平台身份、数据库、预算和 DeerFlow 执行队列。未单独部署网关，未修改 DeerFlow。当前版本未实现流式响应、推送、跨任务上下文接续、附件或外部服务账号，也未做完整协议认证。

## 发现与权限

工作室点开自己已发布的 DeerFlow Agent，在「A2A 接入」复制能力卡地址。基础路径为 `/platform/v1/agents/{name}/a2a`，通过 `GET /.well-known/agent-card.json` 获取名称、版本、协议和可用端点。生产环境应以 `PLATFORM_PUBLIC_URL` 配置最终入口。地址不带登录凭据。API 沿用当前平台会话，控制台来源校验以该入口为准。不要把用户 Cookie 交给第三方。

owner 或 admin 拥有 `a2a:read` 与 `a2a:write`，发现、提交还需是该 Agent 的发布者。新任务仅面向已发布的 DeerFlow Agent。历史任务的读取和撤销只认原调用者和租户，普通运行和事件接口同样检查调用者身份。DSH 和 Pi 不在本阶段的入口中。

## 提交、查状态和取消

向能力卡的接口地址追加 `/message:send` 发起 POST。使用 `A2A-Version: 1.0` 和 `Content-Type: application/a2a+json`。下面是请求体示意，提交会执行真实任务，可能产生模型费用。

```json
{
  "message": {
    "messageId": "travel-sample-0001",
    "role": "ROLE_USER",
    "parts": [{"text": "列出差旅报销的两项附件。"}]
  },
  "configuration": {"returnImmediately": true, "acceptedOutputModes": ["text/plain"]}
}
```

- 一次只允许一段文本，平台自行创建下游会话。任务 ID 与平台运行 ID 相同，`contextId` 标识这一次独立交互。执行进程在运行行记录 DeerFlow thread 和 run。
- `returnImmediately` 为真时立即返回任务。默认等待直到结束或需要输入，约 60 秒后仍在执行则返回 504，任务继续。通过 `GET /tasks/{id}` 查询，成功结果在 `artifacts`。失败或中断时请先查运行详情及副作用。
- 同一租户、发布者与 Agent 使用同一 `messageId` 重试会取回同一任务。改正文却复用该 ID 返回 409。真正新建一次执行需要换 ID。
- `POST /tasks/{id}:cancel` 只允许取消未领取的任务。与领取竞争时数据库行锁决定先后，成功取消会释放预算，重复取消幂等。已领取、暂停或结束的任务返回 409。取消不计入执行失败率。
- `a2a.submit`、`a2a.deduplicated`、`a2a.cancel` 记入审计，不写消息正文。已有运行记录正常保留输入与输出。升级时添加可空的 `runs.a2a_message_id` 和部分唯一索引 `uq_a2a_message`。回滚应用时保留新增列和索引。

测试见 `test_a2a.py` 和 `test_budget_postgres.py`。并发测试只使用隔离数据库，避免向业务 Agent 发送测试任务。
