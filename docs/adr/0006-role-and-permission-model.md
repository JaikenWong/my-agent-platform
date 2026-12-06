# ADR-0006：角色来自身份提供方，权限在控制面按 resource:action 判定

- 状态：已接受（2026-12）
- 相关：[architecture.md 第 3 节](../architecture.md) · [requirements.md R-3](../requirements.md)

## 背景

用户表里一直有 `role` 字段，但没有任何东西读它：所有接口对所有租户成员一视同仁。
在多租户平台里这不是「体验问题」，是**权限问题**：
一个普通成员不应该能改整个部署的模型目录，也不应该能看到租户的全部审计。

角色从哪来是个关键决定：

- 从客户端自称的请求头？——那就等于没有认证。
- 从平台自己的管理界面指定？——那身份提供方和平台会有两套真相。

## 决策

1. **角色只来自身份提供方**：Keycloak 的 `realm_access.roles`、
   普通的 `roles` / `role` / `groups` claim，或者配置的管理员名单
   （飞书没有角色概念）。客户端不能自称。
2. **权限用 `resource:action` 命名**，与 DeerFlow 自己的权限名对齐，
   两边读起来是同一种东西。
3. **每个路由显式声明所需权限**，用 FastAPI 的依赖注入：
   `Depends(require_permission("catalog:write"))`。
   权限表集中在 `app/auth/roles.py`，路由上只写「要什么」。
4. **拒绝是 403**，且带上角色与权限：
   `the role 'member' is not allowed to catalog:write`。
   用户知道自己是谁、缺什么权限，而不是看到一个 500。
5. **开发模式默认是 owner**：dev provider 根本没有身份，
   默认全权才能让本地开发不被打断；RBAC 要在真实 IdP 下验。
6. **内部回调端点不参与角色判定**：审计与配额是网关进程回调的，
   它们按 DeerFlow 的 user id 反查租户，不是用户发起的请求。

## 依据

- DeerFlow 自己的 `authz.py` 也是 `@require_permission("resource", "action")` 的形状
  （见集成清单第 3.1 节），平台与它对齐后，将来两边合并鉴权不用改命名。
- 权限判定放在控制面而不是网关：网关的 `AuthorizationConfig.enabled` 默认是 False，
  打开它还要再实现一个 provider；控制面已经在所有请求的路径上，
  加一个依赖就够，不用碰上游。
- 角色集中在一处（`app/auth/roles.py`）而不是散在路由里：
  角色表是策略，改策略不该改十几个路由。

## 后果

- 新增接口必须声明权限，否则默认放行——**这是个坑**。
  约定：新路由一律显式写 `require_permission`，评审时检查。
- 权限模型是租户级的，还不是对象级：成员能改本租户的所有 Agent，
  不能改别的租户。要做「只有作者能改自己的 Agent」还需要给 Agent 加 owner 字段。
- 成员目前能建草稿并发布 Agent（`agents:write` / `agents:publish`），
  只是不能改部署级的目录。这个边界对多数团队够用，要更严可以再调矩阵。