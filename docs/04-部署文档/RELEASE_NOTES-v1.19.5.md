# RELEASE NOTES v1.19.5（待发布，尚未打 tag）

> 本说明对应 2026-12-15 工作区改动，**版本号尚未 bump（仍为 v1.19.4）**；发布时再统一 bump
> `version.txt` / `CHANGELOG.md` / 打包产物。无数据库结构变更。

## 一、瓦片资产（交付物 P0）

- **安装包内置离线瓦片升级为 Release `tiles-v2` → `map-tiles-v2.zip`**（仅 z5–12，5,623 张 PNG，
  38,902,874 B，SHA256 `f66275f88df10f6f39d87901f89cd7551f3e3ea465ae42d892b16f3bdbafe696`）。
  - 修复：旧 `tiles-v1` 是 2026-10-31 渲染，行政边界仍按 GCJ-02 原样绘制（相对 WGS-84 偏移约 196 m）
    且缺 11 个县的多部件几何；新资产边界正确、无缺块。
  - 体积：安装包内置瓦片由 63.5 MB 降到 38.9 MB（−24.6 MB）。
  - 三条构建链（`build-windows.yml`、`build-arm64.yml` Electron/standalone）已同步 release、pattern、SHA256。
- **渲染质量**：注记避让右下角比例尺 / 左下角署名（抽样 200 张、348 条注记 0 条压占）；
  抽样验证脚本 `scripts/tiles/verify_label_avoidance.py` 纳入工具链。

## 二、导入与替换口径（R7）

- 瓦片包 `deliverables/osm-tiles-20261215/`（13 包，取代 `20261212`；`20261212` 保留作回滚对照）。
- **整包替换：先导 `guizhou-all_z5-12.zip`，再导 `guizhou-all_z14.zip`（或 z13 / 市州包）**；
  不要只导 z13/z14 而保留旧的 z9–z12 瓦片。
- 详见 `docs/04-部署文档/07-离线地图瓦片说明.md`、`docs/离线OSM瓦片生产指南.md` §8.8。

## 三、权限与守卫（默认行为不变）

- 新增 `backend/app/core/perm_modes.py`：集中读取 `GRANT_GUARD_MODE` / `ACTION_GUARD_MODE` /
  `READ_GUARD_MODE` / `PERM_ENFORCE_MODULES`；非法值回落（写/读默认 `off`，动作守卫默认 `shadow`）。
- 动作权限守卫：`deps.require_action(permission, module=...)` 已接入帮扶村写路由（create/update/delete）；
  默认 shadow 只记日志不拦截；`PERM_ENFORCE_MODULES` 可按模块灰度 enforce。
- 读接口守卫：`grant_guard.enforce_read_grant` 已挂到 app 依赖（默认 `off`）；带模块灰度与观察日志。
- 新增门禁：`check_action_coverage.py`（动作守卫覆盖棘轮，基线 `guarded 3/865`）、
  `check_boundary_crs.py`（边界坐标系防回归）；`run_gates.py` 42 → 44 道。
- 数据范围矩阵回归：`backend/tests/unit/test_data_scope_matrix.py`（四入口 × 七角色/范围）。
- 权限双通道收敛：`PermissionTreePanel` 读时归一旧单数前缀 / `:manage`，写时只落规范码；
  新增 `scripts/migrate_legacy_permissions.py`（默认 dry-run，`--apply` 必须 `--backup`）。

## 四、工程化与工具

- 渲染纯函数抽离 `scripts/tiles/tile_core.py` + `backend/tests/unit/test_tile_core.py`。
- 五个热点路由模块保守拆分（请求模型/纯函数外提，路由与行为不变）：
  `users_schemas.py`、`backup_schemas.py`、`organization_schemas.py`、`menus_payload.py`、`school_schemas.py`。
- 技术债：收窄账号包宽泛异常 5 处，`.type-debt-baseline.json` `broad_except` 832 → 831。
- `scripts/README.md` 增加 44 道门禁索引；pre-commit 新增宽提交钩子（`--allow-broad` 放行）；
  `.github/CODEOWNERS`；`scripts/setup_dev_env.ps1`；`scripts/index_deliverables.py` 按月索引。
