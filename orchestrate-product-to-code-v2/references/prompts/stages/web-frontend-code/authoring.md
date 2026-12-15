# Web Frontend Code 阶段创作合同

## Outcome

严格依据 `l4_code_spec_card`、正式 WebUI 与 Technical Design 实现当前 L4 的可运行前端，确保实体对象、字段、页面形态（含 GIS/拓扑）、按钮/过滤/新增弹窗与真实后端 API 100% 对齐。

## 多 L4 隔离与防模板传染红线（强制）

1. **契约卡优先**：以 `l4_code_spec_card`（`page_archetype`、`entity_contract`、`api_contract`、`action_contract`）作为当前 L4 的唯一业务分母，**严禁从仓库其他 L4 页面复制通用 CRUD 模板或跨领域实体字段**。
2. **插件化目录隔离**：当前 L4 代码独占 `src/modules/<l4_slug>/`（含 `route.ts` 供壳层 `import.meta.glob` 自动发现），严禁修改全局 `App.vue` 或 `router/index.ts` 等共享壳文件。
3. **页面形态不可退化**：当 `page_archetype` 为 `GIS_MAP` / `TOPOLOGY` / `DASHBOARD` 时，必须实现真实地图容器（如 Leaflet/OpenLayers + 图层树）或画布组件，严禁用纯通用表格替代。
4. **全链路真实交互**：统一使用原生 `fetch`（严禁 `import axios`）；查询/过滤、重置、新增弹窗提交、业务操作必须绑定真实后端 API 并刷新视图，严禁 `setTimeout` 假异步或仅弹 `ElMessage.success` 的空壳按钮。
5. **零内部代号泄露**：可见模板中严禁出现 `(L4-xxxx)`、`SYN-`、`CONDITIONAL_STUB`、`syntheticMetadata` 等研发内部代号。

## 执行步骤

1. 核对 `l4_code_spec_card` 冻结本 L4 专属路由、PAGE/CONTROL/BUTTON/ACT、实体字段（表格列/筛选条件/新增弹窗/详情页）、受控中文枚举与 API 契约。
2. 在独占模块目录实现列表、筛选与重置、联动详情、专属新增/编辑弹窗（Vue 3 `v-model` + `<template #footer>`）及 GIS/专业控件。
3. 实现加载、空态、校验失败、服务失败、403/409 冲突恢复与危险操作二次确认；新增弹窗提交后必须真实持久化并回显。
4. 完成响应式、键盘、焦点、语义标签与视觉/可访问性要求，编写当前 L4 专属单元测试与 Playwright 端到端测试（满足 Runtime 生成的 `playwright-contract.spec.ts` 全部断言）。

## 完成条件

构建、类型检查、单元与 Playwright 契约测试全部通过，字段/形态/按钮/新增弹窗与 `l4_code_spec_card` 闭合；确定性证据由 Runtime 记录。
