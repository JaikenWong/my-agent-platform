# ADR-0007：渠道适配层放在控制面，回调用 HTTP 事件订阅而不是长连接

- 状态：已接受（2026-12）
- 相关：[architecture.md 第 6 节](../architecture.md) · [requirements.md R-8](../requirements.md) · [local-runbook.md 第 13 节](../local-runbook.md)

## 背景

上游 DeerFlow 2.0 **自带**一整套 IM 渠道：
`backend/app/channels/` 下有 telegram、slack、feishu、wecom、wechat、dingtalk、discord、qq、github、buzz，
配套 `manager.py`、`message_bus.py`、`dedupe_store.py`、`run_policy.py`、`allowed_users.py`。

也就是说，"飞书机器人接 Agent"这件事上游已经能做。那平台为什么还要自己写一层？

因为上游的渠道跑在**网关进程里**，它只认识 DeerFlow 自己的世界：
消息进了 `MessageBus`，再由 channel manager 起一个 run。
它不知道"这个租户是谁"、"该用哪个 Agent"、"配额还剩多少"、"这条消息要不要进审计"。
在单租户部署里这不是问题；在多租户平台里，它意味着**租户规则没有落点**。

另一个现实问题：上游渠道用的是 SDK 长连接（`lark-oapi` 的 websocket），
每个副本都要维持一条长连接，还要处理多副本选主与断线重连——
而平台侧明明已经有一个无状态的 HTTP 入口。

## 决策

1. **渠道适配层放在控制面**，不放网关。控制面是唯一知道「哪个租户、哪个 Agent」的进程；
   把入口留在网关就等于把租户规则下沉到执行面。
2. **适配器只做两件事**：验真（签名 / Verification Token / 解密）与回包。
   租户规则、绑定、运行、用量、审计全在路由服务里。
   第二个渠道（Slack、企业微信）只需要再写一个适配器，不用重写业务。
3. **用 HTTP 事件订阅，不用长连接**。控制面本来就是无状态 Web 服务，
   回调模型与现有部署一致；多副本各自收各自的回调，事件去重落库解决重复。
4. **归属由绑定决定，不由消息决定**。一个会话只属于一个租户；
   绑定里记「渠道 / 会话 / 外部用户 / Agent / 线程」。
   消息里的任何字段都不能决定租户——外部消息一律不可信。
5. **运行身份跟随 Agent 的归属**。DeerFlow 按用户隔离 Agent 定义
   （`load_agent_config(name, user_id=...)`），
   渠道运行必须用**发布者**的 DeerFlow 身份，否则网关找不到 Agent 定义，
   会静默退化成默认 lead agent（上游 `build_run_config` 的注释写得很清楚）。
   平台因此在发布时记录 `agents.deerflow_owner_user_id`。
6. **事件去重落库**。飞书会重投没收到应答的回调；
   `channel_events` 的唯一索引让第二次成为空操作，回包数不会翻倍。
7. **回调要快**。真实运行要几十秒，供应商只给几秒：
   先应答 200（URL 校验握手当场回 challenge），运行放后台任务。
8. **上游 channel manager 仍然是可用选项**。单租户、不需要平台配额与审计的部署，
   直接用上游的渠道更省事。平台接管是为了多租户路由，不是为了取代它。

> 更新：工具二次确认现在默认走路径 B（同一个 run 暂停并恢复），路径 A 保留为后备，见 [ADR-0011](0011-飞书确认路径B暂停恢复.md)。

## 依据

- 平台既有事实：控制面是唯一持有租户状态的地方，DeerFlow 侧只认内部令牌与 owner 头。
  渠道入口放在控制面，才能让「这条消息算哪个租户的配额」有答案。
- 上游事实（见 [deerflow-integration.md](../deerflow-integration.md) 第 10 节）：
  上游渠道的 `message_bus` 与 `run_policy` 是**进程内**的，
  没有租户概念，也没有平台侧绑定这一层。
- 安全事实：飞书事件订阅的回调必须验签或校验 Verification Token。
  平台默认**两者都没有配置时直接拒绝**（`ChannelAuthError`），
  而不是放行一个匿名入口。

## 后果

- 平台多了一份 IM 协议实现要维护（目前只有飞书一个适配器）。
  上游渠道功能增强时，平台不会自动获得——这是接受的成本。
- 回调地址要能被飞书访问：当前部署里它走的是
  「飞书 → Istio ingressgateway → console(nginx) → control-plane」这一条路，
  沿用了"控制台是唯一对外工作负载"的既有约束。
- 后台任务跑在控制面进程里，长对话会占着副本的协程；
  规模上来要换成独立的 worker，但接口不用变。
- 渠道会话的 token 用量同样落库，租户配额因此对渠道对话一样生效
  （配额由网关里的平台中间件在模型调用前判定）。
