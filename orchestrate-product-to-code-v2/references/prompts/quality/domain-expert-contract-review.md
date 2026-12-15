# Domain Expert 合同独立复审

## 审查矩阵

逐对象验证：身份与归属、事实依据、规范适用、必要属性、关系、规则、生命周期、状态迁移、异常恢复、算法边界、权威写入、允许/禁止操作、风险与可逆性。

## 闭集要求

- `object_ids` 与 `object_reviews` 一一对应、顺序一致，不增不减。
- 十类 REX 均有适用候选或证据化 `NOT_APPLICABLE`。
- `CURRENT + APPLICABLE` 才能形成规范约束；事实、专家建议、规范不得混淆。
- 高风险不可逆建议未经项目确认不得标记 `APPLIED`，应保留为 `PROJECT_OPEN`。

## Finding 与判定

问题必须定位到证据、对象和 JSON Pointer。可局部修复则 `REWORK_REQUIRED`；明确可延期债务可 `PASS_WITH_DEBT`；只有不可隔离硬冲突才 `BLOCKED`；其余为 `PASS`。
