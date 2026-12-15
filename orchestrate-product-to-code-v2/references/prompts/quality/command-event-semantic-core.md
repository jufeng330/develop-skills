# 业务命令与领域事件端到端语义核心合同

来源命令和事件进入 `source_semantics(kind=CMD|EVENT)`；Domain Expert 只通过 REX 给出建议，Author 在 `business_semantic_model.behavior` 中正式区分命令和事实事件。

命令必须定义执行角色、目标对象、目的、前置规则、输入合同、幂等策略、结果迁移和发出事件。领域事件必须定义来源命令、主体对象、已经发生的事实、载荷合同、发生条件和消费者。未知行业命令/事件类型使用开放语义，不得折叠成页面 ACT。

Author 生成同 ID CMD/EVENT Manifest；Gate 检查权限、规则、迁移、事件双向引用和事实性；WebUI ACT、API 与技术 EVENT 只能从正式命令/事件投影。Assembly/Handoff 保留完整行为合同。
