# v1.19.17 发布说明（2026-12-28）

> 补丁版本：以受控方式恢复旧版备份包覆盖恢复入口，修复旧版路径、数据库版本与 PII 指纹兼容问题，并修复单位密钥轮换事务、验签时间输入与导入业务告警合并。完全离线单机版，不新增云服务或联网依赖；无新增迁移，单 head 仍为 `unit_key_001`（共 84 个迁移）。

## 一、旧版备份兼容恢复（受控入口）

- 恢复 `POST /api/v1/system/backup/restore`（使用服务端备份目录内文件）与 `POST /api/v1/system/backup/upload-restore`（上传 `.zip`）两个旧版覆盖恢复入口。
- **入口边界**：仅默认空间本地超级管理员可用，必须携带当前账户密码二次确认（`X-Confirm-Password`）；非默认空间、新主体账号或普通管理员返回 403。入口在读取文件或调用恢复服务之前完成边界校验。
- **恢复过程**：沿用维护窗口、密钥指纹校验、恢复前快照与失败回滚；支持自动尝试本机 `BACKUP_ENCRYPTION_KEY`（未提交备份密码时），跨机密钥指纹不一致默认 409，需显式 `allow_key_mismatch=true`。旧包无指纹字段时兼容放行，但结果标记 `pii_key_unverified` 并写审计告警。
- **旧格式兼容**：兼容旧库文件名与旧版目录布局、没有 `alembic_version` 的备份库；按旧版本 revision 升级到当前 head。真实 `1.19.11` 结构（`perf_link_deadline_indexes_001`）可恢复，迁移后的新表/新列齐全，原始数据与上传附件不丢。
- **资源与审计**：上传按 8 MB 分块读取，上限 10 GB；成功或失败均清理临时上传文件；结果写 `system_restore` 审计。手工指定/上传的备份恢复后会先保留恢复前快照。
- **「恢复为新空间」不变**：仍严格 fail-closed，不自动使用本机运行时密钥；缺少包内 PII 密钥信息的旧包仍被拒绝，旧入口的兼容策略不会放宽新空间恢复。
- **命令行入口**：新增 `scripts/restore_old_backup.py`（仅标准库，Python 3.8+）。启动本机后端后可在仓库根执行：

  ```powershell
  backend\.venv\Scripts\python.exe scripts\restore_old_backup.py --file D:\backup\旧版备份.zip
  backend\.venv\Scripts\python.exe scripts\restore_old_backup.py --filename backup_xxx.zip --allow-key-mismatch
  ```

  工具自动探测 `127.0.0.1:8000–8010`，登录会话同时用于 `X-Confirm-Password`，交互确认后调用 `/api/v1/system/backup/upload-restore`；备份密码用 `--backup-password`，脚本化可加 `--yes`。跨机密钥不一致默认拒绝，只有确认要用旧备份覆盖本机时才加 `--allow-key-mismatch`。恢复会覆盖当前数据库与上传附件，执行前请另存一份当前备份。

## 二、修复

- **旧入口权限边界**：两个旧入口统一先执行超级管理员判定与默认空间本地管理员校验，再解析备份文件；修复新空间/影子上下文可落到旧恢复路径的风险，并补正反例测试。
- **单位签名密钥事务**：`rotate_key` 先完成参数校验并生成、落盘新私钥材料，再在同一事务中把旧密钥置 retired 并写入新密钥；任一步失败，旧密钥保持 active。`generate_key` 无有效旧密钥时不再先提交。
- **验签输入**：`verify_package` 对外部传入的 `null`、非法格式或非时间类型 `signed_at` 返回 `{"valid": false, "reason": "invalid_signed_at"}`，不再抛异常。
- **导入告警不吞**：`_attach_template_meta_warning` 在模板带年度元数据时为顶层 `warnings` 保留重复行等业务告警；无元数据时保留 `template_meta_missing` 提示并合并业务告警。
- **回归与门禁**：新增/修复旧入口 API、上传恢复、真实 1.19.11 schema、CLI 工具、密钥轮换/验签、告警合并测试；同步 `check_crud_smoke` 与备份恢复 E2E；更新备份管理、部署/API 文档、帮助与根因报告口径。
- **CI 跨平台类型债**：两处 Alembic 延迟导入在 Linux CI 被 mypy 报 `[attr-defined]` 假阳性（Windows 本地不报）；加定向 `# type: ignore[attr-defined]` 后本地类型债 66/66、聚焦回归 342 passed，未上调 mypy 基线。

## 三、测试与验证

- 本地验证：后端 **17,590** 用例（12 段全量，0 failed / 0 skipped，耗时 3,737s；语句 57,118 / 分支 14,856，覆盖率 100%），前端 **365 个测试文件 / 7,882 用例**、Electron **24** 用例；API 端点 **896**、路由模块 **55**、迁移 **84**。`run_gates.py --slow`：**52 PASS / 1 SKIP / 0 FAIL**（`frozen_smoke` 因本机未构建 PyInstaller 冻结包按既有本地口径跳过）；flake8 0、ESLint 0、vue-tsc 0、Bandit 无高危。
- 旧版备份专项：旧入口 API、旧 1.19.11 schema 迁移、旧路径/无 `alembic_version`/无指纹、拒绝非默认空间、上传恢复、CLI 工具与失败清理均通过；新空间恢复原有拒绝门禁保持通过。
- 发布前质量门禁（版本、文档数字、三层对齐、菜单映射、类型债、硬编码色、依赖、迁移单 head 等）与最终 CI/构建/Release 结果以本次提交的 GitHub Actions 与发布页面为准。

## 四、升级与回退

1. 升级前在「系统管理 → 备份与存储 → 备份管理」创建并下载一份完整备份，保存到独立介质。
2. 使用 GitHub Release 的 Windows x64 安装包或麒麟 ARM64 安装包覆盖安装；原数据目录保留，本次无新增迁移。
3. 启动后确认「关于」页版本为 **1.19.17**。如确需恢复旧版备份，先保留当前空间备份，再由默认空间本地超级管理员通过 `scripts/restore_old_backup.py` 执行；恢复成功后建议重启应用并核对数据与敏感字段可读性。
4. 回退：停服务并保留现场，使用升级前备份恢复数据文件，再安装上一版 **v1.19.16** 安装包；数据库迁移头仍为 `unit_key_001`。
