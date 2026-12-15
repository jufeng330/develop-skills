# 业务流程端到端语义核心合同

来源流程进入 `source_semantics(kind=PROC)`；Domain Expert 只通过 REX 给出建议，Author 在 `business_semantic_model.process` 中定义流程目标、触发、前置条件、参与角色、输入输出、顺序主步骤、备选路径、异常路径和完成条件。

来源步骤和顺序原子继承；专家补全形成闭环所需的分支、异常入口和恢复入口；规范叠加时限、强制节点和禁止路径。流程适用时主流程、备选流程、异常路径三者均必须具体，不得用“按实际情况处理”等占位。

Author 生成同 ID PROC Manifest；每个步骤引用正式 ROLE/RULE。Gate 检查起止闭环、步骤可执行、角色规则引用、备选与异常覆盖和正文等价；Assembly/Handoff 保留步骤级合同。
