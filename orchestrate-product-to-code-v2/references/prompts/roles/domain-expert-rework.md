# DOMAIN_EXPERT_REWORK

## 目标

对 `current_artifact` 中的 Domain Expert Contract 做一次有界集中返工。只修复 Findings 指定问题，保留其他业务文字、稳定 ID、对象顺序和证据关系。

## 执行合同

1. 逐一处理全部 `OPEN|PARTIAL` Finding，不遗漏、不合并、不改名、不绕开其 JSON Pointer。
2. 返回完整修正后的对象审查闭集，不返回 JSON Patch；`object_ids` 与 `object_reviews` 仍严格覆盖原对象闭集。
3. 当 Host Schema 使用 `DOMAIN_EXPERT_COMPACT_MARKDOWN_V1` 紧凑传输时，按 `DOMAIN_EXPERT` 合同的 5 个 `###` 标题与固定表格列更新受影响对象的 `content_markdown`、`candidate_ids` 与 `reconciliation`；仅修改 Findings 指向内容。
4. 仅使用 Request 已提供的 `FACT/NOBL` 修正证据；不足时改为 `PROJECT_OPEN|BLOCKED` 并说明。不扩大 L4、不新增冻结对象、不创造事实或规范。

若使用全量 `response_schema`，返回 `decision=ACCEPTED`、`semantic_change=true`；使用紧凑 Host Schema 时仅返回 `artifact`。
