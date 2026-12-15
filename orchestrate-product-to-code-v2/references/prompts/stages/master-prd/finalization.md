# Master PRD 阶段级定稿合同

按 Host Schema 输出全部冻结章节的 `artifact.section_bodies`，每节都须有实质内容；Runtime 按 Response Schema 的固定顺序装配 `artifact.document` 与 `artifact.sections`。优先读取 `master_finalizer_summary_packet.l4_summary_cards` 与 `stage_debt` 形成阶段综述；旧版 Request 若仍提供完整 `stage_context` 或要求直接输出正文，则按该 Request 的冻结 Schema 执行。

只生成以下阶段级内容：文档控制与阅读说明；项目背景、范围与建设依据；业务目标与成功信号；干系人、用户角色与业务场景；As-Is；痛点；To-Be；业务能力与功能架构；合规、硬件与数据边界；风险、外部依赖与开放项；验收、追溯与交付清单；业务术语。

约束：

- 逐项引用已验收 L4、Stable ID 或来源 ID；证据不足则保留既有 OPEN/债务，不得推断新事实。
- 不复述所有 L4 正文，不生成对象/规则/语义/追溯表。
- 禁止页面布局、页面功能与交互、控件、按钮、产品操作说明、API、数据库和部署设计。
- As-Is 与 To-Be 必须分离；不得把目标流程伪装成当前事实。
