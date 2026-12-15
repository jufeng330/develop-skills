# 来源权威、范围与追溯

## Evidence authority

- `FACT`（来源明确陈述）、`EXPERT`（可逆专家建议）、`NORMATIVE`（已核验适用的规范义务）不得互相冒充或静默覆盖；推断、设计选择与待确认事项须保留各自证据类型与处置状态。

## Unit and product scope

- 只处理 Request 的 `unit_id`、`expected_units` 和映射后的上游单元，不跨 L4 或任务单元补写语义；范围外内容仅登记为依赖、接口边界、`FUTURE` 或 `OPEN`，不得扩大 `CURRENT_PRODUCT`。
- 共享能力只描述当前单元需要的依赖与接口，不扩写其他业务域。

## Traceability

所有新增语义元素必须使用 Request 允许的稳定 ID，并通过 `authority`、`upstream_ids` 及适用的 `knowledge_links` 追溯到当前单元有效证据；无法建立追溯时保持 OPEN 或按角色合同报告问题，不得猜测来源。
