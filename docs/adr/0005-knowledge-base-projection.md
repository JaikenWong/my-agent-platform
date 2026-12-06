# ADR-0005：知识库由平台管目录与归属，检索仍归 provider

- 状态：已接受（2026-12）
- 相关：[architecture.md 第 7 节](../architecture.md) · [requirements.md R-2](../requirements.md)

## 背景

DeerFlow 有 <BT`knowledge_scope<BT`（Agent 级作用域）与 <BT`/api/knowledge<BT` 路由，
底层接 RAGFlow / LightRAG / Qdrant / Milvus。

投影管道本来是通的（<BT`definition.knowledge.scope<BT` → <BT`AgentConfig.knowledge_scope<BT`），
但平台侧**没有任何目录**：用户只能手写 provider 的 dataset id，
没人知道这个 id 属于谁、还可不可用、哪些 Agent 在用它。

## 决策

1. **平台侧建租户知识库目录**：名字 ↔ provider 的 dataset id、启停、归属。
   这是平台的租户资源，和模型/MCP/Skill 目录同一层。
2. **Agent 按名字绑定**，平台解析成 dataset id：<BT`knowledge.bases<BT`。
   用户不该知道 provider 的 id 长什么样。
3. **scope 在平台侧按上游契约校验后再下发**：平台复刻 <BT`deerflow.knowledge_scope<BT` v1
   （同样的键、同样的约束、同样的 canonical 输出），非法 scope 在平台侧就拒，
   而不是让网关回一个看不懂的 422。
4. **检索不归平台**：召回、重排、切分都在 provider 侧。平台不重复实现 RAG 链路，
   也不在自己的库里存文档。
5. **知识库目录不下发到 DeerFlow**：dataset 活在 provider 里，DeerFlow 侧没有知识库注册表，
   平台只保留映射与权限。这与模型/MCP/Skill 三条"下发"通道不同，是有意的。

## 依据

- DeerFlow 的 <BT`KnowledgeScope<BT` 是 provider 中立的结构：scope id 是 provider 拥有的不透明串，
  不是 RAGFlow UUID 的假设。把它当成 UUID 会绑死 provider。
- scope 契约很小（version/mode/dataset_ids/document_filters/display），复刻成本低；
  而让平台成为唯一校验点，可以把"引用了不存在的知识库"挡在发布阶段，
  与 MCP/Skill 的绑定校验保持同一套语义。
- 文档与切分策略由 provider 决定，平台重复实现只会造成两套召回质量，
  且每次 provider 升级都要跟着改。

## 后果

- 多了一张 <BT`knowledge_bases<BT` 表和四个目录接口；Agent 定义多了一个 <BT`knowledge<BT` 字段。
- 租户映射默认是"一个飞书企业 = 一个平台租户"，多租户共企业需要管理员改映射，
  按部门映射还要额外申请通讯录权限。
- 检索侧的部署（provider 本身、索引、embedding）仍然要单独做，
  平台这边只保证"绑得上、下得去、权限对"。