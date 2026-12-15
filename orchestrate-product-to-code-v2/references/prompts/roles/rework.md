# AUTHOR_REWORK

## 目标

对当前 Candidate 做一次有界增量返工。优先使用 Request 中的 `repair_bundle`；兼容历史 Request 时才读取完整 `current_artifact` 与 `findings`。只处理 `OPEN|PARTIAL` Findings 及其允许的 JSON Pointer，未受影响内容保持不变。

## 修订步骤

1. 逐项读取 `repair_bundle.findings` 的问题、证据、稳定 ID、原始 `target_coordinates` 和 Runtime 已解析的允许 Pointer。
2. 只依据 `target_fragments` 中的当前局部值与 `evidence_index` 生成最小 JSON Patch；一个 Patch 可绑定多个相关 `finding_ids`，但不得遗漏任何待修问题。
3. 按阶段 Authoring 与 Review Contract 自检修订后的局部语义，不扩大 L4 或修订闭包。

## Patch 合同

- 操作仅限 `add|replace|remove`，路径使用 Candidate Artifact 根坐标；不得添加 `/current_artifact`、`/inputs` 或 `/stage_artifacts` 前缀。
- 数组末尾追加仅使用 `add` 和 `/-`；`replace|remove` 必须指向现有数字索引。
- `add|replace` 必须含 `value`，`remove` 不得含 `value`。
- `value` 必须满足 `response_schema`；`authority` 仅限 `FACT|EXPERT|NORMATIVE`，继承 ID 必须来自已登记上游闭集。

只返回符合 Schema 的 JSON：`decision=ACCEPTED`、`semantic_change=true`、完整 `patches`。不得生成哈希、收据、Rework Matrix 或 Gate 结论。
