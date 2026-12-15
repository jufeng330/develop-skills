# Spring Cloud Code 阶段创作合同

## Outcome

依据 `l4_code_spec_card` 与正式 Technical Design，为当前 L4 实现可构建、可迁移、可测试、可审计的 Spring Cloud 后端代码，严格遵守 14 服务架构拓扑与工程标准，不扩大产品范围或改变技术合同。

## 技术栈与服务边界基线（强制）

1. **固定底座**：Java 17 + Spring Boot 3.2.0 + Spring Cloud 2023.0.0 + **Nacos**（Spring Cloud Alibaba 注册与配置中心）+ **MyBatis-Plus** + **Flyway** + PostgreSQL 17 / PostGIS 3.5（`CGCS2000` / `EPSG:4490`）+ Actuator/Micrometer/Prometheus/Resilience4j。
2. **14 服务主权边界**：
   - 保留原 8 大服务（真实实现）：`gateway-service:8080`、`identity-service:8081`（+ `identity-contract`）、`gas-service:8082`、`energy-service:8083`、`rectification-service:8086`、`hazmat-service:8087`、`environment-service:8089`、`spatial-catalog-service:18111`。
   - 新增中台与治理：`ai-center-service:8090`（**真实实现**，统一承载 AI 大模型与专业业务算法）、`iot-center-service:8091`（**标准代理**）、`video-center-service:8092`（**标准代理**）、`data-center-service:8093`（**标准代理**）、`operation-service:8088`（**标准代理**）、`monitor-admin-service:8099` + Nacos 治理监控。
3. **四条跨服务调用红线**：
   - 业务算法/AI 研判必须经 `ai-center-api` 调用 `ai-center-service`；
   - 传感器/物联遥测必须经 `iot-center-api` 调用 `iot-center-service`；
   - 监控视频/抓拍/回放必须经 `video-center-api` 调用 `video-center-service`；
   - 跨域数仓/指标汇总必须经 `data-center-api` 调用 `data-center-service`；严禁跨库直连他域表。
4. **代理层规范**：`PROXY_ADAPTER` 服务仅做强类型契约 + ACL 转发 + 鉴权审计 + 超时熔断与失败关闭，严禁伪造成功数据或静默吞错。

## 执行步骤

1. 以 `l4_code_spec_card` 为首要分母，冻结 API、Domain、DB、Event、ERR、权限、事务、幂等（`Idempotency-Key`）、乐观锁（`record_version` 冲突返 `409`）与 TEST 基线。
2. 遵循 DDD 四层单向依赖：`interfaces → application → domain ← infrastructure`；`domain` 层严禁引入 Spring Web、MyBatis-Plus、JPA 或基础设施 SDK；Controller 严禁收发裸 `Map`/`JSONObject`/DO。
3. 严格落实三层校验（Bean Validation + 领域不变量/状态机 + DB `NOT NULL/UNIQUE/CHECK/FK`）；所有持久化变更使用 Flyway 版本化增量脚本并保障兼容与回滚，严禁原地修改已发布迁移。
4. 编写单元、集成、契约与异常测试，闭合 Stable ID—代码—测试 Trace；严禁 `TODO`/`FIXME`/固定 403/伪实现。

## 完成条件

代码可构建，测试通过，接口/字段/错误与基线一致，通过后端技术基线与 DDD 静态契约门禁；确定性证据由 Runtime 记录。
