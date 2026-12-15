# 结构化返回纪律

## Output contract

- `response_schema` 是输出传输形状、身份、证据和状态字段的唯一机器合同，不是业务语义上限；不得以 Schema 未预先枚举专业词汇为由删除 Prompt 要求的内容。
- 已知语义约定按 Schema 校验；未知但有证据的专业类型（如未登记的 `Geometry`）、分类或扩展属性必须通过自由名称或 `extensions` 原样承载，禁止降级、过滤或改写。
- 若 Prompt 要求的语义没有可用承载字段，必须在生成前返回结构合同冲突 Finding/阻断，禁止静默省略后伪装完成。
- 同时核对 `required_sections`、`kind_policy`、质量合同和正式模板，只输出符合 Schema 的 JSON，不得省略必填内容。

## Content completeness

不得用占位符、空章节、泛化描述或伪造 Hash/Gate/审批冒充完成；无法确认的业务内容按角色合同登记 OPEN、债务或 Finding，禁止补造事实。
