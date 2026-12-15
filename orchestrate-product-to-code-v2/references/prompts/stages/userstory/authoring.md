# UserStory 阶段创作合同

## Outcome

把正式 Master PRD 的当前 L4 切分为原子、可排序、可验收的 Story 集合，并为详细需求、WebUI 和技术设计保留稳定追溯。

## 执行步骤

1. **对齐范围**：冻结当前 L4、正式 PRD 对象/流程/规则/状态/AC、三镜知识和共享/外部依赖。
2. **建立对象依赖图**：明确角色、主对象、从属对象、前置依赖、状态变化和跨域协同，不新增上游没有依据的对象。
3. **原子切片**：每个 Story 只表达一个角色对一个明确对象完成一个可观察目标；按业务先后和依赖稳定排序。
4. **定义合同**：为每个 Story 写明前置、触发、动作、结果、规则、权限、异常、恢复、数据输入输出和非功能约束。
5. **验收**：生成成功、关键分支、校验、权限、异常和恢复的 BDD/AC，并映射 L5、上游 Stable ID 和后续消费者。
6. **组装**：正文与语义清单一一对应，必须在 `semantic_manifest.elements` 中输出 `EPIC`、`FEAT`、`US`、`AC` 完整层级元素；枚举和值域使用正式定义，未知项保留为开放债务。

## 输入使用

- `upstream_context` 是当前 L4 的正式 Master PRD Artifact；只引用与 Story/AC 有直接关系的 Stable ID，不复制其正文。
- `knowledge_context` 只用于当前 L4 的 FACT/OBJ/REX/NOBL 与开放债务；父 Registry 为 Author 所需投影，不是需要复述的章节。
- `stage_artifacts` 仅提供 Registrar 的适用性断言；Oracle 要求由 Runtime 根据 `required_sections` 确定性生成。
- `template` 只规定当前 L4 的十个必需正文区块及其必需子节；阶段索引、产品规划和全局汇总由 Stage Finalizer 与 Runtime 装配。

## 边界

不提前设计页面布局、API 或代码；不以“管理/处理/支持”等抽象动词隐藏多个行为；不得跨 L4 合并 Story 或改变上游规则。

控制输出密度：共同背景和约束只出现一次，后续用 Stable ID 引用；不得为了覆盖模板而重复生成同义 Story、AC 或 BDD。条件类型只在当前 L4 确有依据时生成，否则按 Kind Contract 登记适用性。

## 完成条件

上游每个适用流程、规则、状态和验收至少落入一个 Story；每个 Story 均能反查上游依据并由 AC 独立验证。
