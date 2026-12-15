# -*- coding: utf-8 -*-
"""内置边界坐标系防回归门禁（S1 / R1）。

## 为什么需要

`frontend/src/assets/geo/guizhou.json` 已于 2026-12-11 就地转换为 **WGS-84**，
瓦片渲染器默认 `--boundary-crs wgs84`；若有人照旧方案"再转一次"（或把渲染默认值
改回 gcj02），会引入约 **426 m** 反向偏移，而单测不容易发现。

本门禁做三件事：
1. 渲染器 `--boundary-crs` 默认值必须是 `wgs84`，且 `BOUNDARY_CRS = "wgs84"`；
2. `OfflineMap.vue` / `MapPicker.vue` 不得引入 `wgs84ToGcj02` / `gcj02ToWgs84`；
3. 可选 `--pbf <guizhou.osm.pbf>`：抽样比对内置边界与 OSM，整体偏移须 < 50 m。

## 用法

    python scripts/check_boundary_crs.py
    python scripts/check_boundary_crs.py --pbf .scratch/osm/guizhou.osm.pbf
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RENDERER = ROOT / "scripts" / "tiles" / "render_osm_tiles.py"
FRONTEND_FILES = (
    "frontend/src/components/map/OfflineMap.vue",
    "frontend/src/components/MapPicker.vue",
)
FORBIDDEN_TOKENS = ("wgs84ToGcj02", "gcj02ToWgs84")
MAX_OFFSET_M = 50.0


def check_renderer(text: str) -> list[str]:
    """断言渲染器默认边界坐标系为 WGS-84。"""
    problems: list[str] = []
    if 'BOUNDARY_CRS = "wgs84"' not in text:
        problems.append('render_osm_tiles.py 缺少 BOUNDARY_CRS = "wgs84"（默认边界坐标系被改动？）')
    idx = text.find('add_argument("--boundary-crs"')
    if idx < 0:
        problems.append("render_osm_tiles.py 未找到 --boundary-crs 参数定义")
    elif 'default="wgs84"' not in text[idx:idx + 400]:
        problems.append("render_osm_tiles.py 的 --boundary-crs 默认值必须为 wgs84")
    return problems


def check_frontend(root: Path) -> list[str]:
    """断言两个地图组件未引入额外的坐标系转换。"""
    problems: list[str] = []
    for rel in FRONTEND_FILES:
        path = root / rel
        if not path.is_file():
            problems.append(f"缺少地图组件: {rel}")
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for token in FORBIDDEN_TOKENS:
            if token in text:
                problems.append(f"{rel} 引入了坐标系转换函数 {token}（内置边界已统一为 WGS-84）")
    return problems


def _deviation(pbf: str, geojson: Path, samples: int) -> tuple[float, float]:
    """返回 (整体偏移 m, 边界最近距离中位数 m)。"""
    sys.path.insert(0, str(Path(__file__).resolve().parent / "tiles"))
    import audit_boundaries as ab

    by_level = ab.read_osm_admin(Path(pbf))
    osm_county = {ab._norm_name(item["name"]): item for item in by_level[6]}
    geo = ab.load_geojson(geojson)
    _rows, summary = ab._compare(geo, osm_county, samples)
    return (
        float(summary["global_offset_m"]["distance"]),
        float(summary["median_distance_m"]["p50"] or 0.0),
    )


def check_pbf(pbf: str, geojson: Path, samples: int = 60) -> tuple[list[str], dict]:
    """抽样比对 OSM；整体偏移超过阈值即失败。"""
    offset_m, median_m = _deviation(pbf, geojson, samples)
    problems: list[str] = []
    if offset_m >= MAX_OFFSET_M:
        problems.append(
            f"内置边界相对 OSM 整体偏移 {offset_m:.1f} m ≥ {MAX_OFFSET_M:.0f} m（坐标系被重复转换？）"
        )
    return problems, {"offset_m": round(offset_m, 2), "median_m": round(median_m, 2)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="内置边界坐标系防回归门禁")
    parser.add_argument("--pbf", default="", help="可选：OSM 提取包，抽样复核偏移")
    parser.add_argument("--geojson", default=str(ROOT / "frontend/src/assets/geo/guizhou.json"))
    parser.add_argument("--samples", type=int, default=60)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    problems = check_renderer(RENDERER.read_text(encoding="utf-8"))
    problems.extend(check_frontend(ROOT))
    detail: dict = {}
    if args.pbf:
        pbf_problems, detail = check_pbf(args.pbf, Path(args.geojson), args.samples)
        problems.extend(pbf_problems)

    if args.json:
        print(json.dumps({"ok": not problems, "problems": problems, **detail},
                         ensure_ascii=False, indent=2))
    else:
        print("边界坐标系检查：renderer 默认 wgs84 / 前端组件无坐标系转换"
              + (f" / OSM 偏移 {detail.get('offset_m')} m" if detail else ""))
        for problem in problems:
            print("  ✗ " + problem)
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
