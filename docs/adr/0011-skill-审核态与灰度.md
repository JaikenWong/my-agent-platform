# ADR-0011：Skill 审核态与按租户灰度

- 状态：**已接受（最小默认），产品形态待拍板**（见「待定点」）
- 相关：[requirements.md R-2.9](../requirements.md) · [architecture.md §6.2](../architecture.md) ·
  [ADR-0006 角色与权限](0006-role-and-permission-model.md) · [handover.md §9](../handover.md)

## 背景

Skill 目录原来只有一个开关（`skill_catalog.enabled`）。任何有 `catalog:write` 的人
都能把一个 skill 打开，打开后部署里所有「继承默认」的 Agent 立刻能用，没有人审、没有记录、
也没法先给一部分租户用。R-2.9 要补的就是这三件事。

产品形态（谁审批、灰度按什么维度）项目方还没定，所以这里取**最小、可解释**的默认，
并把没定的点写在文末，不阻塞实现。

## 决策

### 1. 四个状态

```mermaid
stateDiagram-v2
  [*] --> draft: 登记（提交时自动建）
  draft --> pending: submit
  rejected --> pending: submit（重新提交，清掉旧结论）
  pending --> approved: approve（owner，≠ 提交人）
  pending --> rejected: reject（必须写原因）
  approved --> rejected: reject = 撤销批准（必须写原因）
```

- 审核管「**能不能用**」，`enabled` 开关管「**开不开**」。批准不会自动打开，
  免得批准即全量上线。
- 状态、提交人、批准/拒绝人、时间、原因都落在 `skill_catalog` 行上（外部 subject 字符串，可读）；
  每一次动作另写一条 `audit_logs`（`resource_type=skill`，`resource_id=<skill 名>`，
  `skill.submit|approve|reject|rollout|enable|disable`，`detail.actor` 是人）。
- 拒绝必须带原因；错误信息统一写成「谁 + 为什么」，例如
  `skill 'x' was rejected by bob: runs arbitrary shell`。

### 2. 未批准的 skill 过三道门

| 门 | 位置 | 做什么 |
| --- | --- | --- |
| 部署开关 | `catalog.sync_skills` / `sync_skill` / `verify_skills` | 只有「存在已批准且 enabled 的行」才推 `enabled=true`；否则一律推 `false`，漂移检查按同一口径 |
| 发布校验 | `agents.check_bindings` | 白名单里有被阻止的 skill → 409，原因是审核/灰度的可读句子 |
| 投影 | `projection._project_skills` | 最后一道：被阻止的 skill 抛 `ProjectionError`（发布时转成 409），绝不写进 `AgentConfig.skills` |

所有判定从 `skill_catalog` 落库数据现算（`skill_review.build_policy`），没有进程内状态，多副本一致。

### 3. 灰度：只按租户，且只有两档

- `rollout_mode=all`：所有租户可见；
- `rollout_mode=tenants`：**条目所属租户 + `rollout_tenants` 列出的租户 slug**（列表为空 = 仅自用）。

新批准的 skill 默认「仅所属租户」，要放量必须显式改灰度（批准时带，或之后 `PUT .../rollout`）。
选租户而不是比例，是因为它能向客户和审计**直接解释**（「这个 skill 只开给 A、B 两家」），
而按比例的结果取决于哈希，排障时说不清「为什么这家看得到」。

部署的 skill 开关是全局的（一份 extensions 文档），租户差异靠 Agent 白名单收敛。因此：

- 显式白名单的 Agent：发布时校验 + 投影过滤；
- 「继承部署默认」的 Agent：如果存在**对本租户隐藏、但部署里已开**的 skill，投影不再留空，
  而是写成「本租户可见的平台托管 skill」的显式列表（`SkillPolicy.narrow_inherit`）。
  没有这种 skill 时仍保持继承，行为不变。

### 4. 谁能做什么

| 动作 | 权限 | 角色 |
| --- | --- | --- |
| 提交审核、启停 | `catalog:write` | owner、admin |
| 批准、拒绝/撤销、调整灰度 | `catalog:review`（新增） | **仅 owner** |
| 看状态、看审核记录 | `catalog:read` | 全部 |

默认**提交人不能批准自己提交的 skill**（403，信息点名提交人）。
单 owner 的租户可设 `PLATFORM_SKILL_REVIEW_ALLOW_SELF_APPROVAL=true` 放开。

### 5. 存量数据

上线前已有的 `skill_catalog` 行迁移为 `approved` + `rollout_mode=all`（它们本来就在线上、对所有租户生效），
`reviewed_by` 为空，控制台标「存量」。迁移后新建的行从 `draft` 开始。

## 待定点（项目方拍板后再改，不影响现有接口形状）

1. **审批人是谁**：现在是「租户内的另一位 owner」。如果审批应属于**平台运维**
   （skill 内容是部署提供的，租户 owner 批准一个会放量到全部租户的 skill 并不合适），
   需要引入平台级角色，并把「放量到其他租户」限制给它。
2. **灰度维度**：现在只有租户。按比例、按 Agent、按用户都没做；若要做，
   扩 `rollout_mode` 的取值即可，判定集中在 `covers_tenant`。
3. **自审**：默认禁止；单 owner 租户是否放开、是否改成「需要两人」是产品决定。
4. **未登记的部署自带 skill**：没有行的 skill 不在审核范围内，「继承默认」的 Agent 仍然能用。
   是否要求「部署里所有 skill 必须登记」（严格模式）待定。
5. **审批通知**：没有站内/飞书通知，待审只能在 Skill 中心看到。
6. **skill 内容变更**：审核对象是「名字」，不是内容摘要。内容在部署目录里被改了，
   平台感知不到、也不会重新送审（需要内容 digest 才能做）。

## 后果与已知风险

- **灰度收窄与运行时门（补追溯）**：投影白名单仍可能滞后到「下次发布」；但 [ADR-0013](0013-tool-skill-mcp-auth-hooks.md)
  的 Authz runtime gate 在**每次 Skill 相关 tool call** 再检 `approved && covers_tenant`，
  灰度收窄对调用**立即生效**（与「仅靠投影」不同）。**撤销批准**仍会关掉部署开关。
- **灰度收窄不追溯已发布的 Agent（投影层）**：已发布 Agent 的白名单在发布时定下；之后把某租户从灰度里拿掉，
  这家已发布的 Agent 投影白名单可能仍旧，直到下次发布——**调用层**由上条 runtime gate 收紧。
- 提交审核会把「登记前已在线」的 skill 在批准前**关掉**（否则未批准的 skill 仍在运行）。
  控制台提交前会确认。
- 同名 skill 在多个租户各有一行时，部署开关取「任一已批准且 enabled」；这是共享部署下最小的一致口径。
- 目录推送与落库不是一个事务：保存成功但推送 DeerFlow 失败时返回 502，
  信息写明「审核已保存、下发失败」，用 `POST /catalog/sync?verify=true` 重试并读回。
