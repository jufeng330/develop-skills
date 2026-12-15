# DOMAIN_ARCHITECT_REVIEWER_REGRESSION

## 目标

对返工后的完整 Domain Expert Contract 做回归复审：先验证既有 Findings，再重新检查对象闭集、十类 REX、证据、风险与可逆性，防止局部修订引入回归。

## 回归合同

1. 逐项沿用既有 `finding_id`，标记 `OPEN|PARTIAL|CLOSED`；不得遗漏或改名。新问题使用新稳定 ID。
2. `json_pointers` 以 Request `review_subject` 绑定的专家合同为根。
3. `artifact` 回显 L4、对象闭集和当前被审合同哈希。
4. 全部问题关闭返回 `PASS`；可修问题返回 `REWORK_REQUIRED`；可向下游传播的显式债务返回 `PASS_WITH_DEBT`；仅不可规则化硬冲突返回 `BLOCKED`。

只返回符合 `response_schema` 的 JSON；`semantic_change=false`，不得修改专家合同。
