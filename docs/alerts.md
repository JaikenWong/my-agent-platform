# 告警与看板（R-5.6）

> 一句话：5 条规则，全部从**落库数据**（`runs`、`pending_confirmations`、预算账本）实时算出，
> 阈值走 `PLATFORM_ALERT_*` 配置；同一份结果同时出现在 API、控制台「告警看板」和 Prometheus 指标里。
> 没有新依赖，也没有进程内状态：多副本、重启之后结果一致。

![告警看板](screenshots/console-alerts.png)

（截图数据为本地合成种子，不是线上数据。）

## 1. 规则与默认阈值

窗口默认 **1 小时**（`PLATFORM_ALERT_WINDOW_SECONDS=3600`，范围 5 分钟 ~ 7 天）。预算规则例外：
它看的是预算账本自己的 24 小时滚动窗口（`budget.WINDOW_HOURS`）。

| 规则 id | 看什么 | 数据来源 | 警告 | 严重 | 最小样本 |
| --- | --- | --- | --- | --- | --- |
| `budget_usage` | `(charged + reserved) / limit`：预算接近 / 耗尽 | `budget.snapshot`（用量快照 + 预留行） | ≥ 80% | ≥ 100%（新 run 会被 429） | 额度关闭时为 `disabled` |
| `run_failure_rate` | 窗口内 `failed / (succeeded + failed + interrupted)` | `runs`（按终态时刻 `updated_at`） | ≥ 20% | ≥ 50% | 5 个已结束 run |
| `run_interrupted` | 窗口内 `interrupted` 数，加上租约已过期但还没被回收的 `running` | `runs` | ≥ 1 | ≥ 3 | 无 |
| `confirmation_timeout_rate` | 超时未答复的确认卡片 / 窗口内全部确认请求 | `pending_confirmations` | ≥ 30% | ≥ 60% | 3 条确认请求 |
| `confirmation_card_send_failed` | `status = send_failed` 的确认卡片数（工具已被直接拒绝） | `pending_confirmations` | ≥ 1 | ≥ 5 | 无 |

几个口径上的选择：

- **预算用 `charged + reserved`**：和准入口径一致（`available = limit - charged - reserved`），
  到 100% 就是 `available = 0`，下一个 run 会被 429。预留不是消耗，但它确实挡住了新 run，所以算进去。
  消息里把已结算、在途预留、剩余可预留分开写，先看 `GET /usage/reservations` 再决定是否调额度。
- **失败率的分母含 interrupted、分子只算 failed**：租约过期有自己的规则，不重复计。
- **超时 = `expired` + 已过期但还没被扫描的 `pending`**。`expire_stale` 只在有人查询时才把行翻成
  `expired`，所以告警按 `expires_at <= now` 直接算，不依赖谁先看了一眼，也不会改任何行。
- **样本不足不告警**：低于最小样本返回 `no_data`，而不是拿 1/2 的失败率去吓人。
- **interrupted 不自动重放**（R-9.3）：规则触发时消息会明说，需要人确认副作用后手动重跑。

`examples` 字段带最近 3 条触发规则的行和平台记录的原因（失败 run 的 `error`、卡片的 `card_error`、
超时卡片的有效期），不用再去翻库。

## 2. 配置

全部是环境变量（`control-plane/app/config.py`），**警告阈值不得大于严重阈值**，否则控制面启动即报错。

| 变量 | 默认 |
| --- | --- |
| `PLATFORM_ALERT_WINDOW_SECONDS` | `3600` |
| `PLATFORM_ALERT_BUDGET_WARN_RATIO` / `_CRITICAL_RATIO` | `0.8` / `1.0` |
| `PLATFORM_ALERT_RUN_FAILURE_WARN_RATIO` / `_CRITICAL_RATIO` | `0.2` / `0.5` |
| `PLATFORM_ALERT_RUN_FAILURE_MIN_RUNS` | `5` |
| `PLATFORM_ALERT_RUN_INTERRUPTED_WARN` / `_CRITICAL` | `1` / `3` |
| `PLATFORM_ALERT_CONFIRMATION_TIMEOUT_WARN_RATIO` / `_CRITICAL_RATIO` | `0.3` / `0.6` |
| `PLATFORM_ALERT_CONFIRMATION_MIN_REQUESTS` | `3` |
| `PLATFORM_ALERT_CARD_SEND_FAILED_WARN` / `_CRITICAL` | `1` / `5` |

阈值是**部署级**的（所有租户同一套），不是每租户可调。预算本身（`PLATFORM_DAILY_TOKEN_QUOTA=0`）关闭时
`budget_usage` 报 `disabled`。

## 3. 接口

均需 `alerts:read`（owner / admin / member 都有，同 `traces:read`、`usage:read`），按调用者所属租户统计。

| 路径 | 内容 |
| --- | --- |
| `GET /platform/v1/alerts` | 5 条规则的 `state`（`ok` / `warning` / `critical` / `no_data` / `disabled`）、`value`、`thresholds`、可读 `message`、`examples`；顶层 `state` 是最坏的一条 |
| `GET /platform/v1/alerts/dashboard` | 看板：上面的告警 + 预算、窗口内 run 结果的时间序列（12 格）、在途 run、失败最多的 Agent、确认请求分布 |
| `GET /platform/v1/metrics` | 在原有指标之外增加 `platform_alert_level{rule}`（0 正常 / 1 警告 / 2 严重）、`platform_alert_value{rule}`、`platform_alert_threshold{rule,level}` |

时间序列从最多 20000 行终态 run 里分桶，超过时 `timeline_truncated: true`（图为近似，各规则的计数是 SQL 精确计数，不受影响）。

控制台「告警看板」调的是 `/alerts/dashboard`，侧栏的红点数字来自 `/alerts`，打开页面时每 30 秒刷新。
**新路径 `/platform/v1/alerts*` 已加进 `deploy/istio/20-authorization-policy.yaml` 的 console 规则**，
有测试盯着（`test_the_console_may_call_the_alert_paths_through_the_mesh`）。

## 4. 对接 Prometheus / Alertmanager（只给文件，不替你部署）

- [`deploy/prometheus/platform-alerts.rules.yaml`](../deploy/prometheus/platform-alerts.rules.yaml)：
  每条规则一对 `warning` / `critical` 告警，外加 `PlatformAlertMetricsMissing`（抓不到指标时别误判成“一切正常”）。
  **阈值不在这个文件里**，它只把 `platform_alert_level` 翻译成告警，所以阈值只在控制面一处改。
- [`deploy/prometheus/alertmanager.example.yaml`](../deploy/prometheus/alertmanager.example.yaml)：路由 + 抑制示例；
  接收端地址用 `url_file` 指向挂载的 Secret 文件，**仓库里没有任何密钥值**。
- 校验：`promtool check rules deploy/prometheus/platform-alerts.rules.yaml`。仓库测试会检查规则文件
  引用的指标名都真实存在、5 条规则 id 都被覆盖。

抓取时要注意：

1. `/platform/v1/metrics` **按租户**统计，规则里用 `{{ $labels.tenant }}`，所以每个租户要一个抓取目标，并在目标上打 `tenant` 标签。
2. **身份**：
   - **dev**：`X-Platform-Tenant` / `X-Platform-User` 头即可。
   - **非 dev**：会话 cookie，或机器令牌——`Authorization: Bearer $PLATFORM_METRICS_TOKEN` +
     `X-Platform-Tenant`。令牌值只进 Secret（key `metrics-token` → env `PLATFORM_METRICS_TOKEN`），
     仓库只存 env / key 名。空令牌 = 关闭机器路径。
   - **网格**：刮取 Pod 使用 ServiceAccount `platform-metrics-scraper`
     （`deploy/k8s/21-metrics-scraper-sa.yaml`），Istio 已白名单 `/platform/v1/metrics`。

## 5. 怎么验证

```bash
cd control-plane && ./.venv/bin/python -m pytest -q tests/test_alerts.py   # 41 项
```

起一个带种子数据的本地环境（SQLite，不连 Postgres）看控制台：见 PR 描述里的演示录屏。
集群上：

```bash
kubectl port-forward -n agent-platform svc/platform-control-plane 18081:8080 &
curl -s -H 'X-Platform-Tenant: acme' -H 'X-Platform-User: alice' http://127.0.0.1:18081/platform/v1/alerts | python3 -m json.tool
curl -s http://127.0.0.1:18090/#alerts   # 控制台「告警看板」；若只有这页 403 RBAC: access denied，先确认网格策略已 apply
```

## 6. 没做的

- **主动推送**：控制面自己不发飞书/邮件通知；要推送走 Alertmanager。
- **按租户 / 按 Agent 的阈值**：现在是部署级。
- **预算 `forfeited`（未知结果扣满）单独成规则**：目前只体现在预算占用里，明细看 `/usage/reservations`。
- **run 排队积压 / 耗时**：看板有在途数，但没有“队列等待过久”的规则。
- **Prometheus Deployment**：本仓库只提供 SA、Istio 规则、规则文件与令牌注入；不替你部署 Prometheus。
