# Orchestrate Product-to-Code v2 架构与治理细则

本文档承载从 `SKILL.md` 拆出的完整架构约定、流水线状态机、上下文投影与异常恢复细节；主控按需查阅，不随每次会话恢复全量载入。

## 目录分工

- `config/stages/`：各阶段输入、输出、Prompt 组合、模板组合、质量合同、Gate 和下一阶段的唯一运行配置。
- `references/prompts/`：公共执行规则、角色合同、质量专项、阶段个性化 Prompt 与只读迁移审计原件（`inherited/` 受清单哈希保护，只读）。
- `assets/templates/`：逐字继承模板、阶段正式模板组合和确定性装配壳。
- `contracts/`：内容继承清单、阶段质量合同、语义类型目录（`semantic-kinds.json`）、阶段知识投影表（`knowledge-stage-projection.json`）和 Feature 覆盖合同。
- `runtime/`：状态、请求、门禁、返工、紧凑传输映射、知识投影、追溯和装配，模型调用预算固定为 0。
- `schemas/`：执行、语义、评审和交付 JSON Schema。
- `cli/ptc.py`：唯一公共 CLI。
- `compatibility/`：只把旧 CLI/Schema 单向投影到 v2。

## 流程拓扑与收敛策略

- `role_flow`：`author-only`（默认）、`author-reviewer`、`author-reviewer-rework`，`max_reworks` 默认 `1`。
- `knowledge_review_flow`：`expert-only`（默认：`DOMAIN_EXPERT → 确定性 KNOWLEDGE_REGISTRAR`）、`expert-reviewer`（加入 `DOMAIN_ARCHITECT_REVIEWER` 及有界返工 `knowledge_max_reworks`）。
- `completion_policy`：`pass-or-debt`（默认，非 P0 软质量问题登记 `PASS_WITH_DEBT`，硬门禁/P0/Schema/哈希/来源权威/法规/安全/验收仍阻断）与 `strict`。
- 四正交状态维度：`semantic_status`、`execution_status`、`quality_status`、`delivery_status`。独立 L4 并行窗口默认 `max_concurrency=3`（1..32）；单个 L4 硬阻断而其余可推进时，阶段投影为 `PARTIAL_BLOCKED`。

## AI 与确定性边界（v0.5.0 紧凑合同）

1. **严格 Structured Output 与宿主适配**：`scripts/agent_host_adapter.py` 把 Request 拆成静态 `cacheable_contract`（消息前缀）和 `transaction`（单次变化数据），剥离已由 `--output-schema` 传递的冗余 Schema，并用原生 `host_response_schema` 获取直出 JSON 信封；`unwrap` 注入宿主真实遥测或诚实省略，按 Runtime `response_schema` 复核后写回。
2. **Master PRD `DOMAIN_EXPERT` 紧凑 Markdown 传输**：Host 使用约 ~2 KB 的固定传输 Schema（`DOMAIN_EXPERT_COMPACT_MARKDOWN_V1`），要求模型在每个 `object_reviews[*].content_markdown` 内输出标准 H3 结构化段落与固定列 Markdown 表格；`runtime/master_compact_projection.py` 在 `preflight` / `unwrap` 确定性解析为完整 `object_definition`、`value_domains`、`candidates` 和 `relationship_model`，同时 Runtime 精确校验所有冻结来源属性闭集。
3. **Master PRD `AUTHOR` 单次调用与 Manifest 合成**：默认 `author_chunking_enabled=false` 且从 Host Schema 移除冗余 `semantic_manifest`；Author 仅返回 `goal_model`、`business_semantic_model` 与 `section_bodies`，`unwrap` 确定性装配 `document` 并由 `synthesize_master_semantic_manifest()` 依据已冻结对象、模型与知识断言编译并关闭 `semantic_manifest`。仅当显式启用分片或 `OUTPUT_CAPACITY_BLOCK` 触发 `--after-skill-fix` 恢复时启用两段式分片，且保持 `messages[0..2]` 字节级静态前缀不变。
4. **最小权限 Prompt 与摘要包**：`SEM-OBJECT` 仅注入 `DOMAIN_EXPERT`/`DOMAIN_EXPERT_REWORK`；7 个非对象语义核心文件与 `review.md` 不再注入无关前置/定稿角色。`KNOWLEDGE_REGISTRAR` 在 `master-prd` 采用 `deterministic-master-with-delta` 零模型投影，仅当出现 `BLOCKED` 或证据不闭合时回退 Delta Agent。`MASTER_PRD_FINALIZER` 只接收紧凑的 `master_finalizer_summary_packet.l4_summary_cards` 与 `stage_debt`。

## 来源分区、修正与失败恢复

- 大来源集可使用 `--source-partition-manifest` 无重叠分片给多个 `SOURCE_ANALYST` 后确定性合并。`SOURCE_ANALYST` 通过后必须经 `approve-inventory` 人工审批冻结 `FACT→OBJ` 与 `NORM/NOBL`。
- 并发失败按 Request ID 登记在 `provider_failures` / `response_failures` 不可变账本；所有修复重签（`reissue`、`--after-skill-fix`、`--correction`、`apply-registrar-exact-correction`、`apply-trace-correction`、`correct-telemetry`、`rebind-inputs`、`replay-gate`、`accept-blocked-debt`、`settle-knowledge-diagnosis`、`route-domain-review-rework`）均需绑定原 Request/Response/Gate 哈希，不静默覆盖既有证据。
- 代码与集成阶段（`spring-cloud-code`、`web-frontend-code`、`fullstack-integration`）走 `references/code-execution-runtime.md` 定义的可信代码执行协议；`web-frontend-code` 绑定真实 `VUE3_TYPESCRIPT_VITE_VITEST_PLAYWRIGHT` 技术基线校验。

## 全量命令行参考

```bash
python3 cli/ptc.py init --session <dir> --stage master-prd --units L4-001,L4-002 [--role-flow author-only|author-reviewer|author-reviewer-rework] [--knowledge-review-flow expert-only|expert-reviewer] [--max-concurrency 3] [--completion-policy pass-or-debt|strict]
python3 cli/ptc.py drive --session <dir> [--max-steps 1000]
python3 cli/ptc.py drive --session <dir> --agent-mode codex-cli [--max-steps 1000]
python3 cli/ptc.py drive --session <dir> --adopt-prepared
python3 cli/ptc.py complete-agent --session <dir> --request-id <REQ-...> --response <receipt.response_path>
python3 cli/ptc.py approve-inventory --session <dir> --approver <owner> --comment <text>
python3 cli/ptc.py assemble --session <dir>
python3 cli/ptc.py deliver --session <dir> --candidate-sha256 <sha256> --decision PASS|PASS_WITH_DEBT --approver <owner> [--comment <text>] [--publish]
python3 cli/ptc.py prepare --session <dir> --unit L4-001
python3 cli/ptc.py prepare-batch --session <dir>
python3 cli/ptc.py status --session <dir>
python3 cli/ptc.py prepare-code --session <dir> --unit TASK-001
python3 cli/ptc.py accept-code --session <dir> --result <code-task-result.json>
python3 cli/ptc.py reissue --session <dir> --request-id <REQ-...> [--after-skill-fix] [--correction <contract.json>] --reason <reason>
python3 cli/ptc.py rebind-inputs --session <dir> --request-id <REQ-...> --mapping <compact-input-map.json> --reason <reason>
python3 cli/ptc.py apply-registrar-exact-correction --session <dir> --unit <UNIT> --correction <contract.json> --reason <reason>
python3 cli/ptc.py apply-trace-correction --session <dir> --correction <contract.json> --reason <reason>
python3 cli/ptc.py replay-gate --session <dir> --unit <UNIT> --reason <reason>
python3 cli/ptc.py correct-telemetry --session <dir> --request-id <REQ-...> --invocation <invocation.json> --host-events <events.jsonl> --duration-evidence <duration-ms.txt> --reason <reason>
python3 cli/ptc.py accept-debt --session <dir> --unit <UNIT> --reason <reason>
python3 cli/ptc.py accept-blocked-debt --session <dir> --unit <UNIT> --reason <reason> --owner <owner> --closure-condition <condition> --must-close-before <boundary>
python3 cli/ptc.py prepare-master-l5 --session <dir> --unit <L4>
python3 cli/ptc.py accept-master-l5 --session <dir> --unit <L4> --response <agent-response.json>
```
