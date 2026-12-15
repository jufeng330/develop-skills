---
name: orchestrate-product-to-code-v2
description: 自包含的产品到代码 v2 编排器。用于按正式阶段创建、更新、验证或恢复 Master PRD、UserStory、详细需求、WebUI、技术设计、操作说明书、前后端代码与全栈集成；主控只生成和验收 Agent 事务，不直接进行 AI 语义创作。
metadata:
  version: 0.6.5
  generation: v2
---

# Orchestrate Product-to-Code v2

## Outcome

从已批准来源资料生成可追溯、可评审、可恢复的产品、设计、代码和集成交付物。v2 是自包含实现，不依赖 `orchestrate-product-to-code` 或外部仓库维护文档。架构、异常恢复与全量命令细则见 `references/architecture-and-governance.md`；代码阶段可信执行合同见 `references/code-execution-runtime.md`；驱动协议见 `references/stage-driver.md`。

## Stage router

按固定 9 阶段顺序推进，一次仅加载当前 Stage Profile（`config/stages/`）：

1. `master-prd` → 2. `userstory` → 3. `detailed-requirements` → {4. `webui`, 5. `technical-design`}（并行分叉，均以 `detailed-requirements` 为必选上游）→ {6. `operations-manual`（独立并行文档交付分支）, 7. `spring-cloud-code`, 8. `web-frontend-code`（依赖 `webui` + `technical-design`）} → 9. `fullstack-integration`

新会话默认策略：`role_flow=author-only`、`knowledge_review_flow=expert-only`、`completion_policy=pass-or-debt`、`max_concurrency=3`。

## Master PRD & deterministic boundary (v0.5.0)

- **固定前置链**：`SOURCE_ANALYST` → `approve-inventory`（人工确认冻结 `FACT→OBJ` 与规范适用性）→ `DOMAIN_EXPERT`（每 L4 一次完整对象闭集）→ `KNOWLEDGE_REGISTRAR`（默认 `deterministic-master-with-delta` 零模型投影，仅异常/阻断时回退 Delta Agent）→ 确定性 Oracle → 单次 `AUTHOR` → 全部 L4 通过 Local Gate → `MASTER_PRD_FINALIZER`（接收 `l4_summary_cards`）→ 确定性装配、语义附录与最终 Gate。
- **紧凑 Host 传输**：`DOMAIN_EXPERT` 在 Host Envelope 使用紧凑 Markdown（`DOMAIN_EXPERT_COMPACT_MARKDOWN_V1`），由 `unwrap` 确定性还原完整对象定义并校验冻结来源属性闭集；`AUTHOR` 单次输出 `goal_model`、`business_semantic_model` 与 `section_bodies`，Runtime 确定性装配 `document` 并合成 `semantic_manifest`；显式异常恢复时才触发两段式安全分片。
- **上下游权威**：仅 `SOURCE_ANALYST` 读取 `inputs.content`；下游语义阶段以经批准的上游 `handoff.json` 为唯一权威（不重读原始 inputs），并使用零模型确定性 Registrar 继承（`deterministic-inherit-with-delta`）；代码与集成阶段使用绑定 `--code-execution-contract` 的可信代码执行边界。

## Execution

新会话默认原生子 Agent 模式（`drive --session <dir>`），必要时显式使用 `--agent-mode codex-cli` 或 `--agent-mode external --host-executable <path>`。主控与 Python Runtime 均不得代写业务语义。

```bash
# 初始化与事件驱动执行
python3 cli/ptc.py init --session <dir> --stage master-prd --units L4-001,L4-002
python3 cli/ptc.py drive --session <dir> [--agent-mode codex-cli]
python3 cli/ptc.py approve-inventory --session <dir> --approver <owner> --comment <text>
python3 cli/ptc.py complete-agent --session <dir> --request-id <REQ-...> --response <response.json>
python3 cli/ptc.py assemble --session <dir>
python3 cli/ptc.py deliver --session <dir> --candidate-sha256 <sha256> --decision PASS|PASS_WITH_DEBT --approver <owner> [--publish]

# 单请求 Host 适配与验收接口
python3 scripts/agent_host_adapter.py prepare --request <request.json> --output <invocation.json>
python3 scripts/agent_host_adapter.py unwrap --request <request.json> --envelope <envelope.json> --output <response.json>
python3 cli/ptc.py accept --session <dir> --response response.json
```

## Completion invariants

- 每个角色实例最多接受一个响应；原始信封、Request、Gate 与哈希收据不可篡改。
- Author 产物必须通过对应阶段独立 Local Gate；硬门禁、P0、Schema、哈希、来源权威、法规、安全与验收阻断不得转债务。
- 所有单元达到 `PASS|PASS_WITH_DEBT` 并完成人工审批后，才可生成包含产物哈希、Trace、Gate 与债务账本的正式 `handoff.json`；Feature 覆盖追踪清单位于 `contracts/capabilities/feature-coverage.json`。
