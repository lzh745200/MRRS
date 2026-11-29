# v1.19.0 发布说明

发布日期：2026-11-29

主题：系统管理信息架构收敛——6 个聚合页 / 26 个 Tab，合并重复入口、旧权限包与旧深链全兼容。
本版为**合并发布**：一次性包含 v1.18.66（账号开通包开箱即用）、v1.18.67（角色收敛与自助注册下线）、
v1.18.68（系统管理收敛）的全部改动。上一次正式发布为 v1.18.65。

## 本版重点

### 一、系统管理入口收敛（31 → 26 个 Tab，能力不删）

重复入口改为「一个入口 + 页内子 Tab」：

- 「角色管理」并入「权限包 → 权限包角色」（子 Tab `packs` / `roles`）；
- 只读「菜单管理」页下线，菜单唯一源仍为后端 `menus.py`；
- 「单位授权配置」+「导入授权包」合并为「单位授权」（子 Tab `matrix` / `import`）；
- 「系统总览」+「健康检查」合并为「系统健康」（子 Tab `overview` / `check`）；
- 「密钥管理」+「加密设置」合并为「加密与密钥」（子 Tab `keys` / `database`）。

错位分组一并修正：账号开通包从「运维与监控 → 其他」迁到「组织与权限 → 账号开通」；
数据分级（实际是热/温/冷归档）从「安全与审计」迁到「备份与存储 → 数据归档」并改名。

### 二、账号开通包开箱即用（v1.18.66）

- 默认启用，安装后无需再配置 `ACCOUNT_PACKAGE_ENABLED` / 签名私钥；
- 首次打开页面或签到时自动生成 Ed25519 签发密钥并持久化到本机 `runtime_secrets.json`；
- 包内嵌签发公钥与指纹，导入端必须核对指纹并确认信任，同签发机后续复用；
- 系统页面新增「本机签发密钥 / 信任签发机」面板，可复制公钥/指纹、增删信任。

### 三、角色与注册（v1.18.67）

- 系统角色收敛为四类：`super_admin` / `admin` / `user` / `viewer`，标签与数据范围单一来源；
- 自助注册彻底下线（`POST /auth/register`、`SELF_REGISTER_MODE` 等全部移除），
  登录页引导改为“机器码 → 权限包 → 管理员开通账号”；
- RBAC 角色仅服务权限包，不再影响 `users.role`。

### 四、权限与凭据闭环

- 单位授权矩阵在单位内再按角色收窄：普通用户不再看到管理员专属入口；
- 数据范围统一：仅超级管理员可跨组织；部门管理员的“全部数据”收敛为本组织及子树；
- 界面新建账号强制首次登录改密；
- 登录前导入账号包时，必须在同一事务内接管本机出厂超管密码（改密 + 吊销旧会话）。

### 五、工程与门禁修复

- 应用内更新日志与 `backend/version.json` 改为由 CHANGELOG 单源生成，修复发布门禁假红；
- 聚合页子页（`HealthCheck`、`Role`）补齐 `embedded` 支持，消除重复页头与双份留白；
- 新增体检页完整测试（21 例），修复 `src/views/**` 覆盖率缺口；
- 账号包可见菜单回归用例改为“只放行已授权控制台页签 + legacy key”，约束更严格。

## 数据与兼容

- 本版**不改数据库结构、不新增迁移**；只调整菜单定义、路由、前端容器与文案。
- 菜单 v2 新增 `aliases`：`roles` / `menus` → `system-permission-packs`，
  `system-grant-import` → `system-org-grant`，`health-check` → `system-overview`，
  `encryption` → `secrets`；旧权限包中的 tab key 通过别名映射到 canonical Tab，不会丢入口。
- 7 条旧深链（`/system/roles`、`/system/menus`、`/system/grant-import`、`/system/health-check`、
  `/system/encryption`、`/system/data-tier`、`/system/account-packages`）全部 302 重定向。
- 新深链支持 `?tab=<key>&sub=<subKey>`，刷新保持子 Tab。

## 验证

- 全量：后端 **16,207 用例**、前端 **353 文件 / 7,637 用例**、Electron **23 用例** 全绿；
  API 端点 **864**、路由模块 **53**。
- CI：**15 项成功 / 2 项按设计跳过**（`backend-test-single`、`verify`）。
- `npm run build` 成功；`vue-tsc --noEmit` 与 ESLint 0 错；
  `check_doc_numbers.py`、`check_changelog.py`、`sync_update_log.py --check` 全部通过。
- 菜单对齐门禁 A~F：6 板块 / 104 key / 80 带 path 入口 / 67 `meta.menuKey`；
  `check_console_tab_mapping.py`：6 console / 26 tab / 26 组件映射一致。

## 已知边界

- 合并入口后，原先直接收藏旧 Tab 的书签会重定向；子 Tab 的 `?sub=` 参数由前端维护。
- `SystemConsole` 直接复用的 18 个旧页面仍保留自身页头与内边距（未做 embedded 改造），
  聚合页内观感与新合并入口略有差异，不影响功能。
- RBAC 角色与系统角色仍是两套模型：RBAC 仅服务权限包，不改 `users.role`。
- 安装版为 PyInstaller onedir，代码不能热替换；本版需通过新安装包生效。

## 安装包

- Windows x64：`MRRS-Setup-1.19.0-x64.exe`（以 GitHub Release 资产为准）
- 麒麟 ARM64：`assistance-management-system_1.19.0_arm64.deb`

升级前请备份 `backend/data` 与上传目录；升级后原账号、权限包与历史数据不变。
