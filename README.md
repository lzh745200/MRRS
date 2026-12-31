# 帮扶管理信息系统

> 乡村振兴 — 完全离线的单机版桌面应用 | 多机协同数据同步 | v1.19.20

![Version](https://img.shields.io/badge/version-1.19.20-blue)
![License](https://img.shields.io/badge/license-MIT-lightgrey)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20ARM64-orange)
![Tests](https://img.shields.io/badge/tests-25%2C677-brightgreen)
![Coverage](https://img.shields.io/badge/coverage-100%25-brightgreen)

## 本版亮点（v1.19.20）

- 📦 **P1 上报包边界落地**：新增 `report_packages` / `report_receipts` 两张表（迁移 `report_package_001`，承接 `unit_key_001`，单 head；迁移总数 **85**）与 `report_package_service`，支持未加密 `.mrpack` v2 包的结构/签名/摘要/行数校验、`package_id` 幂等与篡改拒绝、同单位同周期 `seq` 冲突与 `base_package_id` 基线校验、版本链 `superseded`/迟到 `archived`/撤回恢复及幂等回执。
- 🏛 **中心与基层端点**：中心新增 `GET /center/packages`、`POST /center/packages/import`、`POST /center/packages/{id}/validate|commit|revoke?confirm=true`（`units:read/write` 守卫 + 拒绝/篡改/成功审计）；基层新增 `GET /unit/packages`、`POST /unit/packages/export`、`POST /unit/packages/import-receipt`（仅 `unit_admin` 写操作）。导出把签名时间规范为带时区 UTC，与 `manifest.created_at` 绑定一致。
- 🧪 **回归与边界**：新增服务/API/迁移自证测试 60 + 19 + 5 例；连同中心/单位/密钥/迁移既有测试 9 个文件联合运行 **209 例通过**，`report_package_service.py`、`models/report_package.py`、`center.py`、`unit.py` 定向覆盖率 100%。**未实现（不得写成现成能力）**：包加密（AES-256-GCM）、`.grpack`、`.rcpt` 文件解析/验签与回执导出、记录级业务校验与旧业务表展开入库、`GET /center/summary` 等；`commit` 只推进包状态与回执，包文件为权威载体。本轮未运行全量后端 12 段套件。
- 📚 **文档与版本**：同步方案 v2/v3、数据完整性专章、表级去向清单（新建 8 张均已建、P1 待建 0 张，逐表签字仍待人工）、`deliverables/README.md` 与部署文档；API 端点 **919**、后端用例收集 **17,770**。

## 历史亮点（v1.19.19）

- 🧭 **恢复空间导出恢复**：修复在备份恢复的数据空间中使用影子管理员（如 `local_admin_1`）导出时报 `FOREIGN KEY constraint failed`。后台线程改用复制后的数据空间上下文，导出日志与数据读取写回当前空间数据库，不再误用默认库。
- 🛡 **跨空间会话与缓存收口**：搜索、指标、错误报告、授权守卫、看板、导入 dry-run、审计日志/中间件、业务指标、提醒等请求路径改用当前空间会话；审计中间件按记录所属空间写库，缓存键在非默认空间加空间前缀，避免恢复空间串读默认数据。
- 📁 **上传与导出目录按空间隔离**：政策法规附件、学校/帮扶村/经费附件、头像、通用文件清理、分块上传、数据同步导出包/上传目录、数据包目录统一落到当前空间的 `uploads`/`exports`；修复恢复空间中文件落错目录及列表/预览不一致。
- 🧪 **回归规模**：新增 26 个后台上下文与空间隔离回归用例（后端总计 **17,623** 用例），并同步校验版本、文档、更新日志与验收报告。

## 历史亮点（v1.19.18）

- 🗺 **麒麟地图瓦片导入根因修复**：Electron DEB 与 Linux standalone 安装后，预置 `map-tiles` 位于 root 所有的只读安装目录；旧实现将其直接作为 `MAP_TILES_DIR`，普通用户导入瓦片时写入失败并返回 500。Electron 改用 `userData/map-tiles`，麒麟 standalone 改用 `/var/lib/assistance-management-system/map-tiles`，安装目录只读种子不再承担写入。
- 💾 **升级安全播种**：Electron 与 standalone 在首次启动/升级时复制内置瓦片；同版本只播种一次，不覆盖用户后来导入的同坐标瓦片；新版本刷新内置同名文件并保留用户额外文件。显式 `MAP_TILES_DIR` 始终优先，不自动复制。
- 🧪 **回归与文档**：新增 `electron/tests/tiles-store.test.js` 与 `backend/tests/unit/test_offline_map_tiles_writable.py`，覆盖 Electron 路径/播种幂等性、麒麟 postinst 播种与权限顺序、`kylin.env`、直启回退、辅助脚本升级语义以及 `verify_deb_smoke.sh` 契约；同步离线地图部署说明与用户手册。

## 历史亮点（v1.19.17）

- 🔄 **旧版备份兼容恢复（严格限定入口）**：恢复 `/api/v1/system/backup/restore`、`/upload-restore` 作为旧版备份包兼容入口（仅默认空间本地超级管理员 + 二次确认，未传密码时回退本机运行时密钥，兼容旧库路径/无 `alembic_version`/无 PII 指纹并告警，统一清理临时文件并写 `system_restore` 审计）；「恢复为新空间」仍严格 fail-closed，不自动使用本机运行时密钥。
- 🧰 **旧备份恢复 CLI**：新增 `scripts/restore_old_backup.py`，纯标准库自动探测本机后端，支持上传备份文件或按备份目录文件名调用旧版覆盖恢复入口，提供交互确认、备份密码与密钥不一致显式放行开关。
- 🔐 **一致性与边界修复**：旧入口统一校验默认空间本地超级管理员；单位密钥轮换改为先备新密钥再原子切换；非法 `signed_at` 返回 `invalid_signed_at`；整包导入保留全部业务 warnings。
- 🧪 后端 **17,590** 用例（本地 12 段全量通过，0 failed / 0 skipped；行+分支覆盖率 100%）、前端 **365 files / 7,882 tests**、Electron **24**；API 端点 **896**、路由模块 **55**、迁移 **84**（单 head `unit_key_001`）。详见 `CHANGELOG.md` 的 1.19.17 段与发布说明。

## 历史亮点（v1.19.16）

- 🩺 **管理员支持能力 S0–S6**：新增只读 `GET /api/v1/system/status-card`（9 项运行状态）、工作台状态卡与系统总览、诊断包导出加固、帮助中心第 31/32 篇、导入结果四段式提示、重复行/空行检测与 ErrorDialog 技术详情。
- 🔐 **单位签名密钥（P1）**：新增 `unit_package_keys` 与迁移 `unit_key_001`，基层单位管理员可生成本单位密钥/轮换，中心管理员可查看/吊销；私钥只落本机密钥文件，吊销与验签限定本单位。
- 🧭 **状态卡口径加固**：备份文件缺失不再回退旧时间戳；磁盘检查统一使用 `check_disk_space`（数据库与备份目标）；PII 解密失败按数据空间计数；审计链状态变化与缓存失效同步。
- 🧯 **前端错误与诊断**：ErrorDialog/导入结果页按技术摘要展示服务端错误，诊断导出在剪贴板失败时给出明确提示，测试补齐三处未覆盖分支。
- 🧪 后端 **17,534** / 前端 **365 files / 7,882 tests** / Electron **24** 全绿；API 端点 **896**、路由模块 **55**、迁移 **84**（单 head `unit_key_001`）。详见 `CHANGELOG.md` 的 1.19.16 段与发布说明。

## 历史亮点（v1.19.15）

- 🛡 **升级与迁移前备份 fail-closed**：版本升级与启动迁移必须先创建完整备份，失败即中止；显式跳过需双人确认并写审计。
- 💾 **加密备份演练与数据清单**：月度演练可解密加密备份并逐表校验 `data_manifest` 与上传清单；样本库预演通过（RPO 2.24s / RTO 0.67s，仅样本库本机值）。
- 🔗 **不可变新审计表**：新增 `audit_logs_v2` 哈希链与只追加触发器、只读查询 `GET /api/v1/system/audit/logs-v2`，旧审计/日志表清理默认冻结。
- 🧱 **新主体单位边界**：落地 `units` 与 `center_admin` / `unit_admin` / `filler`，新增中心单位与基层单位独立页；新主体访问未迁移 legacy 路由返回 403 并写审计。
- 🔓 **启动解锁与恢复链校验**：启动强制解锁默认 `admin`、置下次登录改密并写审计；恢复为新空间切换前校验 `audit_logs_v2` 哈希链。
- 🧪 后端 **17,469** / 前端 **365 files / 7,877 tests** / Electron **24** 全绿；API 端点 **891**、路由模块 **55**、迁移 **83**（单 head `unit_001`）。详见 `CHANGELOG.md` 的 1.19.15 段与发布说明。

## 历史亮点（v1.19.14）

- 🛡 **写守卫按单位灰度**：超级管理员可停用/恢复某单位的授权矩阵（`POST /org-grants/{org_id}/active`），停用后该单位回落 legacy；仅超管可操作、需二次确认并写审计，普通管理员不能绕过。默认 `GRANT_GUARD_MODE=off` 不拦截，按单位观察后再启用。
- 📊 **影子期可观测与紧急回退**：结构化 `guard_decision` 日志（白名单字段，不含口令/令牌/正文）与 `GET /api/v1/system/metrics/guards` 指标（`would_block`、按路由/模块分布、401/403 计数）；`GUARD_EMERGENCY_DISABLED=true` 一键降级三守卫，不改代码即可回退。
- 🎯 **统一判定入口与动作守卫权威映射**：写守卫按命中路由模板解析模块（别名覆盖、只读 POST 显式分类，查询/预检类 POST 不被误拦）；动作守卫 `edit` 默认只推导 `write`，`delete` 仅白名单业务模块，`manage_roles` 永不由矩阵推导。
- 🔎 **读接口对象级权限**：用户/组织/住户/审计/异步导出/备份/财务跨组织或跨用户越权用例全部按既有口径返回 403/404，不扩大到全部 GET。
- 🧪 后端 **17,345** / 前端 **358 files / 7,820 tests** / Electron **24** 全绿；新增只读影响范围脚本 `scripts/report_grant_matrix_scope.py`；详见 `CHANGELOG.md` 的 1.19.14 段与发布说明。

## 历史亮点（v1.19.13）

- 🛡 **密钥自动接管收紧来源认证**：只有本机签名绑定（`installation_id` + HMAC-SHA256）且 zip 完整性校验通过的备份包，才会在恢复时自动接管本机 PII / Fernet 密钥；跨机、伪造或被篡改的包一律拒绝自动接管，本机密钥不会被替换。
- 🔎 **恢复前只读预检**：仅本地超管或持有效预授权的账号可调用，只返回「备份可用 / 是否加密 / PII 密钥是否有效」三个布尔提示，不接收口令、不写库、不建作业、不记录口令或比对结果。
- 🧯 **失败回滚兜底**：恢复补偿与失败收尾的审计写入改为 best-effort，审计通道故障不再让作业卡住或留下半成品空间；复制暂存失败自动清理暂存目录。
- 📝 **文案与引导统一**：旧覆盖式恢复两个 403 入口（后续版本已恢复为旧版备份包兼容入口）；恢复页须知与登录后首用引导明确跨机无密钥旧包不承诺解密，备份步骤指向「数据空间 → 恢复为新空间」。
- 🧪 后端 **17,131** / 前端 **355 files / 7,795 tests** / Electron **24** 全绿；静态门禁全部通过。详见 `CHANGELOG.md` 的 1.19.13 段与发布说明。

## 历史亮点（v1.19.12）

- 🗂 **多数据空间与独立部署**：控制面统一管理数据空间，业务库、上传目录、导出与密钥按空间隔离；
  可在同一台电脑上以「恢复为新数据空间」保留多个彼此隔离的数据空间并切换登录，也可只使用一个
  独立数据空间（纯单机版）。旧数据空间与默认空间保持兼容。
- 🛡 **恢复不再覆盖当前数据空间**：旧「上传备份并恢复」入口在本版统一 403 并审计留痕（后续版本已恢复为旧版备份包兼容入口）；默认只能恢复为
  **新数据空间**，需默认空间本地超级管理员发起、预授权或复核批准；恢复所得超级管理员为
  **影子账号**（仅标记与审批，不可登录），由本地超级管理员复核启用。异常备份不入正式目录，
  失败隔离并保留原空间，密钥责任边界与 PII 可读性单独校验。
- 🔐 **权限配置包分级导入**：导入预览区分未信任 / 已信任签发机，展示签发公钥、指纹与校验状态；
  未信任只能合并（新增）普通权限，不能覆盖本机权限；已信任、加密校验通过且由超级管理员确认的包
  才可选择覆盖；签发信任需要超级管理员以指纹核对后登记。权限包不会因导入而提权超级管理员。
- 🔧 **纯单机离线运维补齐**：麒麟（Linux）ARM64 离线安装后可在无浏览器登录的情况下，用本机服务端
  CLI 重置默认空间超级管理员密码：校验本机身份、写前备份数据库、清锁、强制首登改密、审计留痕，
  并提供一次性复位通知与回退说明。Windows 安装包不提供该离线命令入口；原有的非超管账号
  重置与密码策略保持兼容。
- 🧱 **防回归与收缩**：组织通行码/自助注册入口在保留菜单键与旧路由的前提下隐藏或拒绝；
  影子超级管理员在列表中明确标识且不可登录、重置密码或降权；新增账号包冻结门禁（F1–F12）、
  组织编码安全回填迁移、空间隔离与恢复安全测试、重置 CLI 与安装包契约测试。
- 🧪 后端 **17,076** / 前端 **355 files / 7,795 tests** / Electron **24** 全绿；静态门禁全部通过。详见 `CHANGELOG.md` 的 1.19.12 段与发布说明。

## 历史亮点（v1.19.11）

- 🧾 **年度数据模板与录入契约一致**：11 个板块的下载模板按 ORM 字段动态生成，必填、类型、
  非负/人口关系校验与录入页一致；导入返回逐行错误，空白不覆盖已有值，错年或错板直接拒绝。
- 🔐 **备份恢复更可诊断**：旧备份缺 PII 指纹时明确告警；`ENCRYPTION_KEY` 冲突提示按单机版
  Electron `secrets.json` 注入机制说明处置步骤；修复管理员重置脚本的导入路径、退出码与临时密码。
- 🛠 **可靠性与性能**：导出/校验增加上限，消除评估、组织导出、上传和基金异常检测中的 N+1；
  修复任务队列正常停机的噪声告警、打包态版本日志只读路径及多项前端错误提示/状态问题。
- 🧪 后端 **16,713** / 前端 **356 files / 7,740 tests** / Electron **23** 全绿；静态门禁 44/44。

## 历史亮点（v1.19.7）

- 🛡 **审计修复：账号开通包原子性**：确认导入先做用户名冲突预检（冲突返回 409，不留空组织 / 半成品账号），
  凭据哈希强制 bcrypt（非法包 400 `AP_BAD_PACKAGE`）；导出失败清理本次残留的 `.apkg`；
  非超管只能看到目标单位为本组织的导入回执。
- 🧱 **启动 / 备份恢复补列不再静默 stamp**：`migrate_missing_columns(strict=True)` 对禁用自动迁移、
  inspector 失败、任一列 / 表补列失败 fail-loud，不 stamp head（`at_head=False`）。
- 📊 **数据同步上报台账截断可观测**：按 id 固定前缀导出，超过单次上限写入
  `export_errors["report_ledger"]`，不再只写日志。
- 🔐 **PII 解密失败降噪**：去重集合达 1000 上限后只再打一条 transition ERROR，其后新值降级 DEBUG。
- 🧩 **前端对齐**：权限树补齐 17 条 `data:*` 旧别名（与后端 `LEGACY_ACTION_ALIAS` 一致）；
  系统管理聚合页启动不再闪空态；账号包只读提示按实际只读授权页动态显示。
- 🧹 **清理**：删除 4 个零引用 / 0 字节跟踪文件；`system/backup` 普通用户只读按既有约定保留。
- 🧪 后端 **16,534** / 前端 **356 files / 7,710 tests** / Electron **23** 全绿；静态门禁 44/44。

## 历史亮点（v1.19.6）

- ✅ **复检修复收口**：前端 `src/api/request.ts` 刷新/CSRF 重试两条 token 回填路径补测（覆盖率恢复 100%）；
  旧库升级迁移补齐 `account_package_exports/receipts/attempts.sync_version` 幂等补列，
  并在 stamp head 前按模型补列（无版本号旧库不再跳过补列）；
  前端 CSRF 改用 `/auth/csrf-token` 原始 token；依赖/限流/数据范围遗留项收口；
  `.env.example` 默认值与 `config.py` 对齐并补齐安全开关；README / 结构说明 / 三份 PPT 口径同步。
- 🛡 **账号包读取失败不再裸 500**：签发台账 / 导入回执读取异常收敛为 `AP_DB_ERROR`（HTTP 503）可读提示；
  授权目录构建失败降级空目录，数据目录探测与审计写入失败不再阻断或误报 500。
- ⚙️ **「账号与权限」设置中心**：管理端新增快速开通 / 本机账户 / 权限口径三页签；账号包提供
  **业务员（54 项）** 与 **超级管理员（75 项）** 两种快速授权模板，单机版本机直接开通
  （`POST /api/v1/account-packages/local-open`）；权限面板只写规范码并兼容旧前缀。
- 🔐 **权限守卫灰度与数据范围统一**：`perm_modes.py` 集中读取写/动作/读守卫模式（默认 off/shadow），
  `require_action` 接入帮扶村写路由（shadow 只记日志），新增动作覆盖与边界坐标系门禁；
  部门级 admin 的数据范围在列表/导出/详情统一为「本组织及子树」（无会话时回退本组织）。
- 🗺 **离线瓦片升级 `tiles-v2`**：内置瓦片与修复后的边界坐标系一致、补齐缺失的 11 县多部件几何；
  体积 −24.6 MB，注记避让比例尺/署名，全量重渲 86,945 张 0 失败。
- 🧪 后端 **16,466** / 前端 **356 files / 7,697 tests** / Electron **23** 全绿；静态门禁 44/44。

## 历史亮点（v1.18.68）

- 🗂 **系统管理信息架构收敛**：6 个聚合页、**26 个功能 Tab**（原 31 个）；删除只读「菜单管理」，
  把独立「角色管理」「健康检查」「加密设置」「导入授权包」分别并入权限包、系统健康、加密与密钥、
  单位授权四个容器页，页内用子 Tab 切换。
- 📦 **错位入口归位**：「账号开通包」从运维迁到组织与权限，「数据分级」从安全迁到备份与存储并改名
  「数据归档」。
- 🔗 **旧入口零破坏**：旧路由全部重定向到新 Tab/子 Tab；旧权限 key（`roles`/`menus`/
  `system-grant-import`/`health-check`/`encryption`）用 aliases 兼容，旧权限包用户仍能看到合并后的 Tab。
- 🧭 **空态与口径修正**：单位授权区分「未建组织」与「加载失败」并提供去创建入口；审计统计卡
  改称「业务失败」，登录失败单列说明。
- 🧪 后端 **16,271** / 前端 **354 files / 7,677 tests** / Electron **23** 全绿。

## 历史亮点（v1.18.67）

- 🔑 **账号开通包开箱即用（v1.18.66 起）**：`ACCOUNT_PACKAGE_ENABLED` 默认开启；首次签发自动生成并
  持久化 Ed25519 密钥，不再要求配置 `ACCOUNT_PACKAGE_SIGNING_KEY`；包内嵌签发公钥，导入端首次
  通过**指纹带外核对**建立信任，之后不再重复询问。
- 👥 **角色收敛为四类**：超级管理员 / 系统管理员 / 普通用户 / 访客；中文标签、数据范围与账号包
  可用角色统一收敛到 `backend/app/core/constants.py`，历史角色由 `role_normalize_001` 迁移清洗。
- 🚫 **自助注册下线**：删除 `POST /auth/register` 与 `SELF_REGISTER_MODE`；账号只能由管理员创建
  或通过账号开通包离线导入；前端不再展示注册入口，通行码仅用于机器码绑定。
- 🧩 **RBAC 边界澄清**：RBAC 角色仅服务权限包，不影响 `users.role`；权限包导入默认不写账号级
  角色/数据范围/权限，管理员可显式 `apply_legacy_privileges=true` 兼容恢复。
- 🧪 后端 **16,206** / 前端 **351 files / 7,607 tests** / Electron **23** 全绿。

## 历史亮点（v1.18.65）

- 🛡 **矩阵菜单按角色收窄（T05）**：授权矩阵可见页再按角色默认页/组子项/控制台页签收窄，
  普通用户不再看到管理员专属页面；用户级 `allowed_menus` 仍只能进一步收窄。
- 📏 **数据范围统一（T06）**：仅超级管理员可跨组织看全量；部门管理员的 `data_scope="all"`
  在列表/导出、组织树、组织对比三个入口统一收敛为本组织及子树，普通用户收敛为仅本人。
- 🔑 **界面建号首登改密（T09）**：管理员在系统内新建账号即标记 `must_change_password`，
  初始口令不再长期有效；存量账号不变。
- 🧹 **登录页清理（T10）**：副标题改为“请输入账号与密码”，删除从未显示的机器码输入框；
  机器码仍由服务端自动绑定。
- 🧪 新增 T04 真实链路回归 11 例、T05 角色收窄 9 例、T06 数据范围矩阵 9 例；
  后端 **16,156** / 前端 **351 files / 7,592 tests** / Electron **23** 全绿。
- 📄 新增只读核查工具 `backend/scripts/check_legacy_account_package_scope.py` 与
  `backend/scripts/audit_data_scope_all.py`；未完成项的现场/产品边界写入
  `deliverables/未完成项与风险闭环处理方案.md`。

## 历史亮点（v1.18.64）

- 🔐 **跨机账号包页面级授权**：导出按菜单页勾选“不开放/只读/可操作”，服务端推导页面与模块 key；
  空授权拒绝导出，历史空授权包导入不激活矩阵；新增授权目录/可签发状态接口与导入授权摘要。
- 🪟 **Windows 图标二次收口**：安装后把图标复制为 `icon-<时间戳>.ico`，快捷方式指向新文件，
  绕过 iconcache 按路径复用旧白纸条目；再逐项发 `SHCNE_UPDATEITEM`，`-ClearIconCache` 仅作兜底。
- 🐧 **Linux 装完刷新图标缓存**：新增 `scripts/linux/after-install.sh` 并接入 `deb.afterInstall`，
  补 `gtk-update-icon-cache` 与 UKUI 用户缓存清理。
- 🧪 新增 16 例账号包授权目录/推导回归、4 例 API 授权回归；后端 **16,117** / 前端 **351 files / 7,591 tests** 全绿。
- 📄 文档校准：授权包签名默认与实现对齐、补充 `/uploads` 非回环边界、认证存储注释更正。

## 历史亮点（v1.18.62）

- 🛡 **矩阵空授权 fail-closed**：单位矩阵已启用但授权被清空时，解析器不再回落全量 RBAC；
  按 `matrix.active` 收窄后，空授权只保留页面可见性允许的读，写/删/授权管理一律不放行。
- 🧠 **缓存口径修正**：`users.permissions_version` 尚未落库，真实用户暂不缓存（每次现算）；
  缓存命中不再先查单位矩阵，单次解析只读取一次矩阵。
- 🖥 **大屏字号 Token 修复**：`font-size` 不再误用颜色 Token `--bs-text-body`，改用
  `--bs-*-size` 字号阶梯，删除页内失效的距离缩放副本，并新增源码级回归断言。
- 🧾 **门禁基线补齐**：补登 v1.18.60 漏记的 `data_checksums` / `include_unassigned` /
  `unassigned_counts`，package_contract 门禁恢复绿。
- 🧪 验证：后端 **16,090 passed**（覆盖率 100%）；前端 **351 files / 7,588 tests**；
  解析器 11 例、行/分支 100%。

## 历史亮点（v1.18.61）

- 🧭 **权限治理地基**：动作目录落地为 **54 个可导航动作页（48 page + 6 console）/
  32 个模块级 / 212 个动作码**；17 条 legacy 别名、7 条单数前缀别名，补全
  `system-console-*` 的 page→module 映射；`data:create` 不再越权到系统管理模块。
- 🛡 **有效权限解析器**：新增只读 `EffectivePermissions` 快照，复用 RBAC、白名单、
  机器码扣减、单位矩阵和菜单两条分支，7 例单测、行/分支 100%；**尚未接入路由**，
  本版只交付地基，不改变现有线上判权。
- 🚦 **目录门禁**：11 条断言覆盖假页面、通配/敏感越权、前端单数前缀、别名悬空、
  page→module 悬空；已接入 `stack-alignment`。
- 🧰 **可靠性收口**：任务自动刷新失败只提示一次；恢复备份后的登录跳转可被卸载取消；
  同步修复 BigScreen 格式门禁告警。
- 🧪 验证：后端 **16,085 passed**（覆盖率 100%）；前端 **351 files / 7,587 tests**
  （覆盖率 100%）；`check_changelog` / `check_doc_numbers --full` / 目录门禁通过。
- 📦 本版沿用 v1.18.60 的安装可靠性改造（NSIS `ExecWait + taskkill /T`、TEMP 预检、
  同盘备份自检），并统一 refreshed token / 导出与时间口径修复。

## 历史亮点（v1.18.48）

- 🔐 **机器码一次性恢复码**：换机/忘记密码不再依赖可离线推导的 4 位校验码，改为服务端随机
  8 位恢复码（只存哈希、10 分钟有效、错误 5 次作废、原子消费不可重放）；获取机器码接口不再
  产生副作用，恢复码由 `POST /machine-code/recovery-code` 在本机签发。
- 🛡 **高风险操作二次确认**：修改/删除用户、分配权限、管理员重置密码、备份恢复、权限包确认
  导入，均需再次输入当前登录密码（`X-Confirm-Password` 请求头，不进 URL/日志）；缺失返回
  428、密码错误 400、频繁尝试 429，前端统一弹密码框并自动重放一次。
- 🔄 **重置即失效会话**：初始密码/重置密码改为随机 16 位，成功后 `revoke_all_tokens()`
  立即吊销该用户全部旧会话。
- 📦 **权限包导入更透明**：目标机不存在的用户名不再静默跳过，返回
  `partial/warnings/skipped_usernames` 并在登录页提示（权限/菜单可能未随包生效）。
- 🧪 验证：后端 **15,889 passed**（覆盖率 100%）；前端 **349 files / 7,536 tests**（覆盖率 100%）；
  Electron **23 passed**；PR Checks 全绿。

## 历史亮点（v1.18.43）

- **CI 4 分片矩阵**：后端按实测耗时拆 4 片并行，同名 `backend-test` 聚合 job 统一合并覆盖率并执行 100% + 分支棘轮；`BACKEND_TEST_SHARDS=0` 可回退单作业，新增 PR 分片完整性门禁。
- **表单选项服务端下发**：`GET /users/form-options` 聚合角色、数据范围、权限项、组织树并支持 ETag/304，用户管理前端改为消费服务端选项，消除“能选但提交 403”。
- **Electron 凭据托管**：主进程新增 `safeStorage` 认证仓与 preload 同步 IPC；持久 token/user/refresh 在 Electron 下不再落 localStorage。
- **任务可靠性**：系统任务页明确标注“演示任务”；新增失败/过期导出任务 retry 接口；中断导出在启动时置 failed，避免重放。
- **授权与观测**：新增 `authorize(actor, action, resource, scope)` 的 `off/shadow/enforce` 门面；慢 SQL 增加轮转 JSONL，路由增加 p50/p95/p99 与 5xx 计数。
- **审计与数据包签名**：`audit_logs` 增加可选 `prev_hash/payload_hash` 与校验脚本；`.rrs` 增加可选 detached Ed25519 签名（默认允许未签名并 warn）。
- 🧪 验证：后端 **15,828 passed**（覆盖率 100%）；前端 **348 files / 7,523 tests**；Electron **23 passed**；PR Checks 14 作业全绿；v1.18.43 双架构 Release 构建成功。

## 历史亮点（v1.18.42）

- **首装权限包导入修复**：全新安装启动时种子会创建出厂 `admin`（未登录、待首次改密），原逻辑只要 `users`
  非空就让登录页导入返回 403「系统已存在账号」。现新增 `_is_pristine_first_run`：系统未初始化且仅存在一个
  “未使用的出厂种子账号”时视为等价空库，允许本机 loopback 匿名导入权限包；已登录、已改密、第二账号、
  非种子用户名、已初始化等情况仍返回 403。
- **判定 fail-closed**：系统配置读取异常、账号数≠1、任一条件不满足均按“已有账号”处理；
  `/import` 与 `/confirm/{file_name}` 共用同一入口，不存在旁路。
- 🧪 验证：新增 13 例首装门禁测试（含非 loopback、状态异常、第二账号等 403 分支）；后端定向 27 passed；
  打包态 E2E 按登录页路径（loopback + CSRF）导入，越过 403、返回 400（包格式校验），放行生效。

## 历史亮点（v1.18.39）

- **深度审计收口**：对 API / services / core / 前端构建链逐模块只读审计（`bandit -ll` 0 条 medium/high、
  854 条路由中 58 条未鉴权全在白名单），发现并修复 **1 个 P0、7 个 P1 与一批 P2**，发布说明逐项列出。
- **越权修复**：政策批量删除曾允许任意登录用户硬删全库 → 逐条权限校验 + 软删除 + FTS/日志/审批同步；
  政策附件预览/下载补可见性校验；政策导出/全局搜索过滤草稿与软删；`data_scope="self"` 不再能读/删同组织他人记录；
  权限包导入禁止非超管 mirror 覆盖、目标用户限本组织子树；菜单配置、项目 `village_id`、经费独立记录、
  报表订阅 `output_dir`、批量操作均按数据域收窄。
- **恢复与导入正确性**：恢复仅在数据库确实被替换后回滚，回滚前释放连接并清理 `-wal/-shm`；
  帮扶村导入补齐省/市/县/乡镇/经纬度并支持软删记录“复活”；数据包部分写入失败整体回滚；
  注册自验证不再自动建组织；填报模板导出把 `= + - @` 开头的值强制写成文本（防公式注入）。
- **上传与构建硬化**：文件名去尾点/空格、扩展名白名单、服务端判定 MIME、预览 inline 白名单 + `iframe sandbox`；
  CI tag 名改为 `env` 传参并加引号，消除命令注入面；CSRF 豁免改路径边界匹配并收窄内部备份密钥。
- 🧪 验证：后端 12 段全量 **15,774 passed**（覆盖率 **100.00%**）；前端 **348 files / 7,520 tests** 全绿；
  flake8 / type-check / lint / 三层对齐 / 文档数字 / CHANGELOG / 硬编码色 / 路由鉴权门禁全部通过。

## 历史亮点（v1.18.38）

- **数据隔离可解释**：数据包导出请求新增 `include_unassigned`（默认 false）与 `unassigned_counts`，
  默认仍按组织隔离；需要上报历史 NULL 记录时必须显式勾选，报表包页面已提供复选框。
- **数据包可校验**：`manifest.data_checksums` 记录每个 `data/<type>.json` 的 SHA256，导入时逐文件校验，
  旧包无校验和显式告警；同时修复**增量导出恒 500**（请求模型缺 `include_unassigned` 字段）。
- **导入三入口同口径**：`/validate`、`/preview`、`/import` 统一使用 `parse_excel`（表头探测/示例行/英文表头一致），
  统一 1000 行上限、县/梯次校验与文件内查重；新增 `validate_county` / `validate_tiered_level` 兼容开关。
- **历史备份可恢复**：恢复后自动执行 `alembic upgrade head`（无版本但已有业务表时 stamp，失败回滚快照）；
  备份验证兼容 `data/assistance.db` 等历史库名，找不到数据库文件时 fail-closed；未含附件时提示人工核对。
- **资源与一致性**：数据库健康检查 6 处连接改 `closing`，`db-optimize` 改同步端点；`data_sync` 的 `skip`
  独立计数不再冒充成功；项目批量恢复/彻底删除逐条计数；政策附件孤儿回收补齐 `category=policies`。
- **运维默认更稳**：每日 03:10 轻量数据库维护（optimize + WAL checkpoint + integrity_check，不 VACUUM）；
  自动/即时备份默认包含 `uploads`，避免库与附件错位（大附件部署可用 `AUTO_BACKUP_INCLUDE_UPLOADS=false` 关闭）。
- 🧪 验证：后端 12 段全量 **15,712 passed**（覆盖率 **100.00%**）；前端 **348 files / 7,520 tests** 全绿；
  flake8 / type-check / lint / 三层对齐 / 文档数字 / CHANGELOG / 硬编码色 / 路由鉴权门禁全部通过。

## 历史亮点（v1.18.37）

- **安装器不再被 VC++ 校验卡死**：VC++ Redistributable 是可选双保险（应用已由 PyInstaller
  捆绑 `VCRUNTIME140/MSVCP140`），哈希不符时改为**告警并跳过该组件**，不再在升级到 4% 时
  `Abort`；同时修正 NSIS 钩子的双反斜杠路径并给校验脚本加重试。
- **打包冒烟自隔离**：`scripts/smoke_test_packaged_backend.ps1` 默认使用私有
  `APPDATA`/`LOCALAPPDATA` 并自动注入 `FRONTEND_DIST_PATH`，受限沙箱/CI 可直接对安装包
  解包产物验证「装完能启动」，不再因写 AppData 被阻断而假挂起。
- **签名版安装包（内网自签名）**：CI 用 `signtool` 对后端 exe、安装器与卸载器签名，
  并以签名者指纹口径验签（不写运行器根存储）；目标机通过 GPO 或
  `certutil -addstore -f Root MRRS-Internal-CodeSigning.cer` 信任后签名状态显示为 Valid。
  安装包内置 VC++ Redistributable 与全部运行时，离线下载即可安装。
- **组织策略树授权**：上级按组织树配置差异矩阵，服务端按继承规则计算每个单位的**有效矩阵**并
  逐单位生成既有 `r33-grant-package` v1 包（`POST /org-grants/{id}/export-branch` 打 zip +
  manifest + sha256，空矩阵跳过并告警）；下级仍用现有导入页，协议零改动、数据库零迁移。
  前端授权页改为「组织树 + 四态矩阵（继承/可操作/只读/不开放）+ 来源展示 + 导出本子树」。
- **表格填报导入修复**：修复官方模板「示例行」注释导致的**静默 0 条导入**——只有「示例首列值 +
  示例行注释」同时命中才跳过，真实数据照常入库；解析不到数据行时返回 400 并给出填写指引，
  不再出现“提示成功但一条没进”。新增**一户一档**表格导入。
- **填报表格导出与回导**：`GET /import/export-fill` 按官方模板表头导出并追加 `ID` 列，
  支持**单条**（指定 ID）与**批量**（留空）导出；带 ID 回导按数据权限范围更新原记录，
  无 ID 行保持增量新增；帮扶村/项目/资金/学校/一户一档五类实体全覆盖。
- **历史版本数据恢复**：备份 manifest 增 `format_version=2 / app_version / schema_revision`；
  恢复时多路径回退定位旧备份，无 `alembic_version` 的极老备份按可升级处理，并新增 SQLite
  版本回退工具（<3.35 无 `DROP COLUMN`、<3.25 无 `RENAME COLUMN` 时自动重建表）。
- **运维收敛**：组织级 `data_scope` 影子观测（默认 `off`，不改变查询结果）；写闸门
  `grant_guard` 与组织模块策略共用判定，**更严者生效**，默认行为不变。
- 🧪 验证：后端 12 段全量 **15,689 passed**（覆盖率 **100.00%**，48,189 行 / 12,160 分支）；
  前端 **348 files / 7,515 tests** 全绿；flake8 / type-check / lint / 三层对齐 / 文档数字 /
  CHANGELOG / 硬编码色 / 路由鉴权门禁全部通过。

## 历史亮点（v1.18.34）

- **桌面壳安全寿命**：Electron `33.3.1`（2025-04 已 EOL，Chromium 130）升级到
  `45.2.1`；Chromium 130 命中的 V8 CVE-2025-6554（CISA KEV 在野）不再暴露。
- **导入可预览、可回滚**：新增 `POST /api/v1/data-packages/{id}/dry-run`，先返回
  「将新增 / 将覆盖 / 被拒绝」三组计数与拒绝明细，再走原有的一次性 savepoint 提交；
  演练**只读**，不写库、不改包状态。
- **运维看得见**：`GET /api/v1/system/metrics` 新增 `business`（导入/导出/备份/权限包
  导入计数）与 `observability`（慢请求 TOP、导入失败率）；系统监控页新增可观测性面板。
- **关键路径故障注入 + 并发用例**：坏 zip、confirm 中途异常回滚（含失败计数）、
  独占写锁双线程互斥与同线程重入超时，全部进回归集。
- **依赖安全扫描**：`pip-audit` + `npm audit --audit-level=high` 已是 PR Checks 的
  固定 job（本版复核仍全绿）。
- 🧪 验证与安装包：见
  [v1.18.34 发布说明](docs/04-部署文档/RELEASE_NOTES-v1.18.34.md)（全量回归数字、
  三平台产物与 SHA256）。

## 历史亮点（v1.18.33）

- **审计报告「立即 5 项 + 短期 7 项」全部落地**（对应
  [全面审查与修复报告](docs/03-开发文档/09-审计报告/2026-10-31-全面审查与修复报告.md)）：
  异步边界、数据一致性、导出安全、敏感管理面、可观测性五条线。
- **数据包导入不再冻结系统**：确认导入拆一线程池执行（原 `async def` 里跑 120 秒独占写锁，
  期间连 `/health` 都无响应）；主键冲突换 id 后按 ORM 外键元数据重写子表引用
  （项目/经费不再挂错或变孤儿）。
- **导出安全**：`= + - @` 开头的单元格统一加 `'` 前缀（CSV/Excel 公式注入）；
  超 1 万行时返回 `X-Export-*` 响应头并弹「仅导出前 N 条（共 M 条）」，不再静默截断。
- **数据一致性**：决算 `total_remaining` 在经费增删改与审批前重算（已审批不改写）；
  报表模板导入按组织 + `is_active` 精确匹配村，新建项目补 `organization_id`。
- **敏感管理面**：机器码列表/撤销按组织子树过滤；备份默认加密并写审计；
  审计日志删除/改备注收敛为超管；审计列表按组织过滤。
- **可观测性**：JSON 日志带 `request_id`；`/system/metrics` 新增业务计数；
  组织模块策略执行点（默认 shadow）+ 前端按 `visibility=hidden` 隐藏菜单。
- **桌面壳**：Electron 权限处理器默认拒绝摄像头/麦克风/定位/屏幕捕获，仅放行通知、
  剪贴板写入与大屏全屏。
- 🧪 验证：后端 12 段全量 **15,523 passed**（覆盖率 100%）；前端 **348 files / 7,487 tests**；
  main PR Checks **9/9 job 全绿**；`v1.18.33` tag 构建的两个工作流均 success。

## 历史亮点（v1.18.32）

- **导入不再产生"幽灵台账"**：Excel 导入项目 / 资金 / 学校此前不写 `organization_id` /
  `created_by`，非超管账号导入成功后在自己的列表里**一条都看不到**（列表按组织过滤）。
  现与手工创建一致：模板未填组织编码时回落到调用者本组织并记录创建者。
- **批量导出 fail-closed**：组织过滤写成复合条件，账号未绑定组织时整体为假 → 过滤被跳过，
  非超管可**整库导出**（S2 审计红线）。改为"没拿到组织就拒绝"，`validate_batch` 同口径。
- **运维接口收紧**：`/sync/status`、`/sync/dashboard` 返回包名、记录数、操作人、磁盘余量，
  此前任意登录用户可读，现收敛为管理员专属（非管理员 403）。
- **时间口径统一本地时区**：审计「今日操作数」不再北京时间 0–8 点算成昨天；同步仪表盘趋势
  按本地日期分桶；`/auth/me` 最后登录时间不再早 8 小时；90 天未走访预警不再晚一天。
- **展示层三处误判**：资金核定金额为 0 时不再被申请额覆盖（`||` → `??`）；政策搜索状态缺失
  渲染 `—` 而非红色「禁用」；同步日志历史改传后端真实契约 `sync_type`/`limit`（此前参数全被忽略）。
- **质量**：新增 7 例后端 + 1 例前端用例；5 个改动视图行/分支覆盖率 **100%**；
  后端按 CI 同构 12 段全量回归、前端 3 分片全量回归。

## 历史亮点（v1.18.26）

- **全库审计十八批（含 4 个 Critical）**：refresh 此前完全绕过 `token_version`
  吊销（登出/强退后旧 refresh 仍可换 access）；权限包可选认证手写解码绕过黑名单/版本/
  禁用/首登改密四项校验，却用于「重写全库 RBAC」；RBAC 8 个写路由零审计；禁用账号的
  未过期 access 仍全权限。均已修复并补负向回归。
- **学校分析页图表恒空**：前端请求 `page_size=1000` 越过后端 200 上限，每次进入 422 被
  同一 `try` 吞掉。改为按 200 分页拉全量，并加上限防御。
- **维护窗口 fail-open**：豁免原用 `path.endswith("/shutdown")`，任意新路由只要以该后缀
  结尾就自动绕过维护闸门；改为锚定正则并补上 `upload-restore`。
- **审计旁路化**：审计写入改用独立 Session，不再因审计失败回滚调用方业务事务；审计
  `details` 含 `datetime` 时不再整条静默丢失；权限/角色变更全部留痕。
- **数据隔离与错误口径**：批量改删在操作者未绑定组织时 fail-closed；备份恢复不再回传
  含绝对路径的异常原文；`/system/env` 收紧为管理员。
- **质量**：mypy **1310 → 880**（启用 SQLAlchemy 插件，消除 420 个误报）、`as any` 保持
  **0**、静默吞异常 **0**；统一门禁 **35/35 PASS**；后端 **15,523** / 前端 **7,487** 用例。

## 历史亮点（v1.18.25）

- **合并两条并行分支**：main 曾分成「本工作树」与「另一 worktree 的 CI 修复线」两路推进，
  本版把两者合并（58f38aac，**零冲突**），并在合并态上重新跑门禁与测试
- **修掉最后一处过时断言**：`test_coverage_tail_gaps.py` 的敏感表导入用例仍断言「有错误也报成功」，
  与 R20「故障伪装成功」修复后的新契约矛盾 —— 改为断言 `success is False`
- **应用内更新日志在合并后重建**：两侧各自生成的条目叠加会与 CHANGELOG 不一致
  （check_update_log 红），用 `scripts/sync_update_log.py` 重新生成
- **覆盖率缺口补齐**：前端 `analytics/dashboard` 钻取提前返回、`policies/List` 导入兜底、
  `MachineCodeManagement` 的 pass_code 信封、`MonitoringDashboard` 内层 data、
  `ruralWorks/Task` 的 progressFileList 等
- **门禁全绿**：35 道门禁 PASS；`as any` **归零**、静默吞异常 **归零**、
  硬编码色值 137（基线 146，继续只紧不松）

## 历史亮点（v1.18.24）


- **出包链路修复**：v1.18.21~23 三个 tag 构建**全部失败**（自 v1.18.17 后再无安装包），
  根因是两处发布流水线缺陷 —— Windows 侧 `npm ci` 网络抖动直接堵死构建、
  ARM64 侧"构建成功却无产物"（退避 `sleep` 被当成 `echo` 参数 + 循环后没有失败出口）
- **加固**：两个平台的前端依赖安装都改为三次退避 + npm fetch 重试参数；
  容器内 `npm install` 同样加退避，三次仍失败才显式报错
- **发布说明补齐**：新增 v1.18.18→v1.18.21 的发布说明，Release 正文不再落到兜底占位

## 历史亮点（v1.18.23）

- **门禁统一入口 `scripts/run_gates.py`**：29 道门禁的「在哪跑 / 带什么参数 / 编码怎么设」
  固化成注册表，本地一条命令与 CI 同款；收口实测 **34 道 PASS / 0 FAIL / 0 SKIP**。
  背景很实在：一天内三次"门禁自己跑不起来"（cwd 错、缺 `--json`、GBK 控制台崩），
  差点被误判成代码红
- **新增三道门禁**：`no-print`（桌面端没有控制台，`print` 输出用户和排障都看不到）、
  `dist_size`（前端产物体积棘轮，当前 9.2 MB / 674 文件 / 114 个 .br）、
  `bench`（关键路径性能基线，5,000 行 xlsx 解析 0.32s / CSV 导出 0.005s / 模板生成 0.05s；只报警不阻断）
- **修掉一处真实回归**：`milestoneProgress` 在响应体为 `null`/`undefined` 时抛
  `TypeError`（"as any 清零"把守卫改成了只容忍"信封里缺 items 键"）—— 改为显式
  `| null | undefined` + 可选链，**不**回退到宽松断言
- **端点计数口径写明**：`check_doc_numbers` 统计 `/api` 前缀端点 **845**；全部 FastAPI 路由
  合计 **849**（含 `/health`、`/favicon.ico`、`/version.json`、SPA catch-all）。两个数字是口径差异，
  不是删了接口
- **分段测试执行器加单实例锁**：根治"并发跑全量 → `.coverage` 被重置 → 覆盖率假红"
- **技术债继续单向下压**：mypy **1394 → 1385**；`as any` **196 → 172**

## 历史亮点（v1.18.18）

- **修掉 6 个系统接口全部不可达**：`system.py` 与聚合器重复加了 `/system` 前缀，实际注册成 `/api/v1/system/system/info` —— 正确路径**全部 404**（含关机/重启），因无人调用一直没被发现；顺带清掉 `config_package` 重复注册多出的 4 条错误路径，路由总数 853 → 849
- **新增路由认证覆盖门禁**：`api_v1_router` 无全局认证依赖，少写一行 `Depends` 就是越权入口；门禁用运行时依赖树递归判定，58 个无认证路由逐个核查并登记理由（**无真实漏洞**）
- **修掉一处用户可见的乱码报错**：加密包版本不匹配时原先把 bytes 直接拼进消息，
  用户看到 `b'9.9'`；非法版本字节更会变成**不可见控制符**（冒号后一片空白）。
  现统一渲染为 `不支持的版本: 9.9（本机支持 1.0）`，非法字节转义为 `\xNN`
- **修掉"把内建函数当类型注解"**：`Optional[any]` / `value: any` 里的 `any` 是内建函数，
  注解零约束却静默生效 —— 改为 `Optional[Any]` / `Any`
- **技术债棘轮首次下调**：mypy 1394 → **1391**，`as any` 196 / `except Exception` 802 持平
- **核查留痕**：逐条核对 mypy 高风险类别与 129 处宽泛 `except`，把"疑似但实为误报"
  的结论写进 CHANGELOG，避免下次重复排查

## 历史亮点（v1.18.17）

- **技术债棘轮上线**：mypy 错误数 / 前端 `as any` / 后端 `except Exception` 三类此前
  无人看管的指标装上了闸门 —— 基线存**数量 + 精确位置**，超限直接列出新增项；
  `--update` 只许下调，上调需 PR 说明理由
- **修掉新门禁自身两个会失效的点**：① 基线 1393 与实测 1394 不一致（一提交就红，
  核实为存量口径偏差后按实测重建）；② mypy 解析失败时原会**静默按 0 放行** ——
  改为 fail-closed（exit 2），不再是 `|| true` 换马甲
- **CI 固定 `mypy==1.19.1`**：棘轮把计数当上限守着，不 pin 则上游换规则就能让全量计数漂移
- **Python 3.13 兼容**：`rapidocr-onnxruntime` 加 `python_version < "3.13"` 标记，
  3.13 下不再让整个 `pip install -r requirements.txt` 失败（OCR 走既有 503 降级）
- **门禁隔离**：三层对齐的参照库落仓库内临时目录，清理失败不再带崩门禁进程

## 历史亮点（v1.18.16）

- **修掉发布流水线的竞态缺陷**：Windows 作业的 electron-builder 在有 `GH_TOKEN` 时
  会按 `onTagOrDraft` 自行发布；若 ARM64 作业先把 Release 发成正式版，它判定
  「existing type not compatible」→ **exe/blockmap/latest.yml 全部跳过**，
  v1.18.15 因此只剩 6 个资产（v1.18.14 是 8 个）。现改 `--publish never`，
  上传统一由 softprops 负责，并把两个元数据文件显式列入清单
- **新增构建期守卫**：NSIS 构建缺 `latest.yml` / `.exe.blockmap` 直接失败并打印 dist 清单，
  不让「Release 少文件」留到发版后才发现
- **依赖版本 pin**：`bcrypt==5.0.0` / `cryptography==50.0.2` / `setuptools==84.2.1` /
  `wheel==0.48.0` —— 此前本地 bcrypt 4.0.1、CI 实装 5.0.0，本地与 CI 测的不是同一套依赖
- **纠正一处文档误述**：`latest.yml` 不是「Windows 自动更新所需」——本系统没有
  `electron-updater` 也没有更新检查代码（离线部署，升级 = 覆盖安装）
- **docs/INDEX 补齐 12 篇漏收录文档**（7 篇 ADR + 4 篇 Agent 约定 + 通知 UI 规范）

## 历史亮点（v1.18.15）

- **帮扶村「分段数据」导入失败时能看到原因了**：此前导入结束只报「成功 5 条、失败 3 条」，
  既不知道是哪一行、也不知道为什么，只能整份重来。现在三个失败分支
  （表头未识别 / 行内有内容但全部列转换失败 / 写库异常）都会记下
  **Excel 行号 + 字段模型 + 年份 + 异常栈**，现场把日志发给运维即可定位
- **表头识别失败不再静默白导**：模板列名被改或贴错工作表时，整表按失败计数并明确告警
- **文档与三份 PPT 的实测数字全部追平真值**：后端 14,870 / 前端 7,374 / 合计 22,244，
  此前 PPT 停留在 v1.18.8 的旧值（14,722 / 7,356），与 README 自相矛盾
- **仓库卫生**：清理 1,405 个测试残留目录（6.6 GB）；`.gitignore` 补齐
  `backend/verify_*/` 等三类每次跑测试都会新生的目录

## 历史亮点（v1.18.14）

- **组织编码接入权威行政区划表**：新增 `backend/app/data/admin_divisions.json`（省级 34 全量、
  贵州 9 市州 + 88 县级全量，取自仓库内置 geojson adcode，另存区划调整换码），
  落库前统一校验 **存在性 + 层级 + 父子同区划 + 别名归一**
- **修掉 4 个真实缺陷**（均由「黔南州代码 522700」这条反馈顺线查出）：
  ① 初始化建根组织时编码被**随机替换**成 `ORG-XXXXXXXX`（实测传 522700 落库 ORG-848B7F7C）；
  ② 初始化**强制省级编码**，黔南州（市州级）首启必被拒；③ 不校验代码**是否真实存在**
  （522799 能入库）；④ 不校验**父子同区划**（都匀市 522701 能挂到贵阳市 520100 下，
  组织树与数据权限会把黔南的县市算进贵阳子树）
- **越权探测顺带修复**：`POST /organizations` 改为**越权 403 先行**，越权者无法再用
  400/其它响应差异反推其它分支的组织编码（编码是跨机匹配标识，可枚举即信息泄漏）
- **缺表自动降级**：权威表文件缺失/损坏时回落「末位规律」并告警，绝不因缺文件把合法编码判非法
- **历史亮点（v1.18.1 起）**：

- **登录页务实化改造**：修掉「注册账户」死链（默认不开放自助注册却无条件显示，现已按 `public-config` 显隐、
  取不到即隐藏）；被锁定/限流时显示**倒计时并禁用按钮**；失败即清空密码并聚焦；CapsLock 提示；
  2FA 满 6 位自动提交；背景 12 张 3.51MB 轮播 → 1 张静态图（**净减 3.16MB**）
- **顺手修掉的真 bug**：`authStore.login` 读 `data.message` 而 FastAPI 返回 `detail` →
  后端中文错误文案全部丢失（用户看到 `Request failed with status code 423`），已按
  `detail → message → err.message` 取值并透出 `httpStatus`
- **R35 三层对齐门禁**：一次比对 **前端 API 路径 ↔ 后端路由**、**ORM 模型 ↔ 数据库 schema**、
  **前端 TS interface ↔ 后端 Pydantic 字段**，专治"单测全绿、真机全废"；上线即抓到两处契约漂移
  （行业模型列名与 `r42` 迁移不一致、数据上报 schema 字段名与 service 返回不一致）并已修复
- **100% 覆盖率门禁真绿复验**：发现 `backend/.coveragerc` 被误删导致 `fail_under=100` 静默失效
  （12/12 段"通过"实为 99%），恢复后补齐 7 处缺口，现为 **46,243 语句 / 11,560 分支，Miss 0 / BrPart 0**
- **离线可靠性**：备份携带 PII 密钥指纹（跨机恢复 409 + 显式放行 + 审计）、备份启动补跑、
  `OFFLINE_MODE` 统一开关、`/health` 暴露时钟漂移与 WAL 状态
- **介质链路治理**（v1.17.0 起）：四类包统一**整包查重（SHA256）+ 导入台账 + 回执**、
  **来源单位码核对**防包导错组织树、`GET /api/v1/system/self-check` 一次体检 6 项

## 项目状态

| 指标 | 结果 |
|------|------|
| 后端测试 | **17,770 用例**（v1.19.20 收集数；最近一次 12 段全量为 v1.19.19 的 17,623 用例通过、0 skipped；v1.19.20 新增/相关定向回归全部通过，全量以 CI 4 分片矩阵与覆盖率 100% 门禁为最终口径） |
| 前端测试 | **7,882 passed**（365 个 `.test.ts`），0 失败 |
| 后端覆盖率 | **100%**（可覆盖集口径，门禁 `backend/.coveragerc` fail_under=100） |
| 分支覆盖 | **100%**（`.coveragerc` `branch=True` 严格门禁 + 棘轮基线 100.0） |
| 前端覆盖率 | **100%**（门禁 `vitest.config.ts` 12 组 glob 阈值 ×100） |
| Flake8 | 0 错误, 0 警告 |
| ESLint | 0 错误, 0 警告 |
| Bandit (安全) | 0 高危 |
| vue-tsc | 0 错误 |
| TypeScript | strict: true（全选项启用） |
| Pre-commit | ruff（变更文件）+ flake8/bandit/vue-tsc（推送前） |
| CI/CD | PR Checks + Nightly Full Suite + Codecov |
| Sass | 1.101.0（modern-compiler API） |
| 角色体系 | 固定 4 角色 (super_admin/admin/user/viewer)；RBAC 角色仅服务权限包 |
| UI 设计系统 | **UI v2.0**：主题 3 套（军绿默认 / 深色大屏 / 户外高对比）+ 显示偏好 4 档（字号/密度/高对比/简化，localStorage `ui:prefs`）+ 三档场景预设（标准/紧凑/演示，首次启动按视口自适应）+ 统一 Token/组件类 |
| 前端质量门禁 | 视觉回归基线 44 个关键页面（`tests/e2e/visual`）+ Token 契约测试（`tests/unit/ui`）+ 硬编码色棘轮 **121**（39 个文件；基线 345 → 121，只紧不松） |

| 预防门禁 | 6 个棘轮扫描器（os._exit / 上传限长 / 无界读 / 子进程编码 / 目录替换 / 周期任务注册）接入 CI，NEW=0 |
| 深审台账 | OCR 2026-09-17 全量审查的 358 条 critical/high 已逐条复核（LIVE 337 条），本轮处置与遗留见 `deliverables/ocr-findings-ledger-2026-09-30.md` |
| 真实 HTTP 探测 | 11 个探针脚本（`backend/tests/probe/`，覆盖认证/帮扶村/学校/经费/项目/政策/组织/报表/备份/审批/数据包），**与运行时刻/时区无关**（v1.12.11 起 `probe_r10` 的 `next_send_at` 断言按本地语义解析带偏移的 ISO） |

> **最近一次全量验证（历史）**: 2026-12-30（v1.19.19 发布前复检）— 后端 **17,623** 用例（本地 12 段等价，0 skipped）、
> 前端 **365 个 `.test.ts` / 7,882 用例**、
> Electron 外壳 **25 用例**；质量门禁脚本全绿（`run_gates.py --slow`：52 PASS / 1 SKIP / 0 FAIL；唯一 SKIP 为本地未构建冻结包的 `frozen_smoke`）。
> 覆盖率门禁：后端行+分支 **100%**、前端 12 组 glob 阈值 **100%**（CI 实测，精确分母以 CI 报告为准）。
> flake8 app 0 / vue-tsc 0 / 源码 eslint 0；Alembic 单 head；
> 三层对齐、菜单对齐、同步覆盖率、零断言棘轮、迁移自证等门禁全绿。

## 快速开始

### 系统要求

| 项目 | 最低要求 | 推荐配置 |
|------|---------|---------|
| 操作系统 | Windows 10 / 麒麟 V10 ARM64 | Windows 10/11 64位 |
| 内存 | 4 GB | 8 GB |
| 硬盘 | 2 GB | 5 GB |

> **离线设计**：安装包内置所有运行时，无需安装 Python/Node.js。

### 一键启动

```bash
scripts\start-all.bat      # 启动所有服务
scripts\stop-all.bat       # 停止所有服务
```

### 开发环境

```bash
# 一键初始化开发环境
scripts\dev-setup.bat        # Windows
bash scripts/dev-setup.sh    # Linux

# 或手动
cd backend && python -m venv .venv && pip install -r requirements.txt && python start.py
cd frontend && npm install && npm run dev
```

### 部署安全必配项（发布版）

> 完整口径见 [部署文档总览](docs/04-部署文档/README.md) 的「部署前置检查（安全红线）」。

- **多机 / 局域网 / 非回环部署**：所有实例必须配置**同一**随机 `PASS_CODE_SECRET`（否则非本机自助注册 fail-closed 403）。
- **viewer 为严格只读**：写操作（含直连 API）服务端一律 403；需要录入/审批请用 `user` 及以上角色。
- **R33 单位授权包**：上级配置 `GRANT_SIGNING_KEY`（Ed25519 私钥，保密勿入库）签发授权包；下级配置 `GRANT_PUBKEY` 验签。`GRANT_ALLOW_UNSIGNED` 默认 `true`（兼容离线摆渡）；生产建议配置公钥，如需“无签名/无法验签一律拒收”再显式设 `false`。
- **R33 写收窄** `GRANT_GUARD_MODE` 默认 `off`（仅菜单裁剪生效）；可选 `shadow`（只记日志）→ `enforce`（越权写 403），生产建议先 shadow 观察再 enforce。

### 访问地址与默认账号

| 服务 | 地址 |
|------|------|
| 前端（开发） | http://localhost:5173 |
| 前端（生产） | http://localhost:8000 |
| API 文档 | http://localhost:8000/docs |

默认账号: `admin` / `zgcZGC733035#`（出厂口令；`DEFAULT_ADMIN_PASSWORD` 环境变量可覆盖，
保密部署务必覆盖）—— **首次登录强制修改密码**，改密前其它 API 一律 403

## 技术栈

### 后端
- **框架**: FastAPI + SQLAlchemy 2.0 + Pydantic
- **数据库**: SQLite（`backend/data/rural_revitalization.db`）
- **认证**: JWT + bcrypt + 机器码绑定 + 通行码验证（三级回退）+ 2FA
- **缓存**: diskcache + 内存 LRU
- **任务**: threading.Timer 定时调度（备份计划/KPI预计算/异常检测, APScheduler 已移除）
- **角色体系**: 4 核心角色（super_admin/admin/user/viewer）+ `normalize_role()` 向后兼容
- **离线 OCR**: `rapidocr-onnxruntime==1.4.4`（CPU/离线，识别经费凭证金额与日期；**Windows 与 ARM64 安装包均内置模型**。ARM64 侧改用 `opencv-python-headless` + 构建期冒烟，避免为 OCR 引入图形栈依赖；ARM64 安装包体积因此增加约 65–80 MB，前提是目标机 glibc ≥ 2.28）
- **依赖自检**: 运行时依赖登记在 `backend/app/core/required_packages.py`（必需/可选/仅开发三级），
  启动自检与 `GET /api/v1/env/check` 按 **import 名** 校验；自包含安装包不误报、不给无效 pip 建议
- **打包**: PyInstaller（x64 + ARM64）+ electron-builder（NSIS 安装包）

### 前端
- **框架**: Vue 3 + TypeScript + Vite
- **UI**: Element Plus + ECharts + Leaflet；**UI v2.0 设计系统**（`tokens.scss`：主色阶/卡片边框/两级阴影/三档圆角/字号 calc 缩放/行高 1.6/tabular-nums）
- **主题与显示偏好**: 主题 3 套（军绿默认 / 深色大屏 `dark-bigscreen` / 户外高对比 `outdoor`）；显示偏好 4 档（字号 compact/standard/large、密度 comfortable/compact、高对比、简化模式；localStorage `ui:prefs` + `<html data-*>`），外观设置面板统一入口
- **导航**: 后端单一菜单源（`menus.py` v2 `sections`+`flat_keys`，6 板块 / 104 key / 85 带 path 入口 / 15 legacy）数据驱动侧栏/移动端/权限面板；Ctrl+K 命令面板 + 收藏/最近访问；7 板块默认折叠、可展开（`nav:expanded-sections`）；侧栏当前板块金色竖条 + 收起态浮层 + 面包屑「板块 › 页面」；v1.15.15 起「一户一档」入口并入帮扶村「年度数据管理」页（`households` key 转 legacy，路由 `meta.menuKey` 跟随 `villages`）
- **组件体系**: 全局类 `.app-card/.app-stat-card/.app-empty/.app-loading/.app-error/.app-table-toolbar` + `components/common/` 通用组件 10 个（BaseChart/BulkPasteDialog/ChangeHistoryDialog/ChartErrorState/ErrorBoundary/GuizhouRegionSelector/MoneyText/PageHeader/StatsCard/VirtualList）
- **状态**: Pinia
- **测试**: Vitest + Playwright；视觉回归基线（44 个关键页面 DOM 结构快照）+ Token 契约测试
- **代码质量**: ESLint + Prettier + lint-staged

### 桌面
- **壳**: Electron 45 + electron-builder
- **安装**: NSIS (Windows) / dpkg-deb (Linux ARM64)

## 测试体系

| 测试类型 | 工具 | 数量 | 覆盖范围 |
|---------|------|------|---------|
| 后端测试（全量） | pytest | 17,590（0 skipped；行+分支覆盖率 100%） | API/Service/Core/Model/Utils 全覆盖 |
| 后端集成测试 | pytest | 8 套 | Auth/Users/Policies/Search/Audit/API |
| 后端安全测试 | pytest | 3 套 | Data Isolation/Audit/Retry |
| 前端单元测试 | Vitest | 7,882（365 文件） | API/Store/Component/Composable/Utils |
| E2E 测试 | Playwright | 154+ 流程（18 个 spec） | Login/Dashboard/Projects/Approval/Funds/导航正确性/响应时间 |
| 视觉回归 | Playwright | 44 个关键页面（DOM 结构快照，非像素；含 26 个 tab 与 4 个表单） | 工作台/帮扶村/项目/经费/一户一档/影像库/消费帮扶/系统管理/数据校验/大屏 等 |
| UI Token 契约 | Vitest | `tests/unit/ui/ui-tokens.test.ts` | 主题 3 套/字号缩放/密度/高对比/简化/大屏字号档/全局类 |
| 性能测试 | Locust | 配置可用 | 负载测试 |
| 属性测试 | fast-check | 多组 | 组件属性验证 |
| 无障碍测试 | Vitest | 多组 | ARIA/键盘/颜色对比度 |
| 安全扫描 | Bandit | 0 高危 | SQL注入/密码/加密 |
| 代码检查 | Flake8/ESLint | 0 错误 | Python + Vue/TS |

### 运行测试

```bash
# 后端
cd backend && pytest tests/ -q --tb=short

# 前端
cd frontend && npm test

# 前端视觉回归基线（44 个关键页面 DOM 结构快照）
cd frontend && npx playwright test tests/e2e/visual --reporter=list

# UI Token 契约（主题 3 套 / 显示偏好 / 全局类）
cd frontend && npx vitest run tests/unit/ui/ui-tokens.test.ts

# 全量（不含 E2E）—— 有 make 的环境用 make test；Windows 无 make 时逐条执行
cd backend && .venv/Scripts/python.exe -m pytest tests/ -q --cov=app
cd frontend && npm test -- --run

# E2E (Docker)
docker compose -f docker-compose.yml -f docker/docker-compose.e2e.yml --profile e2e up

# 覆盖率
cd backend && pytest --cov=app --cov-report=html
cd frontend && npm run test:coverage
```

## 开发工具链

```bash
# 代码格式化与检查
cd frontend && npm run lint            # ESLint 自动修复
cd frontend && npm run type-check      # TypeScript 类型检查
cd backend && flake8 app/ --max-line-length=120
cd backend && bandit -r app/

# Pre-commit hooks（推荐安装）
pip install pre-commit && pre-commit install
npx lint-staged                        # 仅检查暂存文件

# 构建（两种方式，产物一致）
# ① 推荐：推 tag 由 GitHub Actions 一次产出两个安装包并发布 Release
#    发布前置条件：main 分支最近一次 PR Checks 必须为 success（tag 构建会自动校验）；
#    tag 构建只做发布专项门禁（Windows 敏感子集 + 前端类型/导航子集 + 自包含冒烟），
#    全量测试由 main 的 PR Checks 与 Nightly 承担，避免重复全量造成随机失败。
git tag v1.13.1 && git push origin v1.13.1     # → Windows x64 .exe + 麒麟 ARM64 .deb
# ② 本地（Windows 无 make 时）：fetch_vcredist → 前端构建 → 同步 → PyInstaller → electron-builder
powershell -ExecutionPolicy Bypass -File scripts/build/fetch_vcredist.ps1
cd frontend && npm run build && cd .. && cmd /c scripts\build\sync-frontend-dist.bat
cd backend && .venv/Scripts/python.exe -m PyInstaller assistance-backend.spec --clean --noconfirm && cd ..
npx electron-builder --win --x64     # 产物：dist/electron/MRRS-Setup-<版本>-x64.exe
npm run verify:installer             # 必跑：校验安装包真的带 7z 载荷（残缺包双击会报
                                     # 「Error writing temporary file」，与 %TEMP% 无关）
```

> 构建 NSIS 安装包（780 MB → 330 MB 压缩）请**放后台跑，勿中途关窗口**：压缩被打断会
> 留下只有外壳的 489 KB 半成品。`npm run verify:installer` 失败时会把产物改名 `.invalid`
> 并退出 1；`npm run build:win` 已自动串接该门禁，CI 出包也会在发布前再验一次。

## CI/CD 流水线

| 流水线 | 触发条件 | 内容 |
|--------|---------|------|
| **PR Checks**（8 作业） | Pull Request | 后端测试 + 覆盖率门禁（`.coveragerc` fail_under=100）+ **升级排练（最近发布标签的旧库 → 当前 head，数据/表/完整性校验）** + 前端检查 + lint + security + **static-analysis（6 个预防棘轮 + 原始 SQL 豁免 + 菜单/版本/迁移门禁）** + E2E + **windows-smoke** |
| **Nightly Full** | 每日凌晨2:00 UTC | 全量测试 + 覆盖率报告 + Codecov + JUnit 报告 |
| **Build Windows x64** | **tag v\*** / 手动 | 发布专项门禁（main PR Checks 绿 + Windows 敏感测试子集 + 前端类型/导航子集） → PyInstaller onedir + electron-builder NSIS → **安装包自包含冒烟**（解包后端 /health + 运行库/DLL 断言）→ Release |
| **Build ARM64 deb** | **tag v\*** / 手动 | Docker Buildx QEMU（复用同一构建缓存）→ standalone DEB + Electron DEB → Release |

## 项目结构

```
├── backend/app/              # 后端（FastAPI，448 个 py / 12 万+ 行）
│   ├── api/v1/               # API 接口层（55 个路由模块文件 + 5 子包；919 个端点）
│   ├── core/                 # 核心：config, security, database, transaction, cache, maintenance(维护闸门)
│   ├── models/               # SQLAlchemy 数据模型（70 个文件 / 130 张业务表（含新建 8 张）+ 9 张控制面表）
│   ├── services/             # 业务逻辑层（136 个服务文件 = 顶层 122 + 5 个子包 14，含 ocr_service / household_service / media_service / report_package_service）
│   ├── middleware/           # CSRF, 审计, 请求日志, 指标, maintenance_gate(写请求闸门)
│   └── startup/              # 启动钩子（种子/监控/恢复/环境自检 + 组织树自愈）
├── frontend/src/             # 前端（Vue 3 + TypeScript，376 个源文件：159 个页面 .vue / 36 个组件 .vue / 63 个 API 模块）
│   ├── views/                # 页面视图（含 system/console 6 聚合页、households 一户一档、media 影像库、consumption 消费帮扶）
│   ├── components/           # 通用 + 业务组件（common/ 6 个通用组件、nav/ 菜单搜索、settings/ 外观设置）
│   ├── composables/          # 组合式函数（useUiPrefs 显示偏好、useRecentMenus / useMenuFavorites）
│   ├── layouts/              # 主框架（数据驱动侧栏 + 当前板块金色竖条 + 收起浮层 + 面包屑）
│   ├── styles/               # 样式体系（tokens.scss 设计 Token；components/{card,states,dialog,ui-v2,…}.scss 全局模板）
│   ├── stores/               # Pinia 状态（menu.ts 消费后端 v2 菜单；config.ts 主题）
│   └── utils/                # 工具函数
├── electron/                 # Electron 桌面壳
├── docker/                   # 多架构 Dockerfile + E2E compose
├── deploy/                   # 麒麟 V10 systemd + DEBIAN 配置
├── k8s/                      # Kubernetes 部署清单
├── nginx/                    # Nginx 反向代理配置
├── scripts/                  # 管理/运维脚本
├── build-scripts/            # electron-builder NSIS 钩子 + 构建配置
├── docs/                     # 项目文档
├── .github/workflows/        # CI/CD（PR Checks + Nightly + Build）
└── resources/                # 图标、VC++ 运行库、预置数据库
```

## 许可证

MIT License - 详见 [LICENSE](LICENSE)

Copyright © 2025-2026 贵州省乡村振兴项目组

## 安装包获取

| 平台 | 安装包 | 获取方式 |
|------|--------|---------|
| Windows 10/11 x64 | `MRRS-Setup-<版本>-x64.exe`（**自包含**，约 365 MB） | GitHub → Releases（推 `v*` 标签由 Actions 自动构建；体积与 SHA256 以 Release 资产的 `SHA256SUMS-windows-x64.txt` 为准） |
| 麒麟 V10 / 统信 UOS ARM64 | **桌面版（推荐）** `MRRS-Setup-<版本>-arm64.deb`（Electron 壳 + 后端 + Web，约 338 MB）；**纯 Web 版** `assistance-management-system_<版本>_arm64.deb`（仅后端 + Web，无桌面壳，约 152 MB，需浏览器访问） | 同上（`build-arm64.yml` 产出；校验见 `SHA256SUMS-electron-deb-arm64.txt` / `SHA256SUMS-standalone-deb-arm64.txt`） |

> **下载通道受限时**：Release 页的「Download」按钮走 `github.com` 主域与 `objects.githubusercontent.com`。
> 实测受限网络/代理环境常只放行 `api.github.com` 与 `objects.githubusercontent.com`，此时浏览器下载会超时。
> 可用 `gh` CLI 或 API 直链（两者走已放行的 API/objects 通道）：
> ```bash
> gh release download v<版本> --repo <owner>/<repo>
> # 或按资产名：--pattern "MRRS-Setup-<版本>-x64.exe"
> ```
> 下载后务必用随包 `SHA256SUMS-*.txt` 校验再分发；涉密环境可先在内网中转一次。

> **安装包自包含清单（目标机器无需预装任何环境）**：Python 3.11 运行时与全部依赖（PyInstaller onedir，`_internal/` 内自带 `python311.dll` / `VCRUNTIME140(1).dll` / `MSVCP140.dll`）+ Electron 45 + Chromium + 前端产物 + Alembic 迁移与首启自建数据库 + reportlab 内置中文字体（PDF 不依赖系统字体）+ **rapidocr-onnxruntime 离线 OCR 模型（Windows 与 ARM64 安装包均内置；模型随包约 15 MB，ARM64 侧要求目标机 glibc ≥ 2.28）** + VC++ Redistributable（安装时校验 SHA256 后静默安装，作为系统级兜底）。
> **运行环境**：Windows 10/11 x64（Electron 45 不支持 Win7/8）；数据写入 `%APPDATA%\Assistance-Management-Information-System`（安装目录只读也可运行）；后端仅监听 `127.0.0.1`，端口被占用时自动切换。
> 本机 Windows 构建产物位于 `dist/electron/MRRS-Setup-<版本>-x64.exe`；发布校验和随 GitHub Release 一起提供。
>
> **装完起不来先看**：[打包态启动排障与离线包验证](docs/04-部署文档/06-打包态启动排障与离线包验证.md)。
> v1.18.29 的 ARM64 安装包曾因 `difflib` 被 PyInstaller spec 排除而在启动时
> `ModuleNotFoundError` 崩溃（源码运行不复现），v1.18.31 已修复，并在四条打包链路接入
> `scripts/verify_frozen_modules.py` 构建期门禁。该文档含：环境变量清单、冻结模块自检命令、
> 打包后端冷启动冒烟步骤、日志位置与症状速查表。

> **安装包已做代码签名（内网自签名证书）**：CI 用 `CN=MRRS Internal Code Signing`
> 自签名证书对安装包与全部 exe 签名，并在构建期按**证书指纹**
> `8203900B6DA54201A49BDAF923B2F20D76CA35A1`（有效期至 2031-11-05）校验通过
> （实测「10 个 exe，有效签名 10，未签名 0，无效 0」）。该证书**不是公共 CA 颁发**，
> 目标机默认不信任，因此首次运行仍可能遇到：
>
> - **SmartScreen**：提示「Windows 已保护你的电脑」→ 点「更多信息」→「仍要运行」。
>   要彻底消除提示，需把随包证书导入本机信任存储（安装器会询问是否自动导入；
>   静默安装 `/S` 跳过该询问，需手动导入）：
>   `certutil -addstore -f Root MRRS-Internal-CodeSigning.cer` 与
>   `certutil -addstore -f TrustedPublisher MRRS-Internal-CodeSigning.cer`
>   （证书随安装包位于 `resources\cert\`；公钥副本见
>   [MRRS-Internal-CodeSigning.cer](docs/04-部署文档/01-Windows部署/MRRS-Internal-CodeSigning.cer)；
>   域环境可用 GPO 统一下发。详见[代码签名接入指南](docs/04-部署文档/01-Windows部署/代码签名.md)）。
> - **Defender 扫描**：首次双击后可能静默扫描数分钟（包体约 365 MB），期间安装程序无响应属正常，
>   请勿重复双击。**2026-10-25 实测（Windows 11 + Defender 实时保护）**：未签名的
>   `MRRS-Setup-1.18.5-x64.exe`（316.7 MB）静默安装（`/S`）在本机 **20 分钟以上仍未启动**
>   （`Start-Process` 挂起、目标目录始终未创建、`MsMpEng` 持续占用 CPU），
>   因此「等一会儿就好」并不总成立。涉密/企业环境请**先报白名单**，或由管理员为安装包目录
>   添加 Defender 排除项后再安装；也可先 `Get-FileHash` 核对 SHA256 再分发
>   （与 `SHA256SUMS-windows-x64.txt` 一致）。

## 近期修复记录

### 2026-11-01（v1.18.33）审计报告「立即 5 项 + 短期 7 项」收口

见上方「本版亮点（v1.18.33）」与
[RELEASE_NOTES-v1.18.33](docs/04-部署文档/RELEASE_NOTES-v1.18.33.md)。

### 2026-11-01（v1.18.31）打包态启动崩溃 + 权限面 10 项收敛

- 🧱 **打包态启动崩溃（P0）**：ARM64 standalone spec 把标准库 `difflib` 放进了 `excludes`，
  而 `backend/app/services/data_cleaning_service.py` 顶层 `from difflib import SequenceMatcher`
  → 安装后后端 `ModuleNotFoundError`、Electron 重启 3 次退出（源码运行不复现）。
  已修 spec 并在 Windows / ARM64 Electron / standalone / deb 四条链路接入
  `scripts/verify_frozen_modules.py` 构建期门禁，`start.py` 增 `BACKEND_IMPORT_CHECK` 自检入口。
- 🔒 **权限包导入提权（阻断）**：`/permission-packages/import|confirm` 曾把 loopback 当免认证通道，
  已登录 viewer 可导入自造包把自己改成 `super_admin`/`data_scope=all`。现在非管理员一律 403，
  匿名仅允许「回环 + 空库」首装，非特权导入自动降级 `super_admin→admin`、`all→org`。
- 🔒 **「仅超级管理员」端点实际只校验 `is_admin`**：新增 `require_superuser`，把备份创建/下载/
  预览/校验/恢复、PII 主密钥导出导入、关机/重启、`PUT /system/config`、配置包导入共 15 处收紧。
- 🔒 **组织通行码跨组织越权**：校验码、通行码列表/导出、删除全部按 `assert_org_reachable` +
  组织子树过滤（无组织归属 fail-closed 空集）。
- 🔒 **审计日志可被部门级 admin 批量删除**（且删除留痕可被再次删除以闭合证据链）：删除/改写改仅超管。
- 🔒 **前端**：自动锁屏标记改落 localStorage（新标签页不再绕过）；登出先吊销再冻结请求
  （原先 `/auth/logout` 被拦截器取消、服务端不吊销）；导入失败明细逐项 `escapeHtml`；登出清表单草稿。
- 🛡 **媒体链路**：`resolve_upload_file` 增加越界断言（符号链接逃逸）、5000 万像素上限、
  对比图单元格宽度上限（超宽图不再撑爆内存）。
- 🧪 验证：后端 18 个相关文件 449 passed、flake8 rc=0；前端 6 个测试文件 159 passed、`vue-tsc` exit 0；
  打包后端冷启动 18s 内 `/health/liveness` 200。详见
  [打包态启动排障与离线包验证](docs/04-部署文档/06-打包态启动排障与离线包验证.md)。

### 2026-10-29（v1.18.26）全库审计收口 + 认证/权限 Critical 修复

- 🔒 **refresh 令牌绕过吊销**：`validate_token` 漏比对 `token_version`，登出/强退后旧
  refresh 仍可换发 access；已补版本校验并吊销该 refresh。
- 🔒 **权限包可选认证绕过四项校验**：黑名单 / token_version / is_active / 首登改密全部跳过，
  却用于重写全库 RBAC；改为复用 `get_current_user` 完整链路。
- 🔒 **维护窗口 fail-open**：豁免从 `endswith` 改锚定正则，避免新路由因后缀自动继承豁免。
- 🔒 **审计完整性**：审计写入独立 Session（不再回滚业务事务）、`datetime` 序列化安全、
  RBAC 权限/角色变更全量留痕。
- 🐞 **学校分析页恒空**：`page_size=1000` 越 200 上限导致每次 422；改分页拉全量。
- ⚙️ **质量**：mypy 1310→880、`as any` 0、34 道门禁全绿。

### 2026-10-24（v1.18.1）登录门面重构 + 三层对齐门禁 + 门禁真绿复验

- 🐞 **登录页「注册账户」是死链**：`SELF_REGISTER_MODE` 默认 `off`（不开放自助注册），但前端**无条件显示**注册入口，
  而后端早已提供 `GET /api/v1/auth/public-config`、前端一次都没调用。现按配置显隐，**取不到配置即隐藏**（fail-closed）。
- 🐞 **后端中文错误文案全部丢失**：`authStore.login` 读 `err.response.data.message`，而 FastAPI 返回 `{detail}` ——
  用户被锁定时看到的是 `Request failed with status code 423`，而不是「账户已锁定，请30分钟后再试」。
  改为 `detail → message → err.message`，并透出可选 `httpStatus`。
- ✨ **锁定/限流可见化**：`public-config` 新增 `lockout_minutes` / `max_failed_attempts`，
  登录页显示「请稍候 30 分 00 秒」倒计时并禁用按钮；403 未授权本机额外给「去获取机器码」直达。
- ✨ **登录页其余打磨**：失败即清空密码并聚焦、CapsLock 提示、2FA 满 6 位自动提交、「首次使用？」三步引导；
  背景 12 张 3.51MB 轮播 → 1 张静态图（**净减 3.16MB**）。
- 🔒 **R35 三层对齐门禁**（`scripts/check_stack_alignment.py`）：前端 API 路径 ↔ 后端路由、ORM 模型 ↔ 数据库 schema、
  前后端字段三轴一次比对。上线即抓到两处真漂移：行业模型列名与 `r42` 迁移不一致、
  `DataReportStatistics` 前端缺 `pending`，均已修复。
- 🔒 **100% 覆盖率门禁曾静默失效**：`backend/.coveragerc` 被误删 → `fail_under=100` 不再生效，
  分段执行器报的 12/12「全绿」实际只有 99%。恢复配置并补齐 7 处缺口后为
  **45,782 语句 / 11,376 分支，Miss 0 / BrPart 0**。
- 🐞 **备份上传恢复的临时包泄漏**：密钥指纹不一致（409）时未清理已落盘的临时包，
  每次跨机误导入都会留下一个可能上 GB 的残包；现按「存在则删、失败只记日志」处理且保持 409 语义。

### 2026-10-24（v1.17.3）端到端排查修复 + 死代码清理

- 🐞 **组织创建在真实 HTTP 下必然失败（严重）**：`OrganizationCreate` 漏掉 `code` 字段，而端点创建路径
  直接读 `data.code` —— 单测用 MagicMock 传 `data` 不会暴露，**新装机器因此无法创建任何组织**。
  已补 `code` 必填（6 位），`OrganizationUpdate.code` 改为可选（编码只读语义）。
- 🧭 **系统自检端点路径错位**：模块注册在 `/api/v1/self-check`（根级），前端与文档调用
  `/api/v1/system/self-check` → 设置页自检卡片恒 404。改为经 `system` 包聚合注册并移除根级重复注册。
- 🧪 **防回归**：新增 `test_p3_org_create_http_contract.py`（8 例，只走 TestClient 锁定 422 契约）；
  自检路径契约用例断言前后端一致；补齐 `test_v1129_r2_system_api.py` 漏传的 `organization_code`。
- 🧹 **死代码清理**：移除 6 个从未接入任何页面的通用组件（AppEmpty / AppError / AppLoading /
  AppPageHeader / AppStatCard / AppTableToolbar）及其 barrel 与 7 个测试文件，移除 3 个已被
  `build_ppt.js` 取代的一次性 PPT 脚本；`ErrorBoundary` 经核实仍在 `DefaultLayoutSafe` 通过全局名使用，予以保留。
- 🔍 **全仓审计结论**：后端 379 个模块零死代码；前端 412 条 API 路径 vs 后端 720 条路由**零错位**；
  127 份文档 132 条相对链接**死链 0**；`npm audit --omit=dev` **0 漏洞**；PPT 53 页 **0 溢出**。

### 2026-10-21（v1.16.0）系统管理梳理 + 危险操作硬化 + 离线瓦片地图 + PII 密钥迁移

- 🧭 **系统管理左侧分组导航**：6 个聚合页由横向 tab 平铺改为「左分组 + 右内容」，**26 个 tab** 按语义归组；
  分组是**纯呈现层**（`TAB_LAYOUT`），不改后端菜单 key / tab path / 权限粒度 / `?tab=` 深链，
  未登记的新 tab 自动落「其他」组，窄屏 ≤992px 转横向滚动。
- 🔒 **危险操作硬化**：新增 `useDangerConfirm`（普通确认 / 高危录入两档）；管理员**重置他人密码必须手工输入目标用户名**；
  删除组织、恢复备份、轮换密钥、管理员重置密码四类动作补**强制审计**，可在「安全与审计」按操作类型检索。
- 🗺️ **离线瓦片地图**：前端引入 Leaflet 栅格瓦片，瓦片包由构建机预置并复制进安装包；
  新增切片/校验/清单工具链与 `npm run tiles:verify`，Windows 构建增加瓦片预置校验步骤。
- 🔑 **PII 密钥跨机迁移**：新增 `/system/pii-key` 查看指纹 / 导出 / 导入（仅管理员），
  解决多机离线同步时各机 `ENCRYPTION_KEY` 不一致导致 PII 密文永不可解的问题；**只记指纹不记密钥本体**。
- 💾 **备份权限**：普通用户可创建备份，但下载 / 恢复 / 上传恢复 / 删除仍限管理员；
  `viewer` 与未分配角色账号 fail-closed。
- 🧰 **门禁增强**：新增 console tab key ↔ 前端 `TAB_COMPONENTS` 双向一致检查、文档数字漂移检查、
  安全审计覆盖棘轮（动态发现全部写路由模块）。
- ⚠️ **本版移出 R35 删表迁移**：升级演练复现出「表非空即 raise」会让老用户升级中断、装完起不来，
  schema 维持 r34 head，后续改为归档式清理再单独发布。

### 2026-10-20（v1.15.13 ~ v1.15.15）R35 UI 精细化方案 C + 一户一档入口收敛 + 发布闭环

- 🎨 **侧栏品牌区（v1.15.15）**：系统标识名 16→**20px / 800 单行**（logo 36px、侧栏头 64px），修正品牌名低于板块标题（18px）的层级倒挂；工作台提升为板块级入口（18px/700、Home 图标）。
- 📊 **全站表格规范（v1.15.15）**：所有 el-table 启用 border（**117/117**）恢复列宽拖拽；序号列统一 **72px**（25/25）、选择列 **48px**（10/10）、操作列统一 fixed=right（67/67）。
- 🧰 **筛选栏与页头统一（v1.15.15）**：清理 **114 处**行内宽度，改为全局 4 档规范（input 220 / select 160 / date 240 / number 120）+ 统一 16px 间距；**19 个列表页**接入共享 PageHeader（全站 31 页）。
- 📐 **全局精细化层（v1.15.15）**：新增 `frontend/src/styles/components/ui-refine.scss`（筛选栏/表格规范 / 8px 栅格 / 响应式断点 1200·992·768）。
- 🏠 **一户一档入口收敛（v1.15.15）**：「一户一档」不再占侧栏一级菜单，入口迁入 **帮扶村管理 → 年度数据管理**页首张卡片（`/households?village_id=<村ID>`，列表按村预筛选）；后端菜单 key `households` 转 **legacy**（权限包/历史 `allowed_menus`/深链兼容），路由 `meta.menuKey` 改为 `villages`（跟随帮扶村管理权限）；旧链接 `/households` 仍可直达。
- ✅ **发布闭环**：v1.15.14 在 CI 全绿后成功构建 Windows x64 安装包；v1.15.15 双平台发布（PR Checks success / Build Windows Installer success / Build ARM64 Deb success），产出 Windows x64 NSIS（272.8 MB）与 ARM64 Electron DEB（196 MB）+ Web DEB（58 MB），附 `SHA256SUMS-*` 与 `latest.yml`。
- 🧹 **v1.15.14**：`effectiveness_evaluations` 外键重建迁移 + 冗余退码清理；**v1.15.13**：R33 单位授权导航入口补齐（系统管理 → 组织与权限）、PR Checks 红项修复、文档/PPT 更新。

### 2026-10-19（v1.15.8 ~ v1.15.12）安全收官 + R33 单位授权 + CI 稳定化

- **viewer 严格只读**：写操作（含直连 API）服务端一律 403；未配置 `PASS_CODE_SECRET` 时非回环自助注册 fail-closed。
- **R33 单位授权**：上级配置单位模块授权矩阵并按 Ed25519 签发授权包，下级验签导入；写收窄 `GRANT_GUARD_MODE` 默认 off（可选 shadow→enforce）。生产建议配置 `GRANT_PUBKEY`；`GRANT_ALLOW_UNSIGNED` 默认 true，严格拒收未签名/无法验签包时设 false。
- **发布门禁**：ARM64 工作流补 release gate（与 Windows 同口径：tag commit 的 PR Checks 必须全绿才发布）。
- **CI 稳定性**：后端测试改 **12 段独立进程**（`--cov-append` 合并 + 覆盖率 100% 单一来源），消除“约 24 分钟进程消失”型失败；nightly 后端同步 6 段。
- 测试规模：后端 13,926 用例（1 skipped）、前端 6,865 用例（328 文件）。

### 2026-10-19（v1.15.0）UI v2.0：主题 3 套 + 显示偏好 4 档 + 设计系统统一
- 🎨 **主题 5→3**：军绿（默认，无 `data-theme`）/ 深色大屏 `dark-bigscreen`（大屏专用）/ 户外高对比 `outdoor`；
  旧值 light/dark/military/high-contrast 由 `normalizeTheme()` 迁移，历史用户不失效
- 🔤 **显示偏好 4 档**：字号（紧凑/标准/大号，`--font-scale` 0.92/1/1.12）、密度（舒适/紧凑，表格行高 44/34px）、
  高对比、简化模式（隐藏趋势箭头/辅助说明/高级字段）；localStorage `ui:prefs` + `<html data-*>`，
  `composables/useUiPrefs.ts` 唯一入口，外观设置面板（头像下拉「外观设置」）即时生效并持久化
- 🧱 **Token 升级**：主色阶 50/100/500/600/700/900、卡片边框、两级阴影（`--shadow-card`/`--shadow-pop`）、
  三档圆角（8/6/999）、字号阶梯 calc 缩放、正文行高 1.6、数字 tabular-nums、侧栏深绿渐变 + 当前板块金色竖条
- 🧩 **全局组件类 + 通用组件**：`.app-card/.app-stat-card/.app-empty/.app-loading/.app-error/.app-table-toolbar`；
  `components/common/` 6 个通用组件（AppPageHeader/AppStatCard/AppEmpty/AppLoading/AppError/AppTableToolbar）
- 🧭 **导航体验**：侧栏当前板块金色竖条、收起态 hover/键盘聚焦浮层、面包屑「板块 › 页面」、Ctrl+K 命令面板
- 🖥️ **工作台/大屏**：工作台 KPI 统计卡 + 待办清单 + 图表层级；大屏三层结构 + 3m/6m/10m 距离字号分档 + 15s 自动轮播（可暂停/关闭）
- 🧪 **视觉回归门禁**：`tests/unit/ui/ui-tokens.test.ts`（Token/主题/偏好/类契约）+ `tests/e2e/visual`（44 页 DOM 结构基线）；
  硬编码色基线 345 → 305（57 个文件，目标 ≤200，改动文件零新增）
- 🐛 **本轮修复的真实问题**：多列表页 `page_size=500` 超后端上限 200 → 422（统一为 200）；工作台 KPI 取消请求被误判为错误（已降级）；
  Token 重复定义覆盖（已清理）；面包屑最长路径优先（`/rural-works/list` 不再错误命中父级目录）

### 2026-10-18（v1.14.0）功能大迭代：一户一档 / 影像库 / 消费帮扶 / OCR
- 🏠 **一户一档**：新增 `households` / `household_members` / `household_risk_records` 三表与 `/households/*` API；
  风险预警（连续未走访 >90 天且非一般户→中；大病/住房不安全/突发困难→高）、成员管理、走访挂户回写、
  一键汇总回填帮扶村年度人口（`VillagePopulation`，幂等）、台账 xlsx/csv 导出
- 📷 **影像库**：`photo_archives` 表 + `/media/photos/*`；EXIF 拍摄时间/GPS 自动解析、GPS ≤5km 就近匹配帮扶村、
  `spot_key` 多期分组、Pillow 生成 PNG 对比图（左右/2xN + 日期标注）
- 🛒 **消费帮扶台账**：`consumption_records` + `/consumption/*`（替换已下线的舆情监测；与帮扶村年度板块
  `consumption_support` 区分），品类/金额/采购方/供货方统计与导出
- 🧾 **经费凭证 OCR**：离线引擎 `rapidocr-onnxruntime==1.4.4` + `POST /funds/ocr-voucher`，识别金额/日期回填；
  引擎不可用时 503 降级为手工录入，不阻断业务
- 📊 **报表模板组合导出**：任意字段组合 → xlsx/csv/docx/pdf（单次上限 5000 行）+ 打印数据
- 🧹 **界面精简**：删除驻村工作台、舆情监测、国际化/邮件设置、独立校验规则页（并入数据校验三 Tab）；
  数据校验单页 `/data-verify`（校验执行/规则管理/字段说明）
- 🧭 **导航体验**：7 板块标题 18px 加粗 + 默认折叠（`nav:expanded-sections`）；汇报大屏新增「退出大屏」
- 🗃️ **遗留表清理**：删除 `villages` / `villagers` / `industries` / `sentiment_news`；`rural_works` / `rural_tasks` /
  茶园 / 刺梨园改挂 `supported_villages`；数据上报「生成→接收→可见」链路端到端修复（协议不变）

### 2026-10-18（v1.13.1）发布构建修复与自包含验证
- 🛠️ **Windows 发布构建恢复**：tag 构建不再重复跑全量测试（与 main 同代码却随机红），改为「main 最近 PR Checks 必须绿 + Windows 敏感后端子集 + 前端类型/导航子集 + 失败日志 artifact」，全量门禁仍由 main PR Checks 与 Nightly 承担
- 🛠️ **ARM64 构建修复**：`Dockerfile.kylin-standalone` 的 `backend-output` 阶段 COPY 源路径由 `assistance-backend` 修正为实际产物 `assistance-management-backend`（Electron ARM64 DEB 连续两版缺失的根因）
- ✅ **安装包自包含冒烟**：每次发布自动解包并启动打包后端，断言 `/health`、版本/指纹、数据库迁移 `at_head`，以及 Python/DLL/alembic/前端/VC++ 运行库齐全

### 2026-10-18（v1.13.0）导航架构重构（向后兼容）
- 🧭 **单一菜单源**：后端 `backend/app/api/v1/menus.py` 成为全站唯一菜单源（v2 `sections` + `flat_keys`；
  `kind` = page/group/console），侧栏、移动端底部导航、权限面板/权限包菜单树全部数据驱动；
  删除前端菜单副本 `frontend/src/config/menu-config.ts`、`frontend/src/utils/systemMenu.ts` 及其测试
- 🗂️ **导航重排为 7 板块**：工作台（固定首位）+ 帮扶业务 / 乡村振兴 / 工作协同 / 分析汇报 / 数据管理 / 系统管理
- 🧰 **系统管理 6 聚合页**：组织与权限 / 安全与审计 / 运维与监控 / 备份与存储 / 系统设置 / 关于与反馈，
  页内 Tab 切换；旧页面、旧路由、旧菜单 key 全部保留（深链不失效、权限包配置兼容）
- ⌨️ **导航增强**：Ctrl+K 菜单搜索、最近访问与收藏（localStorage `nav:recent` / `nav:favorites`，上限 8）
- ✅ **门禁**：`scripts/check_menu_alignment.py` 重写为规则 A~E（当前口径 6 板块 / 104 key / 85 带 path 入口 / 15 legacy 全对齐）；
  相关改动文件覆盖率 100%，`menus.py` 语句+分支 100%；发布门禁全量实测：后端 13,550 用例 / 语句 100.00%（43,293/43,293）+ 分支 100.00%（10,636/10,636），前端 6,707 用例（316 文件）/ 12 组 glob 四指标 100%

### 2026-09-14（v1.12.8）
- 🛡️ **R7 恢复维护窗口**：备份恢复期间新的写请求一律 503、读请求放行、等待在途请求归零后执行、`finally` 解除；`/health` 暴露 `maintenance` 状态。修复"恢复时恰有在途写 → Windows 覆盖失败 / POSIX 写进旧 inode 静默丢提交"
- 🛡️ **R14 组织树元数据**：新建组织不再缺 `path/level`（此前导致组织级数据权限 fail-closed，成员一律 403、管理员无法导出数据包）；历史数据由启动自检幂等回填
- 🧱 **R12 低危一致性 7 项**：慢请求计数器原子化、演练状态快照、提醒线程双启动窗口、`os._exit`→优雅关闭、内存任务表终态回收、后台任务调度契约
- 🔒 **R2 残余清零**：数据包/权限包 11 处 zip 打开点补解压后总量闸门与限长读；备份校验改流式；分片上传限长 + 合并摘要分块
- 🚦 **P-1~P-3 预防门禁**：6 个棘轮扫描器接入 CI（`os._exit` / 无界读 / 上传端点 / 子进程编码 / 目录替换 / 裸 Timer）
- 🎨 认证页与布局硬编码色值清零 + 补齐 3 个设计 token（样式棘轮新增归零）
- 📊 后端 11,244 用例 / 覆盖率 100%；前端 6,051 用例；10 个真实 HTTP 探针 0 失败（该版本当时的实测口径；当前口径见上方「质量指标」表）

### 2026-09-13（v1.12.6 / v1.12.7）
- 🛡️ 遗留风险第一批：调度器 RecurringTimer 收敛 + 作业看门狗（自动备份不再静默停摆）、启动不再抢锁 VACUUM、备份语义 fail-loud
- 🛡️ 遗留风险第二批：上传体积三层上限（中间件/端点 18 处/压缩炸弹防护）、导出过期回收、导入失败记录 409 语义、Windows 冒烟作业入 CI
- 🔧 版本与依赖单源收敛（sync-version 13 处 + 删除 3 个无人引用的 requirements 变体）

### 2026-08-09
- ✨ 备份包上传恢复完整链路：`/system/backup/upload-restore` 支持加密备份（密码透传解密）、上传前内存预校验（加密标记/损坏ZIP/缺库文件，拒绝零残留）、恢复流程 WAL 安全（先释放连接池再覆盖）
- ✨ 备份管理页新增「导入备份包」入口（支持任意机器导出的备份包）
- 🐛 备份列表返回 `is_encrypted` 字段（修复加密备份恢复时密码框不出现）
- 🐛 备份上传改为分块流式落盘（8MB 分块 + 10GB 上限），消除大包 OOM 风险
- 🧹 删除死代码 `token_blacklist_service.py`；`fund_budgets`/`policy` 覆盖率补至 100%（总覆盖率 99.86%）
- 🐛 版本一致性测试纳入环境变量优先级（修复残留 `PROJECT_VERSION` 环境变量导致的测试失败）

### 2026-08-05
- 🔒 数据同步提权修复、备份下载权限收紧、审批自动通过越权修复、配置包导出安全加固
- ✨ 预算附件上报、合同附件上报、学校分析页接入真实数据、经费年度总览

### 2026-08-01
- 🐛 修复 Vue `setAttribute('0')` 页面白屏崩溃（ErrorBoundary 单一根元素修复）
- 🐛 修复注册时“通行码无效或已被使用”误报（机器码三级回退验证）
- 🐛 修复 files API 响应格式不统一（改用 `success_response()` 信封格式）
- ✨ 精简用户角色至 4 个核心角色 + `normalize_role()` 向后兼容

> 详见 [CHANGELOG.md](CHANGELOG.md)
