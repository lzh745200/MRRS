# v1.19.15 发布说明（2026-12-26）

> 安全基线与新主体边界版本：完成《单机填报汇总方案 v3》P0 的 B1–B4 四个最小安全基线
> （升级/迁移前备份 fail-closed、加密备份解密恢复演练、不可变新审计表、兼容边界 403 门禁），
> 落地 `units` 新主体单位边界与中心/基层单位独立页，默认冻结旧审计/日志表定时清理。
> 本版新增 3 个数据库迁移（`user_principal_001`、`audit_v2_001`、`unit_001`，单 head `unit_001`）。

## 一、升级与迁移前备份 fail-closed（B1）

- **升级前备份失败即中止**：`VersionService.upgrade` 调用 `create_backup` 返回空、抛异常、
  备份文件缺失/为空/不可读时写审计 `upgrade_backup_failed` 并抛出错误，不做任何迁移或
  版本变更；错误信息带失败原因与中文排查指引（磁盘余量 ≥500MB、备份目录写权限、加密配置）。
- **启动迁移前强制备份**：启动期 `_run_alembic_upgrade` 在 stamp/upgrade 之前执行
  `create_backup(include_uploads=True)`，生产环境失败即中止启动（使用真实数据库会话）。
- **显式跳过**：仅在 `allow_no_backup=True` 且 `operator`/`reviewer` 为不同自然人时允许，
  写审计 `upgrade_backup_skipped`；命令行不提供默认跳过开关。

## 二、加密备份恢复演练与数据清单（B2）

- **加密备份参与月度恢复演练**：`restore_drill_service` 使用运行时密钥
  `BACKUP_ENCRYPTION_KEY` 将加密包解密到临时目录后校验，通过记 `ok_encrypted`；
  密钥缺失、解密失败或文件不可读记 `fail`；旧式成员级加密记 `skipped_encrypted`
  （告警并视为未通过，验收只认 `ok` / `ok_encrypted`）。
- **演练扩展为全表核对**：还原后执行 `integrity_check`、`foreign_key_check` 与全表行数统计
  （不再只抽查核心表）；备份包写入 `data_manifest`（逐表行数 + 规范摘要、uploads 清单哈希），
  演练按清单逐表比对摘要与上传清单，不一致判 `fail`。
- **调度器提醒**：`fail`、`skipped_encrypted` 与 `no_backup` 均向管理员发送提醒；
  临时解密文件在结束时清理。

## 三、不可变新审计表 `audit_logs_v2` 与兼容边界 403（B3/B4）

- **只追加审计表**：新增 `audit_logs_v2`（迁移 `audit_v2_001`），带 `prev_hash`/`payload_hash`
  哈希链与 BEFORE UPDATE/DELETE 触发器，不提供 PATCH/DELETE 接口；新增只读查询
  `GET /api/v1/system/audit/logs-v2`；`scripts/verify_audit_chain.py --table audit_logs_v2`
  可校验链完整性。
- **链追加并发安全**：链尾唯一索引 + 冲突回滚重读链尾重试（上限 3 次）；进程内锁串行追加。
- **通用审计镜像写入**：`AuditLogger` 在写旧 `audit_logs` 后同会话镜像追加
  `audit_logs_v2`（失败只告警不阻断业务）；旧表保留兼容读取与既有详情/统计接口。
- **旧审计/日志表清理默认冻结**：新增 `AUDIT_LEGACY_CLEANUP_FROZEN`（默认 `True`），
  冻结期内定时清理不打开数据库会话仅记提示日志；显式设为 `false` 才按原保留期清理旧表；
  新表永不在清理白名单（单测锁定）。
- **兼容边界 403 门禁**：`core/compat_boundary.py` 识别新主体
  `center_admin` / `unit_admin` / `filler`，访问未迁移的旧业务/系统接口一律 403 +
  审计 `compat_denied`；`is_admin`/旧角色不构成旁路。旧账号（无 `principal_type`）行为不变。
- **用户新主体字段**：`users` 新增可空 `principal_type`、`unit_id` 列及索引
  （迁移 `user_principal_001`，仅加列，旧账号保持 NULL 不受影响）。

## 四、新主体单位边界（units）

- **新表与迁移**：新增 `units`（`unit_code` 唯一）、`unit_legacy_map`、`unit_grants`
  三张表（迁移 `unit_001`，存在性守卫）；旧 `organizations` / `org_grants` 等旧表不动。
- **接口**：`/api/v1/center/units`（列表/创建/详情、授权查询与 upsert，仅 `center_admin`）、
  `/api/v1/unit/me`（仅 `unit_admin`/`filler` 且绑定单位，只读本单位与授权）；
  单位编码、重复旧组织映射（409）均校验。
- **登录与前端**：登录/刷新/当前用户响应暴露 `principal_type` 与 `unit_id`；新增
  `/center/units`（单位列表/创建/表单授权维护）与 `/unit/me`（本单位授权只读）独立全屏页，
  路由守卫将新主体收口到落地页、改密页与退出登录，其余路径重定向。
- **旧组织回填工具**：`backend/scripts/backfill_units_from_orgs.py` 默认 dry-run，
  `--apply` 单事务落地；只读 `organizations`，确定性生成单位与映射（幂等、编码冲突不覆盖、
  父级缺失告警）。

## 五、启动解锁语义与恢复前审计链校验

- **启动强制解锁 `admin`**：每次启动对默认 `admin` 强制解锁（即使锁未过期），置
  `must_change_password=True`（下次登录必须改密）并写 `admin_forced_unlock` 审计
  （原锁定截止时间、失败次数、启动时间、来源）；其他账户只清理已过期锁，未过期锁继续生效。
- **恢复前校验审计链**：恢复为新空间在切换前流式校验 `audit_logs_v2` 哈希链，
  缺表、读库异常或链被篡改统一拒绝并返回 `BACKUP_AUDIT_CHAIN_BROKEN`（400）。

## 六、对账脚本与样本库预演

- **只读对账脚本**：`backend/scripts/verify_data_integrity.py` v1.2.0（仅标准库、只读）：
  逐表行数与规范 JSON 摘要、`integrity_check` / `foreign_key_check`、uploads 清单哈希、
  审计尾部哈希与可复现元数据（commit / 脚本 SHA-256 / 执行人 / 环境），输出同名 `.sha256`；
  `compare --strict-tool-match` 严格比对脚本版本与 commit。附 14 例单测。
- **样本库隔离预演**：`scripts/p0_rehearsal.py` 在独立沙箱内用真实 uploads 与加密备份
  完成「备份 → 解密恢复 `ok_encrypted` → 逐表对账 → 模拟故障 → 回滚 → 对账」，
  并实测 RPO/RTO（仅样本库本机值，生产仍须试点签认）。

## 七、体验与文案修正

- 登录页移除数据空间与开通包说明文字（保留「恢复默认空间」按钮与「导入账号开通包」入口）。
- 帮助中心与《首次登录与出厂口令》同步：恢复为新数据空间、审计不可改删、启动解锁
  `admin` 语义及备份失败即中止说明。

## 八、测试与验证

- 后端 **17,354** 用例（0 skipped）、前端 **358** 文件 / **7,823** 用例、Electron **24**；
  API 端点 **890**、路由模块 **55**、迁移 **83**（单 head `unit_001`）；
  覆盖率门禁：后端行 + 分支 **100%**、前端 12 组 glob 阈值 **100%**。
- 样本库隔离预演通过：`ok_encrypted`、真实 uploads 35 个、123 张表逐表摘要对账、
  模拟故障检出与回滚对账通过（实测 RPO 2.24s / RTO 0.67s，仅样本库本机值）；
  开发库只读对账 `warnings=0`。
- 版本由 `scripts/sync-version.js --write` 同步到各打包配置，应用内更新日志由
  `scripts/sync_update_log.py` 从 `CHANGELOG.md` 生成，`version.json` 同步为 1.19.15。

## 九、升级与回退

1. 升级前在「系统管理 → 备份与存储 → 备份管理」创建并下载一份完整备份，保存到独立介质。
2. 使用 GitHub Release 的 Windows x64 安装包或麒麟 ARM64 安装包覆盖安装；原数据目录保留。
   首次启动会自动补齐尚未执行的数据库迁移（本版新增 3 个：`user_principal_001` →
   `audit_v2_001` → `unit_001`），迁移前系统强制创建完整备份，备份失败将中止启动。
3. 首次启动后确认关于页版本为 **1.19.15**；若 `admin` 曾被锁定，启动会自动解锁并要求
   下次登录立即修改密码。
4. 旧账号与旧接口行为保持不变；新主体账号（`center_admin`/`unit_admin`/`filler`）仅可访问
   对应端接口与独立页。
5. 回退：先停服务并保留现场，用 v1.19.15 启动时自动创建的迁移前备份恢复数据文件，再安装
   上一版本（v1.19.14）安装包。旧版本无法识别新迁移 head `unit_001`，**不能**仅换回旧程序
   直接使用已迁移的新库；已写入的新主体数据在回退后会随备份回滚丢失，回退前须确认。
