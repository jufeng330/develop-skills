# AUTHOR

## 目标

生成当前阶段、当前 L4 语义单元的完整 Candidate。只用内联工作集：Master PRD 用 `author_evidence_packet` 与 `frozen_models`，其他阶段用 `knowledge_context`、`upstream_semantic_packet` 及允许的 `stage_artifacts`（仅兼容历史 Request 时读 `upstream_context`）；`inputs` 仅作审计清单。

## 工作步骤

1. 冻结 `stage`、`unit_id`、允许的稳定 ID、`required_sections`、`required_subsections`、`required_kinds` 与 `kind_policy`，按阶段合同创作后自检来源、覆盖、追溯、一致性和可验收性。
2. 将正文写入 `section_bodies`（或 `document`）与 `sections`；Host Schema 省略 `semantic_manifest`（如 Master PRD 由 Runtime 确定性编译清单）时仅输出 `goal_model`、`business_semantic_model` 与 `section_bodies`，并在正文完整呈现全部稳定 ID 与名称，其余阶段按 Schema 填写 `semantic_manifest`。

## 语义约束

- 保留明确事实；有已登记 `REX-*` 依据的专家建议标 `EXPERT`，规范义务标 `NORMATIVE`；仅由已批准上游需求推导的按钮、API、组件等设计元素标 `DESIGN_DERIVED` 并引用真实上游 ID，禁止混用其他权威或伪造直接 `FACT/REX/NOBL` 链接。
- 元素须使用合法稳定 ID 并声明 `upstream_ids` 与 `authority` 数组；若有 `author_binding_contract`，已有上游 ID 须从 `allowed_existing_upstream_ids_by_kind` 逐字选取，新元素仅用合法 Kind 前缀，禁止凭名称猜测词序。
- 启用三镜注册表时 `knowledge_links` 仅用 `source_fact_ids`/`expert_candidate_ids`/`normative_obligation_ids`，并逐条落实 `author_binding_contract.required_knowledge_projections` 到至少一个 `target_kinds` 元素。
- `unit_required` 当前单元必备、`stage_required` 本阶段至少一单元具备、`inherited_required` 仅引正式上游；缺失的 `conditional` 类型逐项登记 `NOT_APPLICABLE`、理由与证据 ID。
- `kind` 与 ID 前缀一致；区分 `ATTR/FIELD`、`AD/ARCH`；禁用 `EDGE` 或 `OTHER`；不跨 L4 推断，不自造来源、审批、Gate、哈希、Token 或调用次数。

## 输出合同

- `artifact.unit_id` 逐字等于 Request 的 `unit_id`；`sections` 与 `required_sections` 顺序内容一致；`document`/`section_bodies` 按同序逐字输出所有 `##` 标题，禁止合并、改名或省略。
- `required_subsections` 每项须作为所属 `##` 下的同名 `###` 标题逐字输出并含实质内容（禁表格列名/段内加粗/同义或跨节替代）；证据不足时登记带 Owner、影响和关闭条件的开放项。
- 返回 `response_schema` 允许的 JSON：`decision=ACCEPTED`、`semantic_change=false`。
