# v1.19.20 发布说明（2026-12-31）

> 功能与安全并重版本：P1 收口（`.mrpack` 上报包 + `.rcpt` 回执包闭环、per-admin 离线恢复密钥、三层备份保留 7 日/4 周/12 月与 3-2-1 校验）并合并全面复核修复。完全离线单机版，不新增云服务或联网依赖；新增迁移 `report_package_001`、`report_receipt_001`、`admin_recovery_001`（共 87 个迁移，单 head `admin_recovery_001`）。API 端点 919。

## 一、P1 新增能力

### 1. 上报包与回执包闭环（`.mrpack` / `.rcpt`）

- **上报包**（迁移 `report_package_001`）：`report_packages` / `report_receipts` 新边界表；`.mrpack` v2 包级结构校验、Ed25519 验签（按签名时间与当时有效密钥判定）、`unit_grants.edit` 授权核对、`checksums.sha256` 与 JSONL 行数校验；中心 `GET /center/packages`、`POST /center/packages/import`、`POST /center/packages/{id}/validate`、`POST /center/packages/{id}/commit`、`POST /center/packages/{id}/revoke?confirm=true`；基层 `GET /unit/packages`、`POST /unit/packages/export`、`GET /unit/packages/{id}/download`。状态机 `received → validated → committed`，失败 `rejected`，新 `seq` 使旧版 `superseded`，迟到旧 `seq` 仅 `archived`，撤回恢复上一 `committed` 版本；包文件为权威载体，不展开旧业务表。
- **回执包**（迁移 `report_receipt_001`）：`report_receipts` 追加 `receipt_id`、`receipt_file_path`、`receipt_sha256`、`receipt_signer_key_id`、`receipt_signer_fingerprint`、`receipt_signed_at`、`center_code`。中心新增 `GET/POST /center/keys`、`POST /center/keys/rotate`（中心自身回执签名密钥，私钥仅落本机 `runtime_secrets.json`）、`POST /center/packages/{id}/receipt`、`GET /center/packages/{id}/receipt/download`；基层 `POST /unit/packages/import-receipt` 改为 multipart 上传 `.rcpt`（并新增 `GET /unit/receipts`）。
- **`.rcpt` 格式与信任边界**：zip 仅允许 `receipt.json`、`checksums.sha256`、`signature.ed25519`、可选 `README.txt`；签名绑定 `package_id/package_sha256/unit_code/period/seq/result` 与 `issued_at`。首次见到中心公钥返回 409 `center_key_untrusted` 并附 `center_code/key_id/fingerprint`，须带外核对后以 `trust_center_key=true` 显式登记信任（写 `CENTER_KEY_TRUSTED` 审计）；同一 `key_id` 出现不同指纹按篡改 409 拒绝。导入后幂等更新回执并同步本单位包状态，中心回执结果变化时清空旧签发文件与确认状态。

### 2. per-admin 离线恢复密钥（迁移 `admin_recovery_001`）

- 新表 `admin_recovery_keys`（仅存 bcrypt 哈希与末 4 位提示，不存明文）；`GET/POST/DELETE /api/v1/system/admin/recovery-key`（仅管理员；生成/吊销需 `X-Confirm-Password` 二次确认；同一管理员仅一个 active，重新生成自动吊销旧密钥）。
- 本机一次性重置：`POST /api/v1/machine-code/reset-admin-with-recovery-key`，仅 loopback、5 次/分钟限流、连续 5 次失败自动吊销密钥、仅管理员账号、统一错误提示防枚举、新密码 8-128 位先校验不消耗密钥；成功后密钥置 `used`、清锁定与失败次数、吊销全部旧令牌、不返回口令明文。

### 3. 三层备份保留与 3-2-1 校验

- 默认启用三层保留（`backup_tiered_retention=true`）：最近 `backup_tier_daily_days`（默认 7）天保留全部；最近 `backup_tier_weekly_weeks`（默认 4）个 ISO 周每周最新；最近 `backup_tier_monthly_months`（默认 12）个自然月每月最新；脏时间记录保留计 `unknown`；删除文件失败保留记录待重试。设为 `false` 回退旧单层 `backup_retention_days`。
- 调度器与备份后清理统一执行；新增 `GET/PUT /api/v1/system/backup/retention`（配置 + 只读保留计划 `planned_delete`，仅管理员可改；可配置 `backup_external_dir` / `backup_offsite_dir`，须绝对路径且不得位于静态下载目录）与 `GET /api/v1/system/backup/compliance/321`（3 份副本 / 2 种介质 / 1 份异地或离线，返回 `compliant` 与 `gaps`）。

## 二、全面复核修复（同期合并）

- **即时备份空间上下文**：线程内恢复触发时 `space_id`；非默认空间使用外部目标目录时落 `<target_dir>/<space_id>` 子目录。
- **经费与统计**：生命周期记录 `created_by` 统一存 `username`；项目下记录按数据域过滤；`quota-lock` 独立经费补记录级守卫；预算缺省归属当前用户组织、支持编辑 `year/category`、忽略非空字段显式 `null`；四个统计端点支持 `year/village_id` 筛选。
- **数据上报与报表订阅**：响应 Schema 补字段并容忍历史空值；`/received` 支持来源与时间筛选；`/preview` 返回样例行；前端拒绝/下载/筛选同步；`format/output_format` 统一（`excel→xlsx`），不可空列显式 `null` 忽略防 500。
- **前端请求层**：去重 key 改递归稳定序列化；401 排队重放防刷新循环；新 access_token 兼容信封与裸格式。
- **上报包下载闭环**：`to_dict()` 不暴露服务端绝对路径；新增中心/基层原包下载端点并做单位归属与导出目录边界校验。
- **权限包机器码降级**：机器码获取不再开默认库会话；审计中间件用户反查只缓存正命中。

## 三、升级、回退与已知限制

1. 升级前先创建并下载一份完整备份，保存到独立介质；建议同时记录 `docs/04-部署文档/05-离线加固与运维开关.md` 中的 3-2-1 介质目录配置。
2. 安装 v1.19.20，打开「关于」确认版本为 **1.19.20**。首次启动会自动执行 3 个新增迁移（`report_package_001` → `report_receipt_001` → `admin_recovery_001`）；升级前备份为 fail-closed。
3. 回退：停服务并用升级前备份恢复数据，再安装 v1.19.19 安装包（本版新增表不影响旧版读取既有业务表；回退后新表数据不再使用）。
4. **仍未实现（不承诺现成能力）**：上报包包加密（`manifest.encrypted` / AES-256-GCM）、`.grpack` 填报授权包、记录级业务校验与旧业务表展开入库（`commit` 只推进包状态/回执）、`GET /center/summary`、`/center/audit*`、单位账号/表单/备份端点；旧 `data_packages`/`data_reports` 存量回填 `legacy_*` 列待维护窗口执行。
5. **签认边界**：代码与自动化测试通过不等于现场已签认。中心/基层首次信任中心公钥的指纹带外核对、离线恢复密钥现场恢复演练、真实外置/异地介质登记与 `compliance/321` 现场达标快照、生产 RPO/RTO 实测、季度人工恢复/回滚演练与逐表签字仍需现场负责人完成并留档。
6. 前端未新增离线恢复密钥/保留策略/回执包页面；相关能力当前通过系统 API 与文档 SOP 操作（接口与权限边界已完整测试）。

## 四、验证范围

- 新增回归：`test_report_receipt_closure_r11920.py`（22）、`test_admin_recovery_key_r11920.py`（8）、`test_backup_retention_321_r11920.py`（15）、`test_report_receipt_001_migration.py`（3）、`test_admin_recovery_001_migration.py`（2）；上报包/回执/备份/权限/迁移相关历史用例全部通过。
- 全量门禁：`run_gates.py` 45/45 PASS（快速）与 `--slow` 慢门禁；全量后端 4 分片与前端覆盖率、Electron 用例以 GitHub Actions PR Checks 为最终口径；发布资产与 CI 回执见 `docs/03-开发文档/09-审计报告/2026-12-31-v1.19.20P1收口与全面复核验收报告.md`。
