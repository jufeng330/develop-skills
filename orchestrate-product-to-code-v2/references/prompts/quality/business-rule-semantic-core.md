# 业务规则与决策端到端语义核心合同

来源规则进入 `source_semantics(kind=RULE)`；Domain Expert 只通过 REX 给出建议，Author 在 `business_semantic_model.rule` 中形成正式规则合同。每条规则必须包含开放规则类型、适用对象、触发、条件、决策、成功结果、失败结果、优先级、冲突策略和错误提示。

事实规则原子继承；缺失但业务闭环必需的判断由专家补全；法规只叠加效力、禁止、阈值和适用范围。`PROJECT_OPEN` 必须包含完整候选，不能只写“规则待确认”。

Author 生成同 ID RULE Manifest；流程、迁移和命令引用正式规则。Gate 检查条件—决策—结果闭环、冲突处置、来源和规范权威及正文等价；Assembly/Handoff 保留完整决策合同。
