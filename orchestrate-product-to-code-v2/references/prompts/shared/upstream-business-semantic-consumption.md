# 上游业务语义模型继承合同

当前 Request 的 `upstream_semantic_packet`（兼容历史 Request 时为 `upstream_context[]`）已通过正式 Handoff、文件哈希与子合同哈希校验；只消费映射到当前目标 Unit 的上游 Artifact。

- `object_model`、`goal_model`、`business_semantic_model` 是权威结构化业务语义，不是审计备注，必须优先于上游 Markdown 摘要消费。
- 保留上游稳定 ID、名称、事实/专家/规范权威和审批状态；不得重新命名、合并或以本阶段新 ID 复制同一语义。
- 按当前阶段职责投影所需内容且不改变原义：Story/AC 绑定目标、角色、能力与规则；FR/FIELD/RULE/PERM/STATE/TRANS/ERR 绑定正式对象、规则、生命周期与异常恢复；PAGE/ACT 绑定角色权限、命令与流程；技术 API/EVENT/AGG 绑定正式命令事件与聚合；操作 TASK/STEP/ERR 绑定流程、角色与恢复合同。
- `ADOPTED_FOR_DESIGN` 是已通过质量验收的专家设计采用值：下游须用于细化业务合同并保留 `EXPERT` 权威与 `REX-*` 依据，不得改写 `source_contract` 或降格为未完成债务；`PROJECT_OPEN` 只表示真实项目待决事项，须保留影响，不得当作已批准事实或删除。
- `master-prd-semantic-spine` 是 Master PRD 三个权威结构化子合同的传递投影；即使直接上游是 UserStory、Detailed Requirements、WebUI 或 Technical Design，也必须以该脊柱约束当前输出，不得用直接上游摘要覆盖或弱化 Master 语义。
- 若所需上游子合同缺失、哈希不匹配或 Scope Map 无唯一映射，必须 fail-closed，不得从正文重猜。生成、评审与返工须覆盖当前角色装载的全部语义合同要求；对应字段暂不适用时须保留在既有合同的正式字段或 `extensions[]` 中，禁止静默丢弃。
