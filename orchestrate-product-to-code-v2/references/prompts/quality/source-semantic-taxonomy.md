# 来源语义识别表

Source Analyst 只识别并忠实抽取来源中已经出现的语义，不负责生成下游完整模型。

- `GOAL/OUTCOME/SIGNAL`：原文明确的目标、结果或测量信号。
- `OBJ/ATTR/ENUM/REL`：业务对象、原子属性、有限取值和对象关系。
- `ROLE/RULE/PROC/STATE/TRANS`：原文明确的角色、规则、流程和状态变化。
- `CMD/EVENT/BEXC/RECOVERY`：原文明确的意图、已发生事实、异常与恢复要求。
- `CAP/RISK`：原文明确的业务能力边界和风险。

没有原文证据时不得补造类型、枚举值、基数、流程步骤、状态机、命令、事件或恢复策略；仅登记 `GAP/OPEN`。具体候选由 Domain Expert 或 Author 在其正式合同中生成。
