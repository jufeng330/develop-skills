# develop-skills

本仓库用于沉淀和管理研发工程化 Agent Skills。当前收录核心编排技能 **`orchestrate-product-to-code-v2`**（v0.6.5）。

---

## `orchestrate-product-to-code-v2` 简介

`orchestrate-product-to-code-v2` 是一个**自包含的产品到代码（Product-to-Code）全链路编排器**，用于按正式阶段创建、更新、验证或恢复从需求到全栈集成的各类研发交付物。

### 核心设计理念

- **主控与 AI 语义分离**：主控与 Python Runtime 仅负责状态调度、请求生成、确定性装配与门禁验收（Python 模型调用预算固定为 0），不直接进行 AI 语义创作或代写业务内容。
- **确定性边界与可信执行**：
  - 所有原始信封、Request、Gate 与哈希收据不可篡改，每个角色实例最多接受一个响应。
  - 上游经人工审批冻结后生成的 `handoff.json` 作为下游唯一权威输入。
  - 代码与集成阶段通过绑定 `code-execution-contract` 在受限 Git Worktree 内执行，并由 Runtime 独立运行构建、测试、静态检查、安全与迁移命令后验证，不采信模型自报的构建或测试结论。
- **紧凑传输与零模型投影**：
  - `DOMAIN_EXPERT` 使用紧凑 Markdown 传输协议（`DOMAIN_EXPERT_COMPACT_MARKDOWN_V1`），由 Runtime 确定性还原并校验冻结来源属性闭集。
  - `KNOWLEDGE_REGISTRAR` 默认采用零模型确定性投影（`deterministic-master-with-delta` / `deterministic-inherit-with-delta`），仅在出现阻断或证据不闭合时回退 Delta Agent。
- **可恢复与不可变账本**：并发失败、阻断或返工均按 Request ID 登记在不可变账本中，所有修复重签均绑定原哈希，不静默覆盖既有证据。

---

## 9 阶段流水线与拓扑

流水线按固定 9 个阶段推进，一次仅加载当前 Stage Profile（位于 `orchestrate-product-to-code-v2/config/stages/`）：

```mermaid
flowchart LR
    S1["1. master-prd"] --> S2["2. userstory"]
    S2 --> S3["3. detailed-requirements"]
    S3 --> S4["4. webui"]
    S3 --> S5["5. technical-design"]
    S3 --> S6["6. operations-manual"]
    S4 --> S8["8. web-frontend-code"]
    S5 --> S7["7. spring-cloud-code"]
    S5 --> S8
    S7 --> S9["9. fullstack-integration"]
    S8 --> S9
```

| 阶段序号 | 阶段名称 | 说明 | 上游依赖 |
| :---: | :--- | :--- | :--- |
| 1 | `master-prd` | 主产品需求文档（含来源盘点、领域对象闭集与知识登记） | 已批准来源资料 |
| 2 | `userstory` | 用户故事拆解 | `master-prd` |
| 3 | `detailed-requirements` | 详细功能与业务规则需求 | `userstory` |
| 4 | `webui` | Web UI 交互与界面原型规范（与技术设计并行分叉） | `detailed-requirements` |
| 5 | `technical-design` | 技术架构与服务/数据设计（与 WebUI 并行分叉） | `detailed-requirements` |
| 6 | `operations-manual` | 操作说明书（独立并行文档交付分支） | `detailed-requirements` |
| 7 | `spring-cloud-code` | Spring Cloud 后端代码实现（可信代码执行边界） | `technical-design` |
| 8 | `web-frontend-code` | Web 前端代码实现（绑定 `VUE3_TYPESCRIPT_VITE_VITEST_PLAYWRIGHT` 基线） | `webui` + `technical-design` |
| 9 | `fullstack-integration` | 全栈联调与集成验证（可信代码执行边界） | `spring-cloud-code` + `web-frontend-code` |

---

## 流程策略与门禁

新会话默认策略：
- **`role_flow`**：`author-only`（默认），可选 `author-reviewer`、`author-reviewer-rework`（`max_reworks` 默认 `1`）。
- **`knowledge_review_flow`**：`expert-only`（默认：`DOMAIN_EXPERT → 确定性 KNOWLEDGE_REGISTRAR`），可选 `expert-reviewer`。
- **`completion_policy`**：`pass-or-debt`（默认，非 P0 软质量问题可登记 `PASS_WITH_DEBT`），可选 `strict`。
- **`max_concurrency`**：`3`（支持 `1..32` 独立 L4 单元并行）。
- **不可转债务的硬约束**：硬门禁、P0 缺陷、Schema 校验失败、哈希不一致、来源权威越界、法规/安全阻断及验收阻断均不得转为债务。

---

## 目录结构

```text
orchestrate-product-to-code-v2/
├── SKILL.md                  # Skill 入口定义与核心协议说明
├── cli/
│   └── ptc.py                # 唯一公共 CLI 入口
├── config/stages/            # 9 个阶段的独立 YAML 配置
├── contracts/                # 内容继承清单、质量合同、语义类型与 Feature 覆盖合同
├── references/               # 架构治理、阶段驱动协议、可信代码执行合同与 Prompt 集合
├── runtime/                  # 状态机、门禁引擎、紧凑映射、知识投影、追溯与确定性装配
├── schemas/                  # 执行、语义、评审与交付 JSON Schema
├── scripts/                  # Host 适配脚本（agent_host_adapter / code_agent_host_adapter / codex_cli_host 等）
├── assets/templates/         # 阶段正式模板与确定性装配壳
└── compatibility/            # 旧版 CLI/Schema 到 v2 的单向兼容投影
```

---

## 快速开始与常用命令

以下命令均在 `orchestrate-product-to-code-v2/` 目录下执行。

### 1. 语义阶段标准工作流

```bash
# 1) 初始化阶段会话
python3 cli/ptc.py init --session <session_dir> --stage master-prd --units L4-001,L4-002

# 2) 事件驱动调度（默认原生子 Agent 模式；可选 --agent-mode codex-cli 或 external）
python3 cli/ptc.py drive --session <session_dir> [--agent-mode codex-cli]

# 3) Master PRD 前置链：来源盘点人工确认（冻结 FACT→OBJ 与规范适用性）
python3 cli/ptc.py approve-inventory --session <session_dir> --approver <owner> --comment <text>

# 4) 回传单个 Agent 完成响应
python3 cli/ptc.py complete-agent --session <session_dir> --request-id <REQ-...> --response <response.json>

# 5) 确定性装配候选交付物
python3 cli/ptc.py assemble --session <session_dir>

# 6) 人工审批交付并生成正式 handoff.json
python3 cli/ptc.py deliver --session <session_dir> --candidate-sha256 <sha256> --decision PASS|PASS_WITH_DEBT --approver <owner> [--publish]
```

### 2. 单请求 Host 适配与验收

```bash
# 生成标准化 Host 调用输入
python3 scripts/agent_host_adapter.py prepare --request <request.json> --output <invocation.json>

# 解包校验并生成正式 Response
python3 scripts/agent_host_adapter.py unwrap --request <request.json> --envelope <envelope.json> --output <response.json>

# 验收响应并执行对应阶段 Local Gate
python3 cli/ptc.py accept --session <session_dir> --response <response.json>
```

### 3. 代码与集成阶段（可信代码执行）

```bash
# 初始化代码阶段（需绑定 code-execution-contract.json）
python3 cli/ptc.py init --session <session_dir> --stage spring-cloud-code --units TASK-001 --code-execution-contract <contract.json>

# 准备单个代码任务请求
python3 cli/ptc.py prepare-code --session <session_dir> --unit TASK-001

# 验收代码任务结果（Runtime 独立比对 Git 变更集并执行构建/测试/安全等命令）
python3 cli/ptc.py accept-code --session <session_dir> --result <code-task-result.json>
```

### 4. 状态查询与异常恢复

```bash
# 查看会话四正交维度状态
python3 cli/ptc.py status --session <session_dir>

# 重签失败请求 / 重放门禁 / 登记阻断债务
python3 cli/ptc.py reissue --session <session_dir> --request-id <REQ-...> [--after-skill-fix] --reason <reason>
python3 cli/ptc.py replay-gate --session <session_dir> --unit <UNIT> --reason <reason>
python3 cli/ptc.py accept-debt --session <session_dir> --unit <UNIT> --reason <reason>
```

---

## 更多参考文档

- [SKILL.md](orchestrate-product-to-code-v2/SKILL.md)：编排器总览与执行入口
- [架构与治理细则](orchestrate-product-to-code-v2/references/architecture-and-governance.md)：流程拓扑、AI 与确定性边界、全量命令行参考
- [阶段驱动协议](orchestrate-product-to-code-v2/references/stage-driver.md)：`ptc drive` 调度与 Host 鉴权协议
- [可信代码执行合同](orchestrate-product-to-code-v2/references/code-execution-runtime.md)：代码阶段工作树、命令向量与技术基线校验规范
