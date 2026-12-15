# 来源资料分析合同

## 输入边界

仅分析 Request 内联来源及分片分配。保留 `SRC-*`、原路径/哈希审计关系和原始定位；不得读取路径或以常识补全缺失正文。

## 输出结构

- Source profile：来源类型、权威等级、范围、版本和可读性。
- Facts：逐项 `FACT-*`、L4、`SRC-*`、忠实陈述与定位。
- Object candidates：由事实支持的 `OBJ-*`。
- Standards/obligations：现行性、适用性、条款定位及 `NORM/NOBL-*`。
- Conflicts：冲突双方、影响 Stable ID、验收影响和建议处理。
- Gaps/Open：缺失项、Owner、关闭条件和影响。
- Semantic inventory：L4、FACT、OBJ、NORM 闭集索引。

## 审查边界

事实、推断、专家建议、设计决定和开放项分开；版本冲突不静默合并；没有可靠证据时保留 `UNKNOWN|OPEN|STATUS_UNVERIFIED`。
