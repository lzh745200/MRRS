# 离线 OSM 瓦片生产指南（贵州全域 z5–12，含市州分包）

> 目标：用 OSM 原始矢量数据，经"解析 → 渲染 → 分包"三段**纯离线**处理，产出本系统可直接导入的
> PNG XYZ 瓦片，既有**全省总包**，也有**9 个市州独立包**；全程不需要 GDAL / Mapnik / tilemaker / Docker。
> 版本：渲染 v2（2026-10-24）——相比 v1 新增 **multipolygon 洞（大湖/水库/大林地面）**、**z12 明细**、
> **更接近真实地图的样式**（双层道路/虚线边界/虚线铁路/比例尺/注记避让）。

---

## 一、交付物

`deliverables/osm-tiles-20261022/`

| 包名 | 地区 | 缩放 | 瓦片数 | 体积 |
|---|---|---|---|---|
| `guizhou-all_z5-12.zip` | 贵州省（全省） | z5–12 | **5,623** | **59.3MB** |
| `guizhou-guiyang_z7-12.zip` | 贵阳市 | z5–12（明细 z7–12） | 357 | 6.9MB |
| `guizhou-zunyi_z7-12.zip` | 遵义市 | z5–12 | 1,175 | 15.2MB |
| `guizhou-liupanshui_z7-12.zip` | 六盘水市 | z5–12 | 553 | 8.9MB |
| `guizhou-anshun_z7-12.zip` | 安顺市 | z5–12 | 397 | 7.4MB |
| `guizhou-bijie_z7-12.zip` | 毕节市 | z5–12 | 1,025 | 14.4MB |
| `guizhou-tongren_z7-12.zip` | 铜仁市 | z5–12 | 785 | 9.6MB |
| `guizhou-qiandongnan_z7-12.zip` | 黔东南州 | z5–12 | 1,119 | 15.2MB |
| `guizhou-qiannan_z7-12.zip` | 黔南州 | z5–12 | 1,109 | 16.6MB |
| `guizhou-qianxinan_z7-12.zip` | 黔西南州 | z5–12 | 735 | 10.7MB |

- 另有 `INDEX.md`（含 SHA256 前 16 位）、`summary.json`、`preview/`（红枫湖 z12、构皮滩 z11、贵阳 z12、全省 z5）。
- **9 个市州包都额外内含"全省 z5–6 概览"5 张瓦片**：单独导入时在省级缩放也不会出现"缺瓦片→前端回退矢量"。
- **完整包与市州包的关系**：全省包按"贵州外接矩形"渲染，共 5,623 张；9 个市州包并集 4,391 张，**全部落在贵州省界内**；
  差的 1,232 张是外接矩形内的**邻省边缘**（对各瓦片中心点按 88 个县多边形抽验，全部在省界外）。
  即：要"严格只含省界内"，导入 9 个市州包即可（并集无缺口）；要"边界不外露空白、拖到省界也能看到周边"，用全省包。
- 所有包都含 `MANIFEST.json`（provider/license/attribution/region/zoom/tileCount/totalBytes/style/tilesVersion）。

---

## 二、数据与许可

| 项 | 值 |
|---|---|
| 上游数据 | `guizhou-latest.osm.pbf`，31,209,605 B（29.76MB） |
| 下载源 | `https://download.openstreetmap.fr/extracts/asia/china/guizhou-latest.osm.pbf`（Geofabrik 在本机不可达；同属 OSM planet 数据） |
| 数据时间戳 | `2026-10-21T01:05:06Z`（replication 7337739） |
| 许可 | **ODbL-1.0**，署名 `© OpenStreetMap contributors` |
| 覆盖面 | 贵州省 bbox `103.6,24.6,109.6,29.2`（数据实际 103.56–109.62E / 24.54–29.32N） |
| 坐标系 | WGS-84 → Web Mercator XYZ（EPSG:3857），与 Leaflet/系统标注一致，无 GCJ-02 偏移 |

**合规**：瓦片右下角烧录署名；MANIFEST 写 license/attribution；前端 `tileAttribution()` 识别 OSM/ODbL 后
Leaflet 署名控件自动显示 `© OpenStreetMap contributors`。OSM 为公开众包数据，精度/现势性不适合测绘用途。

---

## 三、v2 管线

```
guizhou.osm.pbf (29.76MB)
  │ scripts/tiles/osm_extract.py   ← pyosmium 两遍扫描（relation 先读成员，再取节点坐标）
  ▼
layers.pkl 26.17MB (schema 2)
  lines 151,914 | polys 21,844（417 面带洞、1,339 洞环）| places 8,800
  │ scripts/tiles/render_osm_tiles.py --zoom 5-12 --jobs 4
  ▼
tiles-v2/{z}/{x}/{y}.png + MANIFEST   （5,623 张 / 60.0MB，4 进程 60 秒）
  │ scripts/tiles/pack_osm_subsets.py  ← 从单一权威集"取子集"，禁止逐包重渲
  ▼
deliverables/osm-tiles-20261022/*.zip （总包 + 9 市州包）
  │ scripts/tiles/verify_tiles.py + import_tiles.py（逐包真导入校验）
  ▼
系统瓦片仓 → /api/v1/map/tiles/... → 地图页「瓦片底图」
```

### v2 提取要点（multipolygon）
- 两遍扫描：pass1 只读 `type=multipolygon` 关系（676 个 / 成员 way 3,856）→ pass2 `apply_file(locations=True)` 收几何；
- **按 node id 缝合**环：多段、首尾倒序、端点相接；开链 ≤0.01° 容错补闭合；role 优先、缺失按"面积+包含"奇偶回退；多 outer 拆条；inner 挂最小包含 outer；
- 洞单独用 0.0002°（22m）简化，并旋转洞环起点保证严格落在外环内；
- 结果：**assembled 650 / failed 26 / holes 1,339**；最大水体量级正确（构皮滩 66.6 km²、三板溪 62.6、红枫湖 55.9、洪家渡 50.4、乌江渡 40.9）。

### v2 渲染要点（更接近真实地图）
- 水系：河流 casing+核心双层；湖/库/河岸填 `#cfe3f3` + 1px 岸线；wetland 另色；
- 面：forest/farmland/grass/park/urban/industrial 分色，z≥10 部分加描边；
- 道路：casing+fill 双层；`*_link` 归并父类；z12 新增 unclassified/living_street/track（1–2px）；z≥10 主干道路面高光；
- 铁路 z≥8 虚线；行政边界**边对消求并集外边界**（无需 shapely），省/地州/县分别为长虚线/短虚线/点线，虚线相位跨瓦片按全局弧长连续，2x 掩膜抗锯齿；
- 注记：优先级 city>district>county>town>village>water>park>道路名，白色描边，包围盒碰撞 + 同名去重 + 单瓦片上限 14；水面名 z≥10、路名 z≥10（线段中点，截断 8 字）；
- 右下角自适应比例尺（m/km），左下角 OSM 署名。

---

## 四、命令（可复现）

```bash
# 0) 依赖：pyosmium（离线 wheel 解压到 .scratch/osm/pylibs，$env:PYTHONPATH 指向它）
# 1) 提取（v2，含 multipolygon）
backend/.venv/Scripts/python.exe scripts/tiles/osm_extract.py \
  --input .scratch/osm/guizhou.osm.pbf --output .scratch/osm/layers.pkl --stats
# 2) 渲染全省（4 进程约 60 秒）
backend/.venv/Scripts/python.exe scripts/tiles/render_osm_tiles.py \
  --zoom 5-12 --out .scratch/osm/tiles-v2 --jobs 4
# 3) 校验权威集
backend/.venv/Scripts/python.exe scripts/tiles/verify_tiles.py \
  --dir .scratch/osm/tiles-v2 --require-min 5000 --sample 20
# 4) 打总包 + 9 市州分包（取子集，不重渲）
backend/.venv/Scripts/python.exe scripts/tiles/pack_osm_subsets.py \
  --source .scratch/osm/tiles-v2 --out-dir deliverables/osm-tiles-20261022
# 5) 逐包真导入验证（示例）
backend/.venv/Scripts/python.exe scripts/tiles/import_tiles.py \
  --source deliverables/osm-tiles-20261022/guizhou-qiannan_z7-12.zip \
  --target .scratch/osm/import-verify-v2/guizhou-qiannan_z7-12
```

> **打包铁律**：交付包必须从**同一份权威瓦片集**（`tiles-v2`）取子集生成。
> 逐包重渲会在渲染脚本变动时造成"不同包样式/数据版本不一致"（本次踩过：20:07–20:18 期间脚本在 20:14 改过，
> 早期包与后期包字节不同）。重渲只用于开发/单包调试。

---

## 五、验证记录（2026-10-22 实测）

| 项 | 结果 |
|---|---|
| v2 提取 | pkl 26.17MB / schema 2 / relations assembled 650、failed 26、holes 1,339 |
| 红枫湖 | 1,216 顶点 / **57 洞** / 55.9 km²；z12 自检图洞全部留出（洞心=背景色） |
| v2 渲染 | 5,623 张 / 60.0MB / `--jobs 4` **60.4s**（93 张/秒）；`verify_tiles --sample 20` 通过 |
| **v1 vs v2 水体**（同瓦片对比） | 构皮滩 z11 水域占比 **0.07% → 2.93%**；乌江渡 z11 **0.04% → 0.86%**；红枫湖 z12 **33.57%**（v1 无此瓦片） |
| 包一致性 | 10 个 zip 的 `tileCount == png 数`、`zoom == 实际层级`（逐包复算，全部 True） |
| 逐包导入 | 10/10 **PASS**（真 `import_tiles.py` 导入 + `verify_tiles --sample 10`） |
| 合并导入 | 10 包（含全省包）依次导入同一目录 → **5,623 张**（= 全省包）；**9 个市州包并集 = 4,391 张**，全部落在贵州省界内、**省界内缺失 0**；全省包另有 **1,232 张为邻省边缘**（考查：按瓦片中心点对 `guizhou.json` 88 个县多边形抽验，全部落在省界外） |
| 运行期 | `MAP_TILES_DIR=<合并目录>` → `/map/tile-info` `available=true / tileCount=5623 / zoomLevels 5–12`；抽查 z5/z6/z12 瓦片均 **200 image/png** |
| 前端 | `mapTiles`/`RasterTileLayer`/`MapTileManager` 单测 **65 passed**；ODbL 署名自动显示 |

---

## 六、导入到系统（三选一）

```bash
# A. UI（推荐）：管理员 → 系统管理 → 备份与存储 → 地图瓦片 → 导入瓦片包 → 选 zip
# B. 命令行导入瓦片仓
python scripts/tiles/import_tiles.py --source deliverables/osm-tiles-20261022/guizhou-all_z5-12.zip --target resources/map-tiles
# C. 打进安装包：把瓦片解到 resources/map-tiles 后 npm run build:win
#    （extraResources + PyInstaller datas + Electron MAP_TILES_DIR 均已接线）
```

多包可叠加导入（同名瓦片覆盖，不重复占空间）。导入后地图页切到「瓦片底图」即可全离线浏览。

> **导入体积上限（v1.17.4 修复）**：瓦片包上传走 multipart，中间件上限 **512MB**
> （对齐 `offline_map_service.MAX_TILE_UPLOAD_BYTES`）。此前该路径未登记在
> `MULTIPART_BODY_LIMITS`，被全局 10MB 收紧，导致市州包（7~17MB）与全省包（59MB）
> 上传报「上传内容超过大小限制 (10MB)，请拆分或压缩后重试」；v1.17.4 已修复，
> 且**非 multipart 请求仍限 10MB**（未放开 JSON 面）。前端另有 512MB 预校验。
> 若将来包体超过 512MB，需同时调整中间件条目与服务层常量，或按市州拆分导入。

---

## 六点五、内置进安装包（2026-10-22 实测）

本次按"预置进安装包"路径实际出包成功，步骤如下（Windows 环境）：

```powershell
# 1) 瓦片导入资源目录（5,623 张 / 60MB；.gitignore 已忽略瓦片本体，仅 README 入库）
python scripts/tiles/import_tiles.py --source deliverables/osm-tiles-20261022/guizhou-all_z5-12.zip --target resources/map-tiles
python scripts/tiles/verify_tiles.py --dir resources/map-tiles --require-min 5000

# 2) 重建前端（瓦片底图 UI 是新增页面代码，旧产物不含）+ 同步
cd frontend; npm run build; cd ..
robocopy frontend\dist resources\frontend /MIR     # Windows 无可用 bash 时用它替代 sync-frontend-dist.sh

# 3) 出安装包（PyInstaller + electron-builder/NSIS）
$env:TEMP='<repo>\.scratch\tmp'; $env:TMP=$env:TEMP   # 默认 %TEMP% 会 esbuild Access denied
npm run build:win
```

**结果**：

| 项 | 值 |
|---|---|
| 安装包 | `dist/electron/MRRS-Setup-1.16.4-x64.exe` → **378 MB**（上一版 1.15.15 为 230.2 MB） |
| 解包体积 | 826.4 MB（14,086 文件） |
| `resources/map-tiles`（extraResources） | 5,623 张 / 60MB + `MANIFEST.json` ✓ |
| `resources/backend/.../_internal/resources/map-tiles`（PyInstaller datas） | 5,623 张 / 60MB（**与上一份重复**） |
| 前端产物 | 含 `RasterTileLayer-*.js`、`MapTileManager-*.js`、`mapTiles-*.js` ✓ |
| 打包后端运行期实测 | 隔离 `LOCALAPPDATA` 启动 → `/health` 6s 就绪；`/api/v1/map/tile-info` → `available=true / tileCount=5623 / zooms=5..12`；`/map/tiles/12/3258/1735.png` → **200 image/png / 20,321B** |

**两个注意点**：

1. 同一台机器上如果**旧版实例仍在运行**（占用同一 `LOCALAPPDATA`），再手工启动打包后端会卡在"初始化安全密钥"
   （单实例/数据目录争用，属预期）。正常安装升级由安装器接管，不会冲突；手工冒烟请用独立 `LOCALAPPDATA` 隔离。
2. 瓦片目前被打进**两份**（Electron extraResources + PyInstaller datas），安装包多约 60MB。
   若需瘦身：把 `assistance-backend.spec` 的 map-tiles 收集改为环境变量开关（Windows Electron 靠 `MAP_TILES_DIR`
   指向 extraResources 即可），ARM64 standalone 构建再显式打开；属可选优化，本次为稳妥保留双份。

## 七、已知限制

1. **万峰湖只剩 5 个岸边碎片**：该湖跨黔/桂/滇，省域提取包缺少 18 个成员 way（关系 286450 共 67 个）；要完整湖面需更宽范围提取包。其余大型水库/湖泊完整。
2. 26 个 multipolygon 关系失败（8 个拼不出外环、18 个拼出但全被越界/退化过滤），样例会写在 `meta.relation_fail_sample_ids`。
3. 308 个洞未保留（307 个是简化后 <4 点的微型岛）。
4. 无建筑面/等高线/hillshade/POI；无沿线文字（路名仅中点横排）。
5. 注记避让为轴对齐包围盒、不做降级重排，密集城区可能偏挤（单瓦片 14 条上限兜底）。
6. 洞用页面背景色回填，会盖住洞下方原面色（不做逐层颜色回填）。
7. z11 不画 unclassified/living_street/track（按规格只在 z12 引入）；比例尺未做底衬。
8. **多包叠加导入后** `MANIFEST.json` 保留"最后导入包"的元数据，目录是并集；`verify_tiles` 对叠加目录会提示
   `tileCount` 不一致（预期）。后端 `/map/tile-info` 的 `tileCount` 走磁盘实时扫描，不受影响。

## 八、瓦片底图加载与"边缘 404"（v1.18.2）

### 8.1 现象与根因

现场曾出现：切到「瓦片底图」立即提示 **「瓦片底图加载失败，已切回矢量地图」**。
根因**不是瓦片缺失**，而是前端把**任意一张**瓦片 404 当成整体失败：

- Leaflet 视野只要有一部分落在"贵州 bbox"之外，对应瓦片必然 404（这是正确的：没有数据）；
- 旧实现未设 `bounds`/`maxBounds`，且开局固定 `zoom=7` —— 1080p 屏在 z7 的视野约 **21° 宽**，
  远超贵州 **6°** 的覆盖范围 → 一开视图就整片边缘 404 → 立即回退。

### 8.2 v1.18.2 的修复行为

- **只在覆盖范围内请求**：`bounds`（瓦片层）与 `maxBounds`（地图，外扩 0.05°）限制视野，**拖不出**贵州范围；
- **开局自适应**：`fitBounds(覆盖 bbox, maxZoom:9)`，不再固定 zoom 7；
- **边缘 404 渲染为透明**：`errorTileUrl` 用 1×1 透明 PNG，缺数据处为空白，**不破图、不回退**；
- **回退只看"真故障"**：`loaded===0 && errors>=8`（或 5s 看门狗内全 404）才回退矢量；
  有成功也有失败时，只在左下角显示非阻塞提示「部分区域超出预置瓦片范围（边缘为空白，属正常）」。

### 8.3 排障口径（`GET /api/v1/map/tile-info`）

```json
{
  "available": true,
  "tileCount": 5623,
  "zoomLevels": [5,6,7,8,9,10,11,12],
  "bbox": [103.6, 24.6, 109.6, 29.2],
  "source": "env",
  "reason": null,
  "dir": "map-tiles",
  "manifest": { "...": "..." }
}
```

| 字段 | 含义 | 典型问题 |
|---|---|---|
| `available` / `reason` | 是否可用；`dir_missing`=目录不存在、`no_tiles`=目录里没有 png | `dir_missing`：安装包缺 `resources/map-tiles`（extraResources 未打进）或 `MAP_TILES_DIR` 指向错误 |
| `source` | 目录来源：`env`（Electron 注入 `MAP_TILES_DIR`）/`meipass`（PyInstaller 内置）/`dev`（源码树） | 安装包运行时**应为 `env`**；若为 `dev`/`meipass` 说明环境变量没注入 |
| `bbox` | 该瓦片集的覆盖范围 | 与前端 `maxBounds`/`fitBounds` 一致；导入子集包后建议复查 |

> 注意：`bbox` 取自 `MANIFEST.json` 的 `region.bbox` / `bbox`，缺失时回退贵州全省 bbox；
> 若导入的是**单个市州包**，MANIFEST 的 bbox 只覆盖该市州，地图会相应缩小可拖范围（符合预期）。

### 8.4 现场快速自检

1. 浏览器/开发者工具打开 `/api/v1/map/tile-info`：`available=true` 且 `tileCount>0`；
2. 打开 `/api/v1/map/tiles/12/3258/1735.png`：应返回 PNG（`200 image/png`）；
3. 打开 `/api/v1/map/tiles/12/0/0.png`：应返回 404 —— 这是**正常**的边缘无数据，前端会渲染透明；
4. 若页面仍回退，提示里会带 `available/tileCount/source/reason`，按 8.3 对照即可判断是"没装瓦片"还是"真故障"。

## 九、z13 升级与村/校名称（v1.18.11）

### 9.1 本次交付

| 项 | 内容 |
|---|---|
| 贵州 z13 全省包 | `deliverables/osm-tiles-z13-20261026/guizhou-z13.zip`，**95.1MB**，16,422 张，zoom=[13,13] |
| POI 图层（schema v3） | 学校/幼儿园/学院/大学共 **682** 个（school 559 / kindergarten 44 / college 54 / university 25） |
| 常显标签 | `zoom>=12` 帮扶村名、`zoom>=13` 学校名（系统业务库为准，OSM 只补充自然村/学校注记） |
| 内置安装包 | 仍为 z5–12（316.7MB），z13 作为**独立可选包**导入（远低于 512MB 上限） |

### 9.2 渲染口径（防止"重渲 z12 出高校标记"）

- 大学/学院 `min_zoom=12`、学校/幼儿园 `min_zoom=13`；村/屯保持 `min_zoom=11`（不回归）；
- 单瓦片标签上限 14 → **32**；
- 重渲 z≤12 时**必须带 `--no-poi`**，才能逐像素复现 v2 旧样式；只有 z13 用 v3（`--input layers-v3.pkl`）。

```bash
# 提取 v3（含 POI）
PYTHONPATH=.scratch/osm/pylibs python scripts/tiles/osm_extract.py \
  -i .scratch/osm/guizhou.osm.pbf -o .scratch/osm/layers-v3.pkl --stats

# 渲染 z13（POI 开）
python scripts/tiles/render_osm_tiles.py --input .scratch/osm/layers-v3.pkl \
  --bbox 103.6,24.6,109.6,29.2 --zoom 13 --out .scratch/osm/tiles-z13 --jobs 4

# 打独立包（不改内置 resources/map-tiles）
python scripts/tiles/export_tiles.py --from .scratch/osm/tiles-z13 \
  --zip deliverables/osm-tiles-z13-20261026/guizhou-z13.zip --refresh-manifest --require-min 16400
```

### 9.3 导入后效果与自检

- `GET /api/v1/map/tile-info` → `zoomLevels` 变为 `5..13`（内置 5–12 + 导入 13）；
- `GET /api/v1/map/tiles/13/6524/3467.png` → 200，可见高校/学校名（实测该瓦片 26 条 POI）；
- 地图页 `zoom>=12` 出现帮扶村名字、`zoom>=13` 出现学校名字；点击圆点仍打开详情；
- 村/校名字来自系统业务库（`/map/markers`），**前提是记录有经纬度**；部署前用
  `SELECT count(*) FROM schools WHERE latitude IS NULL OR longitude IS NULL;` 核查完整率。

### 9.4 已知限制

1. OSM 学校覆盖约 682 处，**不等于**教育局全部学校；"每一所学校"必须补全业务库坐标；
2. 常显标签有 120 条上限与像素格避让，密集城区会主动丢弃部分标签（缩放可看全）；
3. 标签 `pointer-events:none` 不拦截拖拽，点标签区域会穿透到地图（点圆点可打开详情）；
4. z14（约 700MB）需按市州分包，本次未做。

## 十、z14 预渲染交付（v1.18.12）

- 全省 z14：`.scratch/osm/tiles-z14`，**64,900 张 / 296.9MB**，渲染 560.7s（115.7 张/秒，0 失败）；
- 交付包（`deliverables/osm-tiles-z14-20261026/`）：
  - `guizhou-all_z14.zip` **283.7MB**（64,900 张，<512MB 单包上限）；
  - `guizhou-<slug>_z14.zip` ×9（21.5~63.8MB，合计 389.2MB/77,666 条目，含重叠）；
- 打包脚本：`python scripts/tiles/pack_prefecture_z14.py --source .scratch/osm/tiles-z14`；
- 校验：9 市州包逐个 `import_tiles` + `verify_tiles` 全通过；全省包与内置合并 **70,523 张 / zoom 5..12,14**；
- 与 z13 包叠加导入后 zoom 连续 5..14；村名 z≥12、校名 z≥13 由业务标签层常显（与 zoom 无关）；
- 限制：OSM 建筑仅 2 万处，z14 仍以路网/水系/村名/学校注记为主，无建筑轮廓级细节。

## 十一、导入“请求超时，请重试”排查（v1.18.19）

**现象**：导入 z14 全省包（283.7MB / 64,900 张）时前端提示“请求超时，请重试”。

**根因**：前端 axios 全局超时 30 秒；该包后端解压落盘实测 **62.3 秒**（本地
`import_tiles` 计时），必然超时。超时还会中断后端解压（部分瓦片已写入，重导会覆盖补齐）。

**已修复**：
- `importTiles` 单独使用 **15 分钟**超时（`TILE_IMPORT_TIMEOUT_MS`），并把上传进度回传页面；
- 导入期间显示进度条与“解压约需 1 分钟、请勿关闭页面”提示；
- 超时错误单独提示改用市州分包或稍后刷新，不再与“包结构不合法”等业务错误混用。

**现场建议**：
1. 全省包在机械硬盘/U 盘上可能 2~5 分钟，进度 100% 后仍在解压属正常；
2. 网络/磁盘慢时优先导入 9 个市州分包（21.5~63.8MB，约 10~25 秒/包）；
3. 导入中断不会破坏已有瓦片，重新导入同名覆盖即可；
4. 仍在旧版本（≤1.18.18）时，可先把 zip 放到本机目录，用
   `python scripts/tiles/import_tiles.py --source <zip> --target <瓦片目录>` 命令行导入，
   不受前端 30 秒超时限制。

## 十二、缩放看不到全省 / 没有图注（v1.18.31）

**现象**：导入 z13/z14 瓦片包后，地图缩不到全省；右侧没有图例/图注。

**根因（两条叠加）**：
1. 旧 z13/z14 包与 CI 安装包不含 z5–8 概览 → `tile-info.zoomLevels` 最低为 13/14，
   前端 `tileZoomLimits` 最多降 2 档（z13 包最小 z11），**物理上没有全省瓦片**；
2. `maxBounds` 用测量覆盖 bbox：只导入市州包时它只有该市州，缩放到全省会被 Leaflet 弹回。

**修复（v1.18.31）**：
- 每个瓦片包内置 **z5–8 全省概览**（31 张 / 0.8MB），单包导入即可缩到 z4~z5 看全省；
  新包目录 `deliverables/osm-tiles-20261031/`：
  `guizhou-overview_z5-8.zip`（0.8MB）、`guizhou-all_z13.zip`（96.0MB）、
  `guizhou-all_z14.zip`（284.5MB）、9 个市州 z14 包（22.3~64.6MB）；
- 前端 `tileViewBbox = 覆盖 bbox ∪ 全省 bbox`，`maxBounds` 不再锁死；新增「全省视图」按钮；
- 缺概览时显示「请导入 guizhou-overview_z5-8.zip」并隐藏全省按钮；
- 右侧新增图例/图注：帮扶村（z≥12 常显）、学校（z≥13 常显）、乡镇/县市、道路/水系/行政界，
  以及瓦片数/层级/来源 + `© OpenStreetMap contributors` 署名；新增比例尺；
- 安装包恢复内置 z5–12（5,623 张 / 60MB），新装即使不导入任何包也能看全省。

**现场操作**：
1. 已导入旧 z13/z14 包的：补导 `guizhou-overview_z5-8.zip`（0.8MB，几秒完成）即可缩到全省；
2. 或直接用新包重导（旧包可删除，同名瓦片覆盖）；
3. 新装 v1.18.31：内置 z5–12，直接可看全省；需要 z13/z14 细节再导入新包。

**校验**：`import_tiles` + `verify_tiles` 逐个通过；后端合并后 `zoomLevels=5..12,14`、
z14 瓦片 200；前端 95 项瓦片单测通过。

---

## 八、Z14 精度升级（2026-12-10，v4 管线）

针对「最高级 z14 的几何/注记精度与体积」做的一次升级，**层级、坐标系、切片规则、包命名、
MANIFEST 字段与导入方式全部不变**，旧包可直接被新包覆盖。

### 8.1 命令（可复现）

```bash
# 1) 提取：按目标层级推导简化容差（z14 → 线 4.2m / 环 6.8m / 洞 4.2m）
backend/.venv/Scripts/python.exe scripts/tiles/osm_extract.py \
  --input .scratch/osm/guizhou.osm.pbf --output .scratch/osm/layers.pkl \
  --stats --target-zoom 14 --max-bytes 400000000

# 2) 渲染：PNG-8 调色板 + zlib 最高压缩（体积约降 40%）
backend/.venv/Scripts/python.exe scripts/tiles/render_osm_tiles.py \
  --input .scratch/osm/layers.pkl --zoom 5-14 --out .scratch/osm/tiles-v4 \
  --jobs 2 --png-mode palette

# 3) 打包（与旧版同名同结构）
python .scratch/pack_z5_12.py                      # guizhou-all_z5-12.zip
python scripts/tiles/pack_guizhou_bundles.py --overview-dir .scratch/osm/tiles-v4 \
  --detail-dir .scratch/osm/tiles-v4 --detail-zoom 13 \
  --out-dir deliverables/osm-tiles-20261210 --skip-prefectures
python scripts/tiles/pack_guizhou_bundles.py --overview-dir .scratch/osm/tiles-v4 \
  --detail-dir .scratch/osm/tiles-v4 --detail-zoom 14 \
  --out-dir deliverables/osm-tiles-20261210
```

### 8.2 改了什么

| 项 | 旧 | 新 |
|---|---|---|
| 提取简化容差 | 固定 线 30m / 环 50m / 洞 22m（按 z11 调） | `--target-zoom` 按目标级推导（z14 → 4.2m / 6.8m / 4.2m，< 1px） |
| 线要素渲染抽稀 | 经/纬任一方向 ≥2px 才保留（斜向可达 2.7px ≈ 23m） | 像素空间欧氏距离 0.75px |
| 水体/公园注记锚点 | 顶点均值（凹形/环状水体落到岸外） | 内部点（近似 pole of inaccessibility） |
| 路名注记 | 固定截断 8 字（易产生误导性半截名） | 按字宽自适应，超宽才截断并加省略号 |
| PNG 编码 | 24bit RGB + optimize | 可选 `--png-mode palette`（8bit，MAXCOVERAGE 量化）+ `compress_level=9` |
| 抽稀缓存 | 无上限（z14 精细化后 4 进程 OOM） | `DECIMATE_CACHE_MAX=20000` 条上限 |

### 8.3 实测结果（贵州全域）

- 数据源时间戳 2026-11-29（上一版 2026-10-21）；关系拼接 672/677、洞 1,681、POI 698。
- 带名称的 1,353 个面中，注记点落在面外的数量：**168 → 0**。
- 覆盖：与 2026-10-31 版逐瓦片比对，z13 16,422/16,422、z14 64,900/64,900，**缺失 0、多余 0**。
- 体积：`guizhou-all_z14.zip` PNG 字节 312,163,680 → **196,737,118（-37.0%）**；
  `guizhou-all_z13.zip` -41.1%；`guizhou-overview_z5-8.zip` -59.6%。
- 调色板保真度：最大通道偏差 6/255、无任何像素偏差 >8（MEDIANCUT 会到 46/255，故弃用）。
- 完整性：权威集 86,945 张全量解码 0 异常；13 个包 MANIFEST 自洽、零字节 0；
  `verify_tiles.py --require-min 86945 --sample 20` 与 `import_tiles.py --dry-run` 均通过。

### 8.4 注意

- `--png-mode` 默认仍是 `rgb`（字节兼容旧包），交付包显式用 `palette`；
- 整包替换建议同时导入 `guizhou-all_z5-12.zip` 与 z13/z14 包，避免新旧数据跨层级几何不一致；
- 渲染内存：z14 精细化后建议 `--jobs 2`（4 进程在 16GB 机器上曾 OOM）。

### 8.5 第二档精度（2026-12-10 晚，代码已就绪，默认不启用）

在 8.2 的基础上还能再提一档，四项均已实现并实测，**默认参数不变**（不影响已交付包）：

| 项 | 命令 | 收益 | 代价 |
|---|---|---|---|
| 几何层超采样 | `--supersample 2` | 光栅化取整偏差 ~0.5px → **~0.25px**；道路/水系/面**全部抗锯齿**（此前仅行政边界有） | 单张 19ms → 29ms；体积 **+31%**（仍比原 RGB 小 38%） |
| 提取容差再减半 | `--precision-px 0.25` | z14 线/环/洞容差 4.2m → **2.1m** | pkl 61.3MB → 77.2MB；渲染 29ms → 33ms |
| 坐标取整 | （已默认生效） | 5 位 → 6 位小数，1.1m → **0.11m** | 可忽略 |
| POI 注记锚点 | （已默认生效） | way 质心 → 内部点；实测 **11 个** POI 锚点被修正 | 无 |

样本实测（贵阳 z14 110 张）：ss=1 914KB / 27.1s，ss=2 1,200KB / 28.0s；
单张渲染 ss=1 19ms、ss=2 29ms、ss=2+精细图层 33ms。全量重渲估算约 25 分钟（`--jobs 2`）。

> 若要产出第二档交付包：按 8.1 重新提取（加 `--precision-px 0.25`）→ 渲染加 `--supersample 2`
> → 重新打包与校验（约 40 分钟）。**注意**：新包与 2026-12-10 已交付包字节不同，
> 需整包替换（z5–12 + z13/z14 一起），避免跨层级不一致。

### 8.6 路名沿线文字（旋转注记，2026-12-10）

路名注记不再一律横排，而是贴合道路走向：

- 走向取"中点前后各 22px"两点连线（只看中点所在单段会因短线段频繁抖动）；
- 文字始终保持正向（|angle| ≤ 90°），超过 80° 或 run 短于 40px 时退回横排；
- 旋转后的外接矩形参与碰撞避让，描边、字号、优先级与去重规则不变；
- 实测：贵阳 z14 样例 `玉厂路` 沿道路倾斜约 70°，正向可读、描边完整、无重叠。

### 8.7 行政边界坐标系修正（2026-12-10，重要）

`scripts/tiles/audit_boundaries.py`（新增，只读比对）实测结论：

| 口径 | 整体偏移 | 边界最近距离 p50 | 扣除偏移后残差 p50 |
|---|---|---|---|
| 原样使用内置 `guizhou.json` | **196.1 m**（z14 ≈ 23 px） | 360.2 m | 65.1 m |
| 按 GCJ-02 → WGS-84 转换后 | **0.1 m** | 72.9 m | 2.4 m |

即：内置 GeoJSON 来自 DataV GeoAtlas，坐标为 **GCJ-02**，而瓦片与系统标注均为 WGS-84。

**2026-12-11 已就地修复**：`frontend/src/assets/geo/guizhou.json` 的 27,207 个坐标点
（geometry + center + centroid）已转换为 WGS-84，审计复核整体偏移 **0.1 m**；
`render_osm_tiles.py` 默认随之改为 `--boundary-crs wgs84`（`gcj02` 仅用于读历史文件）。
ECharts 矢量地图、`MapPicker` 取点、瓦片边界三处口径自此一致。
审计报告见 `deliverables/boundary-audit-20261210.md`。

> 历史坐标迁移：2026-12-11 之前通过 `MapPicker` 在旧（GCJ-02）地图上选取保存的
> 帮扶村/学校坐标仍是 GCJ-02，会偏移约 200~500 m。确认来源后可用
> `python scripts/convert_marker_coords_gcj02.py --dry-run` 评估、
> `--apply --backup <json>` 迁移（脚本默认不写库）。

```bash
python scripts/tiles/audit_boundaries.py --pbf .scratch/osm/guizhou.osm.pbf \
  --geojson frontend/src/assets/geo/guizhou.json \
  --out deliverables/boundary-audit.md --json deliverables/boundary-audit.json
```

> 说明：OSM 中国行政区划的 `admin_level` 口径为 **省=4、县/区=6、乡镇/街道=8**；
> 审计脚本按 6 级匹配县级边界。个别县与 OSM 差异较大（现势性差异），
> 脚本只出报告，**不自动改动业务数据**。

### 8.8 2026-12-15 交付版（v5 管线）：注记避让比例尺/署名 + 纯函数抽离

- **注记避让固定占位**：`Renderer._draw_labels` 排字前把右下角比例尺、左下角署名区域作为固定占位加入
  碰撞列表（`tile_core.collect_reserved_boxes`），注记不再压住比例尺/署名。
  抽样 200 张瓦片（z10–14）实测：348 条注记 **0 条**落入占位区（`scripts/tiles/verify_label_avoidance.py`）。
- **渲染纯函数抽离**：投影/瓦片索引/GCJ-02→WGS-84 反算/比例尺量算/折线弧长走向/文本自适应/碰撞判断
  抽到 `scripts/tiles/tile_core.py`（`render_osm_tiles.py` 保留同名再导出），新增
  `backend/tests/unit/test_tile_core.py`；改参数不必全量重渲即可验证。`--selftest` 保持通过。
- **当前最佳交付包**：`deliverables/osm-tiles-20261215/`（13 个包 + `SHA256SUMS.txt` + `summary.json` + `README.md`），
  取代 `deliverables/osm-tiles-20261212/`；后者保留作**回滚对照**（更早的 `2026-10-31` 为体积基线）。
- **安装包内置资产**：已发布 Release `tiles-v2` → `map-tiles-v2.zip`（仅 z5–12，5,623 张 PNG，
  38,902,874 B，SHA256 `f66275f88df10f6f39d87901f89cd7551f3e3ea465ae42d892b16f3bdbafe696`），
  三条构建链（`build-windows.yml`、`build-arm64.yml` ×2）已同步；安装包内置瓦片由 63.5MB 降到 39.0MB。
- **整包替换**：先导入 `guizhou-all_z5-12.zip`，再导入 `guizhou-all_z14.zip`（或 z13 / 市州 z14 包），
  保证 z5–z14 出自同一份数据（避免新旧跨层级几何不一致）。
- **复现命令**：
  ```bash
  python scripts/tiles/render_osm_tiles.py --input .scratch/osm/layers-fine.pkl \
    --zoom 5-14 --out .scratch/osm/tiles-v7 --jobs 2 --png-mode palette --supersample 2
  python .scratch/pack_z5_12.py
  python scripts/tiles/pack_guizhou_bundles.py --overview-dir .scratch/osm/tiles-v7 \
    --detail-dir .scratch/osm/tiles-v7 --detail-zoom 13 \
    --out-dir deliverables/osm-tiles-20261215 --skip-prefectures
  python scripts/tiles/pack_guizhou_bundles.py --overview-dir .scratch/osm/tiles-v7 \
    --detail-dir .scratch/osm/tiles-v7 --detail-zoom 14 --out-dir deliverables/osm-tiles-20261215
  python scripts/tiles/verify_label_avoidance.py --tiles .scratch/osm/tiles-v7 --sample 200
  ```
