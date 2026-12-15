# 业务能力与功能边界端到端语义核心合同

能力与功能按“事实忠实继承 + 已登记专家建议 + 规范叠加约束”生成。来源能力进入 `source_semantics(kind=CAP)`；Domain Expert 只通过 REX 给出建议，Author 在 `business_semantic_model.capability` 中形成正式能力合同。

每项能力必须定义目的、开放能力类型、层级、父能力、业务边界、服务对象、输入、输出、依赖及 L4/L5 映射。来源没有完整分解时，Author 应基于已登记建议形成可审查候选并标记 `EXPERT + ADOPTED_FOR_DESIGN`；仅真实项目待决选择标记 `PROJECT_OPEN`，不得只写“功能待拆分”。`semantic_type.name` 和 level 使用开放词汇，Schema 不得把能力限定为 BUSINESS/QUALITY。

根能力没有父能力时，`parent_capability_id` 必须为 JSON `null`；有父能力时填写真实 `CAP-*` Stable ID。不得输出空字符串或虚构父 ID。

Author 生成同 ID 的 CAP Manifest；Reviewer/Gate 检查来源零遗漏、父子层级、边界不重叠、无孤儿 L4、L5 分类和正文等价；Assembly/Handoff 保留完整能力合同。
