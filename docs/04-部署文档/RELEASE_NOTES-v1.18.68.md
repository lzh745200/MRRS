# v1.18.68 发布说明

发布日期：2026-11-29

主题：系统管理信息架构收敛——6 个聚合页、26 个 Tab，合并重复入口，旧权限包与旧深链全兼容。

## 本版重点

- **入口收敛，能力不删**：系统管理由 31 个 Tab 收敛为 26 个，重复入口改为「一个入口 + 页内子 Tab」：
  - 「角色管理」并入「权限包 → 权限包角色」（子 Tab `packs` / `roles`）；
  - 只读「菜单管理」页下线，菜单唯一源仍为后端 `menus.py`；
  - 「单位授权配置」+「导入授权包」合并为「单位授权」（子 Tab `matrix` / `import`）；
  - 「系统总览」+「健康检查」合并为「系统健康」（子 Tab `overview` / `check`）；
  - 「密钥管理」+「加密设置」合并为「加密与密钥」（子 Tab `keys` / `database`）。
- **修正错位分组**：账号开通包从「运维与监控 → 其他」迁到「组织与权限 → 账号开通」；
  数据分级（实际是热/温/冷归档）从「安全与审计」迁到「备份与存储 → 数据归档」并改名。
- **旧权限包/旧地址兼容**：`roles` / `menus` → `system-permission-packs`，
  `system-grant-import` → `system-org-grant`，`health-check` → `system-overview`，
  `encryption` → `secrets`；旧 key 保留为 legacy 定义，旧权限包用户仍能看到合并后的 Tab。
  旧路由（`/system/roles`、`/system/menus`、`/system/grant-import`、`/system/health-check`、
  `/system/encryption`、`/system/data-tier`、`/system/account-packages`）全部 302 重定向。
- **单位授权空态**：组织树为空时显示「尚未创建组织」并提供「去创建组织」按钮，
  不再误报“加载失败”；真实请求异常仍显示错误。
- **审计统计口径**：审计页“失败操作”改为“业务失败”，与登录失败/安全告警分开，
  避免同一页出现“0 失败”却又看到登录失败记录的矛盾。

## 数据与兼容

- 本版**不改数据库结构、不新增迁移**；只调整菜单定义、路由、前端容器与文案。
- 菜单 v2 契约新增 `aliases` 字段；旧 `allowed_menus` / 权限包中的 tab key 通过别名映射到
  canonical Tab，不会出现“有权限但入口消失”。
- 旧深链可继续访问；新深链支持 `?tab=<key>&sub=<subKey>`，刷新保持子 Tab。
- 账号开通包、RBAC 四角色、注册下线等 v1.18.66 / v1.18.67 行为不变。

## 验证

- 全量：后端 **16,207 用例**、前端 **353 文件 / 7,637 用例**、Electron **23 用例** 全绿；
  API 端点 864、路由模块 53。
- CI 修复：应用内更新日志数据重新生成（156 个版本段）；账号包可见菜单用例显式承认 legacy key；
  补齐嵌入模式与单位授权空态按钮的前端覆盖。
- 后端 `test_menus_v2.py` + `test_effective_grant_service_r33.py` **79 passed**。
- 前端 SystemConsole（16）、ConsoleCenters（7）、OrgGrant（26）、GrantImport（13）、
  PermissionPacks（24）、RoleCov、SecretsManagement（30）、EncryptionSettings（24）、
  router（20）共 **210 passed**。
- `check_menu_alignment.py`（A~F）exit 0：6 板块 / 104 key / 80 路径 / 20 个 legacy key；
  `check_console_tab_mapping.py` exit 0：6 console / 26 tab / 26 组件映射。
- `vue-tsc --noEmit`、ESLint、`check_doc_numbers.py --full`、`check_changelog.py` 均通过。

## 已知边界

- 合并入口后，原先直接收藏旧 Tab 的书签会重定向；子 Tab 的 `?sub=` 参数由前端维护。
- RBAC 角色与系统角色仍是两套模型：RBAC 仅服务权限包，不改 `users.role`。
- 安装版为 PyInstaller onedir，代码不能热替换；本版需通过新安装包生效。

## 安装包

- Windows x64：`MRRS-Setup-1.18.68-x64.exe`（以 GitHub Release 资产为准）
- 麒麟 ARM64：`assistance-management-system_1.18.68_arm64.deb`

升级前请备份 `backend/data` 与上传目录；升级后原账号、权限包与历史数据不变。
