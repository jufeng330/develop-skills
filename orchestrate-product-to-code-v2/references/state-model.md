# v2 状态模型

Skill 的状态分为四个正交维度，不能把错误码当成业务状态：

| 维度 | 允许表达的内容 | 示例 |
|---|---|---|
| semantic_status | 业务语义处置 | SOURCE_FACT、EXPERT_RECOMMENDATION、DESIGN_PENDING、DESIGN_ADOPTED、PROJECT_OPEN |
| execution_status | 调度执行位置 | READY、WAITING、ACTIVE、COMPLETED、STOPPED |
| quality_status | 合同与门禁结果 | NOT_EVALUATED、PASS、PASS_WITH_DEBT、REWORK_REQUIRED、BLOCKED、FAILED |
| delivery_status | L4/阶段交付聚合 | PASS、PASS_WITH_DEBT、PARTIAL_BLOCKED、BLOCKED、READY_FOR_APPROVAL |

错误码（例如 `EXPERT_SOURCE_ATTRIBUTE_OMITTED`）只描述根因，不替代上述状态。

## Domain Expert 来源属性合同

Source Baseline 冻结后的每个 `ATTR-*` 都进入 Domain Expert Request 的
`required_source_attributes`。Python 动态 Response Schema 要求
`object_definition.attributes` 包含同一组稳定 ID；Agent 只负责填写专家语义，不能增删来源事实。

缺少来源属性是 `FAIL_HARD`，不得转为 `PASS_WITH_DEBT`。恢复必须退役旧 Request，
创建新的 Role Instance；不得改写已提交的 Response。

## 阶段聚合

在允许独立 L4 并行时，一个 L4 阻断而另一个可运行，阶段的 `delivery_status` 为
`PARTIAL_BLOCKED`；只有所有可运行路径都停止或阶段级合同失败时，阶段才是 `BLOCKED`。
