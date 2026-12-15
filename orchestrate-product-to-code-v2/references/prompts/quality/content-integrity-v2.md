# 内容完整性 V2 合同

## 决策优先级

法规与强制规范 > 招标范围和验收基线 > 核心领域基线 > 已确认项目决策 > 补充业务资料 > 第三方参考。冲突不得静默覆盖。

## 单一语义链

`SRC/FACT/NOBL/REX → OBJ/FIELD/REL/RULE/STATE/TRANS/PROC → US/AC → PAGE/CONTROL/ACTION → API/DB/ERR/TEST`。每一阶段只增加本阶段语义，不重定义上游事实。

## 完整性维度

- FIELD：名称、类型、约束、来源、Authority、敏感性和值域一致。
- Story：角色、对象、前置、动作、结果、异常和验收齐备。
- Domain：聚合、关系、不变式、生命周期、状态迁移、异常恢复明确。
- WebUI：任务流、页面状态、权限、按钮位置、输入输出和错误反馈闭环。
- Operations：前置、逐步操作、预期结果、异常处理、权限和证据可复现。
- Technical：业务语义轨与实现合同轨相互追溯，Domain/DB/API/ERR/TEST 不漂移。

## Oracle 与回归

Oracle Expectations 是盲指导而非完成证明；Author 自检、Reviewer 独立审查、Rework 最小修订、Regression 全量复核。开放项必须保留责任人与关闭条件。
