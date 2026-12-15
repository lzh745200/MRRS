# v1.19.5 发布说明（2026-12-15）

> 本版为 v1.19.4 的功能与修复混合版：**无数据库结构变更**，可直接覆盖安装。
> 安装包内置离线瓦片升级为 Release `tiles-v2`（较旧资产减小 24.6 MB），边界与 v1.19.4 修复后的内置 GeoJSON 一致。

## 一、账号包页面稳定性修复（重点）

- **读取失败不再裸 500「服务器错误」**：
  - 签发台账（`GET /account-packages`）与导入回执（`GET /account-packages/receipts`）读取异常收敛为
    `AP_DB_ERROR`（HTTP 503）并给出可读中文提示，异常详情只写服务端日志；
  - 授权目录构建失败降级为空目录，开通页不再整页 500；数据目录可写性探测收窄异常类型并给出原因；
  - 本机开通写入审计失败不再让已成功的开通变成 500，避免管理员误以为失败而重复开通。
- 账号包 5 处宽泛异常收窄为具体异常，技术债基线同步下降（只降不升）。

## 二、账号与权限体验

- **「账号与权限」设置中心**（`/system/settings-center`，管理端）：快速开通 / 本机账户 / 权限口径三个页签，
  支持页签路由记忆。
- **快速授权两种预设**：`business_edit`（业务员，54 项）与 `all_edit`（超级管理员，75 项）；
  只读页固定为 view，21 个无页面归属写模块归入「接口模块（高级授权）」分组；模板可逐页微调并显示当前模板/自定义状态。
- **矩阵激活时按模块 edit 推导写权限**（write/delete/manage_roles），普通 `user` 角色业务员可写业务接口；
  `/api/v1/dashboard/recent-activities` 加入写守卫豁免。
- **单机版「本机直接开通」**：`POST /api/v1/account-packages/local-open`（仅超管），
  选择已有单位 + 页面授权 + 账号一次提交，直接在本机建号并写入单位授权矩阵。
- **签发页**：补充 3 步开通流程与角色推荐提示。
- **登录页与首用引导**：移除登录页重复的首启提示条与三步指引（保留「导入权限包」入口），
  登录后首用引导统一为 7 步。
- **权限面板**：按权限目录渲染并只写规范码（读取兼容旧单数前缀 / legacy `:manage`，未知码原样保留）；
  新增 `scripts/migrate_legacy_permissions.py`（默认 dry-run，`--apply` 必须 `--backup`，幂等）。

## 三、权限守卫（默认行为不变）

- 新增 `backend/app/core/perm_modes.py`：集中读取 `GRANT_GUARD_MODE` / `ACTION_GUARD_MODE` /
  `READ_GUARD_MODE` / `PERM_ENFORCE_MODULES`（写/读默认 `off`，动作默认 `shadow`，支持按模块灰度 enforce，非法值回落）。
- 动作守卫 `deps.require_action` 已接入帮扶村写路由（shadow 只记日志不拦截）；
  读守卫 `grant_guard.enforce_read_grant` 已挂应用依赖（默认 off）。
- 数据范围矩阵回归测试覆盖四入口 × 七角色（部门 admin 即使 `data_scope=all` 也不得跨组织）。
- 新增门禁 `check_action_coverage.py`（动作守卫覆盖棘轮，基线 3/865）与 `check_boundary_crs.py`
  （边界坐标系防回归），`run_gates.py` 42 → 44 道。

## 四、离线地图瓦片（安装包内置资产升级）

- 内置离线瓦片升级为 Release `tiles-v2` → `map-tiles-v2.zip`（仅 z5–12，5,623 张 PNG，
  38,902,874 B，SHA256 `f66275f88df10f6f39d87901f89cd7551f3e3ea465ae42d892b16f3bdbafe696`）。
- 修复旧 `tiles-v1` 的两类问题：行政边界仍按 GCJ-02 绘制（相对 WGS-84 偏移约 196 m）、缺 11 个县的多部件几何。
- 安装包内置瓦片由 63.5 MB 降到 38.9 MB（−24.6 MB）；三条构建链已同步 release / pattern / SHA256。
- 渲染质量：注记避让右下角比例尺与左下角署名（抽样 200 张 / 348 条注记，0 条压占）；
  全量重渲 z5–14 共 86,945 张，0 失败。
- 瓦片交付包 `deliverables/osm-tiles-20261215/`（13 包，取代 `20261212`，后者保留作回滚对照）。
- **现场整包替换口径**：先导 `guizhou-all_z5-12.zip`，再导 `guizhou-all_z14.zip`（或 z13 / 市州包）；
  不要只导 z13/z14 而保留旧的 z9–z12 瓦片。
- 详情见 `docs/04-部署文档/07-离线地图瓦片说明.md`、`docs/离线OSM瓦片生产指南.md` §8.8。

## 五、工程化与工具

- 渲染纯函数抽离 `scripts/tiles/tile_core.py` + `test_tile_core.py`（16 例）。
- 五个热点路由模块保守拆分（请求模型/纯函数外提，路由签名与行为不变）：
  `users` / `backup` / `organization` / `menus` / `school`；同步更新基线。
- `scripts/README.md` 增加 44 道门禁索引；pre-commit 新增宽提交钩子（`--allow-broad` 放行）；
  `.github/CODEOWNERS`；`scripts/setup_dev_env.ps1`；`scripts/index_deliverables.py`；
  `scripts/check_account_package_readiness.py`；`scripts/report_read_route_dependencies.py`。

## 六、验证结果

- 后端 16,435 用例（CI 4 分片 + 覆盖率门禁 100%）、前端 356 文件测试全绿；静态门禁 44/44；
  ESLint / vue-tsc / flake8 均 0；生产依赖 `npm audit --audit-level=high` 零高危。
- PR Checks 全绿；tag `v1.19.5` 触发 Windows x64 与麒麟 ARM64 双平台构建成功；
  Release 资产齐全（Windows x64 安装包、ARM64 两个 deb、校验和与随包辅助脚本）并通过发布后完整性校验。
- 安装包内置后端自包含冒烟（`/health`、数据库迁移到 head）与「安装包不含测试文件」载荷检查通过。

## 七、升级方式

- **Windows**：直接运行 `MRRS-Setup-1.19.5-x64.exe` 覆盖安装，无需卸载旧版本。
- **麒麟 / ARM64**：使用对应 `.deb` 包，按既有离线部署流程升级。
- 下载后请用 `SHA256SUMS-*.txt` 校验产物完整性（所有行均应为 `OK`）。
