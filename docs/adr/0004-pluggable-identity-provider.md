# ADR-0004：身份提供方可插拔，会话由平台数据库持有

- 状态：已接受（2026-12）
- 相关：[architecture.md 第 3 节](../architecture.md) · [requirements.md R-3](../requirements.md)

## 背景

平台最初用两个请求头当身份：<BT`X-Platform-Tenant<BT` 与 <BT`X-Platform-User<BT`。
客户端自己声明自己是谁——改一下头就是另一个租户。
租户隔离当时靠存储层兜底（<BT`(user_id, name)<BT` 唯一约束）与 Istio 策略，
但"认证"这一层是空的。

身份提供方有两条路：

- **标准 OIDC**（Keycloak、Auth0 …）：discovery + JWKS + id_token。
- **飞书**：不是标准 OIDC——没有 discovery、没有 JWKS 签名的 id_token，
  认证走 <BT`app_access_token<BT` → <BT`user_access_token<BT` → <BT`user_info<BT` 三步。

两者接口形状不同，但平台对它们的需求完全一样：把浏览器带去登录页、拿 code 换身份、
把身份映射成（租户，用户，角色）。

## 决策

1. **身份层做成 provider 接口**，平台只依赖两个方法：
   <BT`authorize_url(state, redirect_uri)<BT` 与 <BT`exchange(code, redirect_uri)<BT`。
   飞书是其中一个适配器，标准 OIDC 将来是另一个；开发模式保留占位头。
2. **认证发生在平台边缘**，DeerFlow 全程不知情：平台认证完人，再用共享内部令牌
   加 <BT`X-DeerFlow-Owner-User-Id<BT` 代用户调用网关。零 fork 不变。
3. **会话存数据库**，不签自包含的 JWT：登出可以立刻撤销（自签 JWT 需要再维护一份黑名单），
   多副本通过数据库天然共享，库里只存 token 的哈希。
4. **回调 state 用双重提交**：平台把随机 state 写进 HttpOnly Cookie，回调时比对，
   防登录接口被 CSRF。
5. **主体用 <BT`union_id<BT` 之类的稳定标识，不用邮箱**：
   飞书返回的邮箱是管理员导入的、用户本人没有实时验证过，不能当登录凭证。
6. **租户映射显式化**：<BT`identity_links<BT` 把提供方的外部租户
   （飞书企业 <BT`tenant_key<BT`）映射到平台租户；首次登录自动建，之后可改指向。

## 依据

- DeerFlow 原生也支持 provider-agnostic OIDC（RFC 8414 discovery + JWKS，issuer 固定校验），
  但平台的认证必须在平台这一层做完：控制台在平台后面，网关的 agent API 也只接受平台的调用。
  让 DeerFlow 自己也接同一个 IdP 是配置的事，不是前置条件。
- 会话存库而不是自签 token：可撤销性比"无状态"更重要；
  指标与审计都需要跨副本一致的存储，数据库已经有了。
- 双重提交是防登录 CSRF 的最小可靠做法，不需要额外的状态存储。

## 后果

- 控制面多两张表（<BT`auth_sessions<BT`、<BT`identity_links<BT`），多一套登录路由。
- 换 IdP 只需加一个适配器，认证链路、租户映射、审计都不用改。
- 开发模式仍然认占位头，所以本地开发不需要任何 IdP；但也意味着**开发模式下没有真实认证**，
  生产部署必须显式切到 feishu / oidc。
- 飞书的"重定向 URL"是开发者后台的控制台字段，没有开放 API，
  只能人工登记；<BT`scripts/k8s-feishu-verify.sh<BT` 会直接问飞书"这个地址登记了吗"来兜住这个坑。