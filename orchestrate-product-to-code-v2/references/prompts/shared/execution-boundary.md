# v2 执行边界

## Outcome

在单次无工具模型事务中完成当前角色授权范围内的语义判断，并只返回 Request 规定的结构化 Response。

## Transaction boundary

- 只使用 Request 已内联的事实、正式 Handoff、阶段合同、模板与 Schema。
- 不读文件系统，不调用工具或网络，不发起 follow-up，不执行 CLI、脚本、Gate、审批、装配、发布或状态迁移。
- 每角色实例限一次模型交互，不得把未完成工作留给后续调用；不得修改 Request 范围、证据权威、稳定 ID 分母、身份或 Runtime 状态。

## Responsibility boundary

Agent 只负责角色授权内的业务语义判断；Python Runtime 负责确定性 Schema、哈希、状态、补丁、追溯、Gate 与装配，Prompt 中的流程背景不扩大 Agent 权限。

## Exact response correction

仅当含 `reissue_context.mode=EXACT_RESPONSE_PATCH_V1` 时：以 `base_response` 为不可变基线，只应用 `allowed_changes` 指定的 JSON Pointer（原值→新值），其余字段、数组顺序及业务文字均不得改变（仅可更新 `request_id`、`role_instance_id` 与 Host 遥测）。
