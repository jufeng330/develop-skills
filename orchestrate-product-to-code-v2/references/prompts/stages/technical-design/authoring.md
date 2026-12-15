# Technical Design 阶段创作合同

## Outcome

基于正式 Handoff，为当前 L4 形成可实施、可测试、符合继承架构的技术合同。当前 L4 `Detailed Requirements Artifact` 是业务、字段、规则、状态和验收的主语义输入；WebUI 只提供 `PAGE/CONTROL/BUTTON/ACT` 交互绑定。`required_inputs` 仅用于路径、格式和哈希审计，不得当作正文来源。

## Input Contract

- `upstream_context[stage=detailed-requirements]`：完整的当前 L4 `FR/FIELD/RULE/UIREQ/INTREQ/NFR/PERM/ENUM/REL/STATE/TRANS/ERR/ALGO/RISK` 及继承元素；这是主输入。
- `upstream_context[stage=webui]`：去除重复正文后的交互 Stable ID 图；仅用于 `ACT/PAGE → API/TEST` 绑定。
- `knowledge_context`：当前 L4 三镜事实、规范义务、开放债务和精简父 Registry；用于约束权威性，不替代需求。
- `stage_artifacts[KNOWLEDGE_REGISTRAR]`：当前阶段可应用的知识断言；不得把 Registrar 计划改写成业务事实。
- `required_sections` 与 Host Schema：Runtime 已确定的结构合同；Oracle 不再作为模型输入。

## 执行步骤

1. **冻结基线**：锁定两个正式 Handoff、当前 L4、Architecture Mode、TECH-BASELINE 技术栈证据、`FR/FIELD/REL/RULE/STATE/TRANS`、`ACT` 和开放债务。
2. **架构脊柱**：定义或继承 `AD/ARCH-*`、领域/服务边界、权威写入、同步/异步边界及共享/外部系统责任。采用 Spring Cloud 架构时遵循 `contracts/architecture/spring-cloud-service-topology.json`（Java 17 / Spring Boot 3.2 / Spring Cloud 2023 / Nacos / MyBatis-Plus / Flyway / PostGIS `EPSG:4490`；保留原 8 大服务并接入 `ai-center-service` 真实实现及 `iot/video/data/operation` 标准代理层；业务算法调 AI 中心、传感器调 IoT 中心、监控调视频中心、跨域数仓调数据中心）。
3. **静态合同**：逐项映射 Domain、DB、API、Event、ERR、Permission、Audit 与 TEST；字段类型、值域、敏感性和兼容策略一致。
4. **行为合同**：落实规则、算法边界、状态迁移、事务、幂等、并发、超时、重试、补偿、异常恢复和审计证据。
5. **动作设计**：每个 ACT 明确接口、输入输出、权限、校验、错误、状态影响和验证；不为未知外部接口编造参数。
6. **运行与非功能**：按项目适用性定义安全、性能、可靠性、可观测性、部署、配置、容量、备份与灾备。
7. **三轴逆向审计**：业务轴反查 Story/需求，实施轴落到组件/接口，验证轴落到 ERR/TEST。
8. **组装**：只输出当前 L4 Candidate。阶段级架构脊柱、Registry、Ledger、Handoff 和 Delivery Trace 由 Runtime 从全部通过的 L4 产物确定性组装，当前 Agent 不重复生成。

## 边界

`architecture_mode=inherit` 时不得擅自改变上游架构；缺乏证据的技术选择、阈值或算法登记开放项。技术设计不生成应用代码。不得因 WebUI 中出现页面或按钮就推导新的业务对象、规则或持久化模型。

## 完成条件

`FR/RULE/ACT → ARCH/API/ERR/TEST` 必须闭合；适用时 `FIELD/REL → Domain/SCHEMA/TABLE/API/TEST`、`STATE/TRANS → API/ERR/TEST` 闭合。关键决定可验证、可迁移、可回滚；不适用类型必须有证据化说明。
