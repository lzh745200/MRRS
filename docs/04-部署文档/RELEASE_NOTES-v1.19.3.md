# v1.19.3 发布说明

发布日期：2026-12-11

主题：地图标记完整性与坐标精度修复 + Z14 瓦片第二档精度。本版为 v1.19.2 的修复版，
**无数据库结构变更**，可直接覆盖安装；上一次正式发布为 v1.19.2。

## 本版重点

### 一、村庄标记显示不全 / 位置不准（重点修复）

现场反馈“都匀市平浪镇新龙村、朵罗村等村庄在地图上看不到”。逐层排查后定位到四个根因并全部修复：

1. **兜底坐标只有黔南 12 县**。无坐标的村庄按县名估算坐标，但字典里只有黔南州，
   其它市州（含贵阳、遵义、毕节、黔东南等）的村庄全部被丢到黔南中心——
   表现就是“标记聚在一处”“放大到本市州一个村都看不到”。
   → 新增 `backend/app/data/township_coords.json`（**1261 个乡镇，97.5% 为 OSM 实测坐标**，同名按县消歧），
   解析链改为 **已有坐标 → 乡镇 → 县 → 市州 → 兜底**。
   实测：都匀市平浪镇新龙村 / 朵罗村分别落在平浪镇中心附近，且两村坐标互不重合。
2. **坐标重合的村互相压住**，视觉上像少了一个。新增 `frontend/src/utils/mapMarkers.ts`：
   45 m 内的标记沿同心圆环展开（确定性、不改业务数据），矢量视图与瓦片视图同时接入。
3. **搜索命中后地图不移动**（只把选中的村设为“出发点”）。现在矢量视图用 `focusCoord` 一次性定位、
   瓦片视图用 `center + zoom` 定位；搜索接口补 `township` / `city` 字段与“县+乡镇+村名”全路径匹配，
   返回上限由 50 放宽到 500（按乡镇搜索不再截断长尾）。
4. **已存脏坐标（0,0 / 越界）原样返回**，标记画在地图外等于消失。新增合法性与贵州范围校验，
   脏坐标改为按乡镇/县重新估算并记 warning；标记响应新增 `township` / `city` / `coordinateSource`。

### 二、内置行政边界坐标系修正

`frontend/src/assets/geo/guizhou.json` 原本是 GCJ-02（火星坐标），而瓦片与系统标注是 WGS-84，
边界整体偏移 **196.1 m**（z14 约 23 px）。本版把 27,207 个坐标点就地转为 WGS-84，
审计复核偏移 **0.1 m**；矢量地图、MapPicker 取点、瓦片边界三处口径自此一致。

### 三、Z14 瓦片第二档精度（随本版交付）

- 路名沿线文字（贴合道路走向、正向可读）、水体/公园注记改用内部锚点（带名面 168 个落在面外 → 0）；
- 提取容差 4.2 m → **2.1 m**（0.25 px）、几何层 2x 超采样抗锯齿；
- 交付包 `deliverables/osm-tiles-20261210-v2/`：覆盖与历史版本**逐瓦片一致**（缺失 0、多余 0），
  体积较 2026-10-31 版 **-28.6%**（all_z14）。

## 升级与兼容

- 无 Alembic 迁移，无配置项新增；直接覆盖安装或增量更新即可。
- 内置 GeoJSON 转为 WGS-84 后，**2026-12-11 之前通过 MapPicker 在旧地图上选取保存的坐标仍是 GCJ-02**，
  会偏移约 200~500 m。确认来源后可用
  `python scripts/convert_marker_coords_gcj02.py --dry-run` 评估、`--apply --backup <json>` 迁移
  （脚本默认不写库）。
- 排查工具：`python scripts/diagnose_map_markers.py --keyword 新龙村`
  可逐条查看村庄是否显示、坐标来源、是否停用/无组织/重叠。

## 安装包（GitHub Release 资产）

- **Windows x64**：`MRRS-Setup-1.19.3-x64.exe`（NSIS，含 `latest.yml` / `.blockmap`）
- **Linux ARM64（麒麟）**：`MRRS-Setup-1.19.3-arm64.deb` 与 standalone
  `assistance-management-system_1.19.3_arm64.deb`
- 校验：同目录 `SHA256SUMS-*` 文件

## 验证口径

- 后端 **16,271** 用例（CI 4 分片矩阵，0 skipped）；前端 **354** 文件 / **7,677** 用例；Electron **23**；
- 行/分支覆盖率门禁 100%；`OfflineMap.vue` / `RasterTileLayer.vue` / `mapMarkers.ts` 覆盖率 100%；
- 静态门禁 **42/42**；`lint`、`static-analysis`、`security`、`e2e-test`、`windows-smoke`、
  `stack-alignment`、`upgrade-rehearsal` 全部通过。
