# 业务异常与恢复端到端语义核心合同

来源异常与恢复进入 `source_semantics(kind=BEXC|RECOVERY)`；Domain Expert 只通过 REX 给出建议，Author 在 `business_semantic_model.exception_recovery` 中形成正式异常与恢复合同。

异常必须定义来源流程/步骤、检测条件、业务影响、严重度、可恢复性、恢复引用和升级路径。恢复必须定义开放策略类型、重试策略、补偿动作、人工接管角色、结果状态、完成条件和审计要求。不能只写“提示用户重试”或“人工处理”。

Author 生成同 ID BEXC/RECOVERY Manifest；Gate 检查每个异常有检测与处置、恢复后的状态明确、不可恢复项有升级路径，以及流程/步骤/角色/状态引用闭合。下游 ERR 和操作手册只能投影正式合同。
