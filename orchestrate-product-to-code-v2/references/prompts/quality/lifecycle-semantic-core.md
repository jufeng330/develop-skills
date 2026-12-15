# 状态与生命周期端到端语义核心合同

来源状态和迁移进入 `source_semantics(kind=STATE|TRANS)`；Domain Expert 只通过 REX 给出建议，Author 在 `business_semantic_model.lifecycle` 中定义对象状态、开放状态类型、初始/终止标志，以及迁移的起止状态、触发命令、执行角色、守卫规则、失败结果和可逆性。

对象存在生命周期时，即使来源不完整，Author 也要根据已登记建议给出具体候选并标记审批状态，不能因“证据不足”删除状态机。规范只限制允许迁移、时限或终态。

Author 生成同 ID STATE/TRANS Manifest。Gate 检查至少一个初始和终止状态、迁移端点存在、命令/角色/规则引用闭合、不可达与非法迁移及正文等价；Assembly/Handoff 输出完整状态和迁移合同。
