# v1.19.18 发布说明（2026-12-29）

> 补丁版本：修复麒麟系统安装后地图瓦片导入失败。两类 Linux 安装包的瓦片默认目录都位于只读安装目录；本版把可写瓦片目录迁到用户/服务数据目录，并保留安装包内置瓦片作为升级种子。完全离线单机版，不新增云服务或联网依赖；无新增迁移，单 head 仍为 `unit_key_001`（共 84 个迁移）。

## 一、根因与修复

- **根因**：Electron DEB 的默认瓦片目录是 `/opt/<应用>/resources/map-tiles`，麒麟 standalone 是 `/opt/<应用>/backend/_internal/resources/map-tiles`；安装后为 `root:root`、文件 `0644`、目录 `0755`，普通桌面用户及 standalone 的系统服务用户均不可写。后台导入执行 `_write_tile` 写目标目录时触发 `PermissionError`，接口包装成 500「瓦片包写入失败，请检查瓦片目录写入权限或磁盘空间」。安装包的内置瓦片是只读资源，不能作为运行时导入目录。
- **Electron 打包态**：新增 `electron/tiles-store.js`。只有 `app.isPackaged` 且未显式设置 `MAP_TILES_DIR` 时，改用 `userData/map-tiles`；安装目录中的 `resources/map-tiles` 仅作只读种子。首次启动复制内置瓦片并写入 `.bundled-tiles-version`；同一版本重启不覆盖用户在同名路径上导入的瓦片；升级到新版本会补齐新版内置瓦片并保留用户额外文件。显式 `MAP_TILES_DIR` 始终原样优先并跳过自动播种。开发态继续使用仓库 `resources/map-tiles`。
- **麒麟 standalone**：`deploy/kylin/config/kylin.env` 设置 `MAP_TILES_DIR=/var/lib/assistance-management-system/map-tiles`；`postinst` 用新增的 `deploy/kylin/scripts/sync-map-tiles.sh` 从安装目录种子同步，保留用户自有瓦片；直接从解压目录启动的后备脚本同样指向可写数据目录并执行种子同步。Dockerfile/安装包校验脚本同步纳入该 helper。
- **不改导入业务**：接口、字段、UI 操作与审计动作 `map_tile_import` 不变；路径解析仍遵循显式 `MAP_TILES_DIR` 优先。

## 二、升级与回退

1. 升级前先创建并下载一份完整备份，保存到独立介质。
2. 安装 v1.19.18。已有瓦片不会丢失：原安装目录内的只读种子仍在，用户已在旧版本通过管理员手工写入的瓦片也会在首次播种/同步后出现在新的可写目录；无需重新导入内置瓦片。
3. 启动后确认「关于」页版本为 **1.19.18**，到「地图瓦片管理」选择 `.zip` 导入并确认返回成功。
4. 回退：停服务并按升级前备份恢复数据，再安装 v1.19.17 安装包；无新增迁移，数据库 head 仍为 `unit_key_001`。若从新版本回退且用户已导入新瓦片，请先另行保存 `userData/map-tiles` 或 `/var/lib/assistance-management-system/map-tiles` 中的用户瓦片。

## 三、验证范围

- 自动化：Electron 路径解析/播种测试 9 项；后端 `test_offline_map_tiles_writable.py` 覆盖两类安装布局、只读模拟、升级保留用户瓦片、显式覆盖、postinst / kylin.env / 直启脚本结构。
- 本地完整验证、发布流水线与最终资产核验见 `docs/03-开发文档/09-审计报告/2026-12-29-v1.19.18麒麟地图瓦片导入修复验收报告.md`。

## 四、已知限制

- 本版未在真实麒麟 ARM64 桌面设备上执行 UI 端到端导入；跨平台证据为安装包内容/权限检查、脚本隔离测试和 GitHub Actions 的 ARM64 构建，桌面人工验收请按第三节步骤执行。
- `MAP_TILES_DIR` 若被运维显式指向一个不可写目录，仍会按显式配置失败并返回原有提示；本版不覆盖或修改显式配置。
