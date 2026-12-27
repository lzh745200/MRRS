# v1.19.16 发布说明（2026-12-28）

> 补丁版本：落地管理员支持能力 S0–S6 与单位签名密钥 P1，并补齐状态卡、错误提示、诊断导出、
> 迁移测试与前端覆盖率缺口。交付口径为完全离线单机版，不新增云服务或联网依赖。
> 本版新增 1 个数据库迁移（`unit_key_001`），单 head 为 `unit_key_001`。

## 一、管理员支持能力 S0–S6

- **S0 诊断包加固**：诊断包导出带 `X-Bundle-Sha256` 校验，冲突时返回 409；下载与文案统一。
- **S1 状态卡**：新增只读 `GET /api/v1/system/status-card`（9 项运行状态，需 `system:read`）；
  返回状态、磁盘、备份、审计链、待办与版本等聚合结果，不写库、不返回密钥。
- **S2 前端展示**：新增 `SystemStatusCard` 组件，在工作台与系统设置总览复用同一数据源。
- **S3 诊断导出**：前端诊断导出接入状态卡与统一校验；剪贴板复制失败时给出明确提示。
- **S4 帮助**：帮助中心新增第 31 篇（一页纸）与第 32 篇（填报常见错误）。
- **S5 可读错误**：导入结果改为四段式提示；`ErrorDialog` 在三个业务页面接入技术详情，
  统一兼顾服务端 `detail → message → err.message` 与旧 `data.error` 格式。
- **S6 导入可读化**：返回值新增 `skipped_empty_rows`、`skipped_example_rows`、`warnings`、
  `template_meta_missing`；重复行检测支持 `SECTION_IMPORT_DUPLICATE_POLICY=warn|reject`
  （默认 `warn`，`reject` 时命中重复行整行拒绝并提示行号）。

## 二、单位签名密钥（P1 首段）

- 新增 `unit_package_keys` 表（迁移 `unit_key_001`）、`models/unit_package_key.py`、
  `services/unit_key_service.py`。
- 基层单位管理员可生成本单位密钥、轮换；中心管理员可查看/吊销。列表只返回公钥与生命周期，
  私钥只保存在本机密钥文件；验签与吊销严格限定为同一单位，不返回私钥内容。
- 新增 `GET/POST /api/v1/unit/me/keys`、`POST /api/v1/unit/me/keys/rotate`、
  `GET /api/v1/center/units/{unit_id}/keys` 与 `POST /api/v1/center/units/{unit_id}/keys/{key_id}/revoke`。

## 三、状态卡口径加固与修复

- **备份缺失不再伪装正常**：存在备份记录但备份文件缺失时返回错误项，不再回退到旧时间戳。
- **磁盘检查统一**：`_build_disk` 使用 `check_disk_space`，同时检查数据库与备份目标；阈值与提示一致。
- **PII 解密失败按空间统计**：`decrypt_failure_stats(space_id=...)` 支持按当前数据空间计数；
  状态卡只展示本空间失败次数，不影响其他空间。
- **审计链状态缓存**：追加审计后同步刷新/失效链状态缓存，避免状态卡展示过期链尾。
- **跨单位密钥误吊销**：`unit_key_service.revoke_key` 增加 `unit_id` 过滤，中心管理员
  不会意外吊销其他单位同 `key_id` 的密钥。
- **迁移测试**：两条旧测试改为从 `ScriptDirectory` 读取当前 head，不再硬编码 `unit_001`。
- **前端覆盖缺口**：补齐 `YearlyOverview.vue` 的 `section_key` warning 分支、
  `BackupManagement.vue` 响应错误分支、`DataSpaces.vue` 的 `data.error` 分支断言。

## 四、测试与验证

- 后端 **17,534** 用例（0 skipped）、前端 **365** 文件 / **7,882** 用例、Electron **24**；
  API 端点 **896**、路由模块 **55**、迁移 **84**（单 head `unit_key_001`）。
- 覆盖率：后端行+分支 100%，前端 12 组 glob 阈值 100%。
- 定向：状态卡相关 57 项、PII 解密可观测 139 项、单位密钥、授权/兼容/备份测试通过；
  迁移 head 用例修复后 13 项通过。全量与 CI 结果以发布流水线为准。

## 五、升级与回退

1. 升级前在「系统管理 → 备份与存储 → 备份管理」创建并下载一份完整备份，保存到独立介质。
2. 使用 GitHub Release 的 Windows x64 安装包或麒麟 ARM64 安装包覆盖安装；原数据目录保留。
   首次启动会自动执行尚未应用的数据库迁移（本版新增 `unit_key_001`），迁移前系统会强制
   创建完整备份，备份失败会中止启动。
3. 首次启动后确认「关于」页版本为 **1.19.16**。
4. 回退：先停服务并保留现场，使用升级前备份恢复数据文件，再安装上一版（v1.19.15）安装包。
   旧版本无法识别新迁移 head `unit_key_001`，不能仅换回旧程序直接使用已迁移的新库；
   回退会丢失新单位密钥数据，回退前请确认并保留现场。
