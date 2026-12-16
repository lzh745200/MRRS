# v1.19.7 发布说明（2026-12-17）

> 本版为 v1.19.6 的**全仓审计修复版**：**无数据库结构变更**（head 仍为
> `account_package_sync_version_002`），可直接覆盖安装。
> 本版共修复 8 类审计问题，并清理 4 个零引用 / 0 字节的跟踪文件。

## 一、账号开通包（安全与原子性）

- **confirm 不再留半成品**：建组织 / 建账号前先做用户名冲突预检，冲突在写库前返回
  `AP_USERNAME_TAKEN`（409）；`ValueError` 分支显式 `rollback()`，
  `record_attempt_failure` 不再连带提交已 flush 的组织 / 账号。
- **凭据哈希严格校验**：包内账号的 `credential_hash` 必须是 bcrypt（`$2a$` / `$2b$` / `$2y$`）；
  空串 / 明文哈希返回 `AP_BAD_PACKAGE`（400），不再误报「用户名已存在」。
- **导出失败不残留**：写文件 / 自检 / 台账入库任一步失败时清理本次新建的 `.apkg`
  （本就存在的同名文件保留；`unlink` 失败只告警，不掩盖原始错误）。
- **导入回执按单位隔离**：`GET /account-packages/receipts` 对非超管只返回
  `target_org_code` 为本组织的回执（`items` 与 `total` 同口径）；无组织返回空集，超管全量不变。

## 二、启动补列 / 备份恢复 fail-loud

- `core/migration_helper.py` 的 `migrate_missing_columns(..., strict=True)`：禁用自动迁移 /
  inspector 失败 / 任一列或表补列失败均抛 `RuntimeError`。
- `main.py` 启动 stamp 分支与 `backup_service.py` 恢复路径均改为 `strict=True`，
  失败时**不再 stamp head**（外层记 `at_head=False`，生产 fail-loud）；默认 `strict=False`
  保持旧调用兼容。

## 三、数据同步与 PII

- **上报台账截断可观测**：导出前查询改为 `ORDER BY id` 的固定前缀；超过单次上限时把
  「共 N 条 / 仅导前 M 条」写入 `export_errors["report_ledger"]`，不再只写日志。
- **PII 解密失败日志降噪**：去重集合达 1000 上限后只再打一条 transition ERROR，
  后续新值降级 DEBUG（`count` / `distinct_capped` 照常维护，`reset` 复位）。

## 四、前端修复

- **权限树 `data:*` 旧别名与后端对齐**：`canonicalizePermissions` 支持 17 条旧别名
  （`data:view` / `data:create` / `data:edit` / `data:delete` / `data:export` /
  `data:import` / `data:approve:*`），与后端 `LEGACY_ACTION_ALIAS` 完全一致，只写规范码。
- **系统管理聚合页启动不闪空态**：`booting` 改 computed（菜单在途 / 初始兜底完成前均骨架），
  加载失败仍显示错误态并可重试。
- **账号包页只读提示**：按实际只读授权页（预设只读页 ∪ 手选 view 的不可编辑页）动态显示。

## 五、清理与口径

- 删除 4 个零引用 / 0 字节跟踪文件：`.scratch/w25-audit/pageheader.txt2`、
  `backend/.tmp_schema_check.py`、`backend/tests/unit/test_coverage_gap_batch6.py`、`frontend/.npmrc`。
- 未采纳项：`system/backup` 读端点维持「任意登录用户只读」的既有产品约定
  （W25 已隐藏服务端绝对路径，普通用户备份管理页依赖），未收紧为仅管理员。
- README / CLAUDE.md / 项目文件结构说明 / 三份 PPT 同步至 v1.19.7：
  后端 **16,498** 用例、前端 **356** 文件 / **7,710** 用例、**865** 端点、122 表 / 77 迁移。

## 六、验证结果

- 静态门禁 **44/44 PASS**；flake8 0；frontend `type-check` / `lint:check` 0；Electron 23 passed。
- 后端 **16,498** 用例（CI 4 分片矩阵 + 行/分支 100% 覆盖率门禁）、前端 **356** 文件 /
  **7,710** 用例（12 组 glob 100% 覆盖率门禁）全绿。
- 定向回归：账号包 49 + 217 passed、启动补列 / 恢复 73 passed、前端 4 文件 70 passed。
- PR Checks 全绿后打 tag `v1.19.7`，Windows x64 与麒麟 ARM64 构建成功。

## 七、升级方式

- **Windows**：直接运行 `MRRS-Setup-1.19.7-x64.exe` 覆盖安装，无需卸载旧版本。
- **麒麟 / ARM64**：使用对应 `.deb` 包，按既有离线部署流程升级。
- 下载后请用 `SHA256SUMS-*.txt` 校验产物完整性（所有行均应为 `OK`）。
