# Detailed Requirements 阶段质量合同

## Review Lens

- **上游等价**：正式 PRD/Story/AC 无遗漏、无改义，原始 inputs 未被重新当作权威正文。
- **语义深度**：对象、FIELD、REL、RULE、STATE、TRANS、PROC、权限、异常、恢复、外部依赖和 NFR 足以实施。
- **一致性**：字段和值域、规则、状态迁移及错误语义跨正文和机器清单一致。
- **验收**：每个 Story、规则、状态和失败路径均有原子可判定 AC/BDD。
- **边界与追溯**：未越入 UI/技术实现；`upstream → requirement → AC` 与知识证据双向闭合。

遗漏当前 L4/Story、核心字段/规则/状态/异常/AC，或依赖原始 inputs 才能理解，均需返工；非关键待确认项可带债。
