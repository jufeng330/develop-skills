# Detailed Requirements 阶段创作合同

## Outcome

把正式 Master PRD 和 UserStory 的当前 L4 编译为可实现、可测试、无须重读原始 inputs 的详细业务合同。

## 执行步骤

1. **Preflight**：冻结 L4、上游 PRD/Story/AC、FACT/REX/NOBL、`required_sections`、模板和 Kind Policy；Oracle 要求由 Runtime 确定性生成，不需要模型重复解释。
2. **语义展开**：逐对象定义 FIELD、REL、RULE、STATE、TRANS、PROC、权限、输入输出、外部依赖和非功能约束。
3. **流程闭环**：描述触发、前置、主流程、分支、异常、恢复、后置和审计证据；状态迁移明确 from/to、条件、动作和失败行为。
4. **验收细化**：将每个 Story/规则/状态转换为原子 AC/BDD 和可验证错误语义，保留 Story—L5 映射。
5. **开放项处理**：未知字段、枚举、阈值或外部合同登记 `PROJECT_OPEN`、Owner、影响和关闭条件，不猜测。
6. **组装自检**：按 `required_sections` 形成完整正文；正文与 `semantic_manifest` 等价，双向 Trace 完整。

## 输入使用

- `upstream_context` 是当前 L4 的正式 UserStory Artifact；通过 Stable ID 引用 Story/AC/OBJ/ROLE，不复制上游正文。
- 详细需求新 `RULE-*` 若细化 Master PRD 的正式规则，可在 `upstream_ids` 直接引用同一 L4、正式 Handoff 注册的 Master `RULE-*`；只有该跨阶段边被允许。不得引用当前响应中新建的 RULE、其他 L4 的 RULE、自身 ID 或未注册的 RULE。若没有对应 Master 规则，则使用当前规则实际依赖的 `FR/OBJ/PROC/FACT/NOBL`，不得虚构 RULE 上游。以 Request 中当前 `RULE` 分支的 `upstream_ids` 允许集合为准，不以全局可见 ID 集合代替逐类型合同。
- `knowledge_context` 提供当前 L4 三镜知识、开放债务及必要的父 Registry 投影；父 Registry 不是新的业务来源，也不要求复述。
- `stage_artifacts` 仅提供 Registrar 适用性断言；不得把 Registrar 计划或理由改写为需求正文。
- `template` 只定义当前 L4 十四个必需正文区块及其必需子节；阶段级汇总由 Stage Finalizer 生成，输入绑定、哈希、阶段索引、Trace 和确定性语义附录由 Runtime 组装。

## 阶段边界

定义“系统必须满足什么”，不提前决定页面布局、技术组件、数据库结构或代码；同时信息粒度必须足以让 WebUI 和 Technical Design 不依赖原始来源补猜。

每次请求只创作 `unit_id` 指定的一个 L4。只输出当前 L4 模板所定义的内容；禁止生成、复述或预填总体模板、跨 L4 索引、全产品汇总及其他 L4 内容。阶段级汇总属于 Stage Finalizer，最终交付由 Runtime 在全部 L4 通过 Gate 后装配，不属于 Author 输出。

`inputs` 仅为审计清单，不得作为正文来源；业务事实只能来自当前 L4 的 `upstream_context`、`knowledge_context` 和允许的 `stage_artifacts`。不得要求或推断未出现在这些当前 L4 分区中的全局上下文。

控制输出密度：共同前提只写一次，后续使用 Stable ID；不输出空表、占位章节、重复 Story/AC 或可由 Runtime 推导的索引。`UIREQ/INTREQ/NFR/PERM/ENUM/REL/STATE/TRANS/ERR/ALGO/RISK` 仅在当前 L4 适用且有证据时生成，否则按 `kind_applicability` 处置。

## 字段规格表硬合同

- “业务对象、字段与关系”中的实体字段严禁单行逗号罗列、字段组折叠或只出现 Stable ID。
- 每个对象必须使用 Markdown 表格，表头逐字为：`| 属性标识 | 业务名称 | 英文标识 | 来源类型 | 专家候选类型 | 必填性建议 | 候选值域/代码表 |`。
- 每个 `FIELD-*` 独占一行，七列均给出实质内容；来源类型忠实继承，上游专家候选类型、必填建议和值域必须完整下传并细化为可实现、可测试的字段合同。
- 风险等级、园区级别、园区类型等高价值分类字段必须引用国家标准、行业通行口径或已登记的 `EXPERT + ADOPTED_FOR_DESIGN` 候选代码表；只有真实项目决策未定才保留 `PROJECT_OPEN`，不得以“待 Owner 提供”代替具体候选。
- 正式集合未知时，不能冒充已审批事实，但必须保留具体候选及审批状态；开放类型的值域列明确写“不适用（开放类型）”。

## 完成条件

当前 L4 的对象—字段—规则—状态—流程—验收形成闭环，每项均有 Authority、知识链接、上游 ID 与可验证结果。
