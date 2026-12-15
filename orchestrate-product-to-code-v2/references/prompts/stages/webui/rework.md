# WebUI 阶段返工约束

只修复 Findings 指定的原型、页面、区域、控件、动作、字段、状态、组件合同、API 绑定或测试；同步维护 UI Trace 与语义清单。不得改变上游业务语义、扩大 Scope Handling 或补造接口。

每个 Finding 必须按 `PROTOTYPE | DETAIL | CROSS_LAYER` 处理：原型修改必须复核并更新受影响的详细 UI；详细 UI 不得静默改变冻结原型；跨层 Finding 必须同时关闭原型锚点与详细 PAGE/ACT/TEST 的差异。保留原 Reviewer 结论和证据，不重写未受影响页面、组件或业务事实；如变更任务目标或业务规则，停止本地返工并登记上游开放项。
