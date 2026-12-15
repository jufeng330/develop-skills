# 业务参与者、角色与权限端到端语义核心合同

来源角色进入 `source_semantics(kind=ROLE)`；Domain Expert 只通过 REX 给出建议，Author 在 `business_semantic_model.role` 中定义角色名称、开放参与者类型、职责、允许/禁止命令、数据范围、代理策略和职责分离约束。

角色适用时不得只给名称。来源未写权限时，Author 根据已登记建议给出具体候选并标记审批状态；规范叠加禁止权限、强制分权和数据范围。Author 生成同 ID ROLE Manifest；流程步骤、命令、迁移和恢复必须引用正式 ROLE。下游 PERM 只能投影该合同，不得重新猜测。

Gate 检查职责非空、允许/禁止行为不冲突、数据范围具体、引用闭合及正文/Manifest/模型等价；Assembly/Handoff 不得摘要掉权限边界。
