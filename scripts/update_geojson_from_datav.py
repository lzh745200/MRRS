#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用官方最新区划数据重建内置 `frontend/src/assets/geo/guizhou.json`（WGS-84）。

为什么需要
----------
2026-12-12 审计发现：内置文件把 **11 个县的多部件（飞地/飞地式多边形）几何丢了**，
只保留了第一个部件，合计缺失约 247 km²（钟山区 -99.1 km²、天柱县 -65.7 km²、
西秀区 -39.2 km²、施秉县 -21.4 km²、水城区 -8.3 km² 等）。这直接导致：

- 矢量地图与瓦片边界缺少这些区域（"缺失"）；
- 与 OSM 边界比对时出现大偏差（钟山区中位偏差 5.4 km）。

本脚本从阿里云 DataV GeoAtlas（与内置文件同源，官方区划）重新拉取
`520000_full.json` + 9 个市州 `<adcode>_full.json`，**保留全部部件**，
并把 GCJ-02 坐标迭代转换为 WGS-84（与瓦片、系统标注一致）。

兼容性
------
- 顶层结构、要素数（88）、属性键与顺序、几何类型（单部件 Polygon / 多部件 MultiPolygon）
  与既有文件一致；ECharts `registerMap`、瓦片渲染 `load_admin_geo`、审计脚本均支持两种几何类型；
- `pref_adcode` 保持字符串类型（与既有文件一致）。

用法
----
    # 使用已下载的文件（离线）
    python scripts/update_geojson_from_datav.py --source-dir <dir> --write

    # 直接联网拉取
    python scripts/update_geojson_from_datav.py --download --write

    # 同时重生成后端县级兜底坐标
    python scripts/update_geojson_from_datav.py --source-dir <dir> --write --update-county-coords

退出码：0 成功；2 参数/数据错误；3 校验未通过（不写盘）。
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
GEOJSON_PATH = ROOT / "frontend" / "src" / "assets" / "geo" / "guizhou.json"
COUNTY_COORDS_PATH = ROOT / "backend" / "app" / "data" / "county_coords.json"
PROVINCE_ADCODE = 520000
DATAV_BASE = "https://geo.datav.aliyun.com/areas_v3/bound"
COORD_DECIMALS = 6  # ≈0.11 m，z18 下仍小于 1 px

_GCJ_A = 6378245.0
_GCJ_EE = 0.00669342162296594323


def _gcj_lat(x: float, y: float) -> float:
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * math.pi) + 320.0 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    return ret


def _gcj_lon(x: float, y: float) -> float:
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    return ret


def gcj02_to_wgs84(lon: float, lat: float) -> Tuple[float, float]:
    """GCJ-02 → WGS-84（迭代收敛，误差 < 0.5 m）。"""
    wlon, wlat = lon, lat
    for _ in range(6):
        dlat = _gcj_lat(wlon - 105.0, wlat - 35.0)
        dlon = _gcj_lon(wlon - 105.0, wlat - 35.0)
        radlat = math.radians(wlat)
        magic = 1.0 - _GCJ_EE * math.sin(radlat) ** 2
        sqrtmagic = math.sqrt(magic)
        dlat = (dlat * 180.0) / ((_GCJ_A * (1.0 - _GCJ_EE)) / (magic * sqrtmagic) * math.pi)
        dlon = (dlon * 180.0) / (_GCJ_A / sqrtmagic * math.cos(radlat) * math.pi)
        wlon = lon - dlon
        wlat = lat - dlat
    return wlon, wlat


def _round_pt(pt: Sequence[float]) -> List[float]:
    return [round(float(pt[0]), COORD_DECIMALS), round(float(pt[1]), COORD_DECIMALS)]


def _point_in_ring(point: Tuple[float, float], ring: Sequence[Sequence[float]]) -> bool:
    x, y = point
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > y) != (yj > y):
            if x < (xj - xi) * (y - yi) / (yj - yi) + xi:
                inside = not inside
        j = i
    return inside


def _dist_to_ring(point: Tuple[float, float], ring: Sequence[Sequence[float]]) -> float:
    px, py = point
    best = float("inf")
    for i in range(len(ring) - 1):
        ax, ay = ring[i][0], ring[i][1]
        bx, by = ring[i + 1][0], ring[i + 1][1]
        dx, dy = bx - ax, by - ay
        seg = dx * dx + dy * dy
        if seg <= 0:
            d = math.hypot(px - ax, py - ay)
        else:
            t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg))
            d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
        best = min(best, d)
    return best


def _interior_point(rings: Sequence[Sequence[Sequence[float]]], grid: int = 24) -> Tuple[float, float]:
    """面内点：优先最大外环的顶点均值，落在面外时取最深入内部的采样点。"""
    outer = max(rings, key=len)
    pts = [p for p in outer]
    cx = sum(p[0] for p in pts) / len(pts)
    cy = sum(p[1] for p in pts) / len(pts)
    if any(_point_in_ring((cx, cy), ring) for ring in rings):
        return cx, cy
    min_lon = min(p[0] for p in pts)
    max_lon = max(p[0] for p in pts)
    min_lat = min(p[1] for p in pts)
    max_lat = max(p[1] for p in pts)
    best, best_dist = (cx, cy), -1.0
    for i in range(grid):
        lat = min_lat + (max_lat - min_lat) * (i + 0.5) / grid
        for j in range(grid):
            lon = min_lon + (max_lon - min_lon) * (j + 0.5) / grid
            if not any(_point_in_ring((lon, lat), ring) for ring in rings):
                continue
            dist = min(_dist_to_ring((lon, lat), ring) for ring in rings)
            if dist > best_dist:
                best_dist, best = dist, (lon, lat)
    return best


def _area_km2(ring: Sequence[Sequence[float]]) -> float:
    lat0 = sum(p[1] for p in ring) / len(ring)
    kx = 111.320 * math.cos(math.radians(lat0))
    ky = 110.540
    s = 0.0
    for i in range(len(ring) - 1):
        x1, y1 = ring[i][0] * kx, ring[i][1] * ky
        x2, y2 = ring[i + 1][0] * kx, ring[i + 1][1] * ky
        s += x1 * y2 - x2 * y1
    return abs(s) / 2.0


def _load_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _fetch(adcode: int, dest: Path) -> Dict[str, Any]:
    import urllib.request

    url = f"{DATAV_BASE}/{adcode}_full.json"
    with urllib.request.urlopen(url, timeout=60) as resp:  # noqa: S310 - 固定官方域名
        raw = resp.read()
    dest.write_bytes(raw)
    return json.loads(raw.decode("utf-8"))


def build_features(source_dir: Path | None, download: bool) -> List[Dict[str, Any]]:
    tmp_dir = source_dir or (ROOT / ".scratch" / "geodata")
    tmp_dir.mkdir(parents=True, exist_ok=True)

    def read(adcode: int) -> Dict[str, Any]:
        path = tmp_dir / f"datav_{adcode}_full.json"
        if path.is_file():
            return _load_json(path)
        if download:
            return _fetch(adcode, path)
        raise SystemExit(f"[错误] 缺少 {path}（加 --download 联网拉取）")

    province = read(PROVINCE_ADCODE)
    features: List[Dict[str, Any]] = []
    for city in province["features"]:
        cp = city["properties"]
        city_adcode = int(cp["adcode"])
        city_name = str(cp["name"])
        data = read(city_adcode)
        for feat in data["features"]:
            props = feat["properties"]
            geom = feat["geometry"]
            raw_polys = [geom["coordinates"]] if geom["type"] == "Polygon" else geom["coordinates"]
            polys: List[List[List[List[float]]]] = []
            for poly in raw_polys:
                rings: List[List[List[float]]] = []
                for ring in poly:
                    converted = [_round_pt(gcj02_to_wgs84(p[0], p[1])) for p in ring]
                    # 去连续重复点并保证闭合
                    cleaned: List[List[float]] = []
                    for pt in converted:
                        if not cleaned or cleaned[-1] != pt:
                            cleaned.append(pt)
                    if len(cleaned) >= 3 and cleaned[0] != cleaned[-1]:
                        cleaned.append(list(cleaned[0]))
                    if len(cleaned) >= 4:
                        rings.append(cleaned)
                if rings:
                    polys.append(rings)
            if not polys:
                raise SystemExit(f"[错误] {props.get('name')} 无有效几何")

            outer_rings = [poly[0] for poly in polys]
            center = _round_pt(gcj02_to_wgs84(*props["center"]))
            centroid = _round_pt(gcj02_to_wgs84(*props["centroid"]))
            if not any(_point_in_ring((centroid[0], centroid[1]), ring) for ring in outer_rings):
                centroid = _round_pt(_interior_point(outer_rings))

            geometry = (
                {"type": "Polygon", "coordinates": polys[0]}
                if len(polys) == 1
                else {"type": "MultiPolygon", "coordinates": polys}
            )
            features.append(
                {
                    "type": "Feature",
                    "properties": {
                        "adcode": props["adcode"],
                        "name": props["name"],
                        "center": center,
                        "centroid": centroid,
                        "childrenNum": props.get("childrenNum", 0),
                        "level": props.get("level", "district"),
                        "parent": props.get("parent", {"adcode": city_adcode}),
                        "subFeatureIndex": props.get("subFeatureIndex", 0),
                        "acroutes": props.get("acroutes", []),
                        "prefecture": city_name,
                        "pref_adcode": str(city_adcode),
                    },
                    "geometry": geometry,
                }
            )
    return features


def validate(features: List[Dict[str, Any]], old: Dict[str, Any] | None) -> List[str]:
    errors: List[str] = []
    if len(features) != 88:
        errors.append(f"要素数应为 88，实际 {len(features)}")
    names = [f["properties"]["name"] for f in features]
    if len(set(names)) != len(names):
        errors.append("存在重复县名")
    if old is not None:
        old_codes = {str(f["properties"]["adcode"]) for f in old["features"]}
        new_codes = {str(f["properties"]["adcode"]) for f in features}
        if old_codes != new_codes:
            errors.append(f"adcode 集合变化：缺 {sorted(old_codes - new_codes)} 多 {sorted(new_codes - old_codes)}")
        old_names = {f["properties"]["name"] for f in old["features"]}
        if old_names != set(names):
            errors.append(f"县名集合变化：缺 {sorted(old_names - set(names))} 多 {sorted(set(names) - old_names)}")
    for f in features:
        name = f["properties"]["name"]
        geom = f["geometry"]
        polys = [geom["coordinates"]] if geom["type"] == "Polygon" else geom["coordinates"]
        for poly in polys:
            for ring in poly:
                if ring[0] != ring[-1]:
                    errors.append(f"{name}: 环未闭合")
                for i in range(1, len(ring)):
                    if ring[i] == ring[i - 1]:
                        errors.append(f"{name}: 存在连续重复点")
                        break
                for p in ring:
                    if not (-180 <= p[0] <= 180 and -90 <= p[1] <= 90):
                        errors.append(f"{name}: 坐标越界 {p}")
                        break
        outer = [poly[0] for poly in polys]
        c = f["properties"]["centroid"]
        if not any(_point_in_ring((c[0], c[1]), ring) for ring in outer):
            errors.append(f"{name}: centroid 落在面外")
    return errors


def report(features: List[Dict[str, Any]], old: Dict[str, Any] | None) -> None:
    old_by = {str(f["properties"]["adcode"]): f for f in (old or {}).get("features", [])}
    restored = []
    total_delta = 0.0
    for f in features:
        adcode = str(f["properties"]["adcode"])
        geom = f["geometry"]
        polys = [geom["coordinates"]] if geom["type"] == "Polygon" else geom["coordinates"]
        new_area = sum(_area_km2(poly[0]) for poly in polys)
        old_f = old_by.get(adcode)
        if old_f:
            og = old_f["geometry"]
            old_polys = [og["coordinates"]] if og["type"] == "Polygon" else og["coordinates"]
            old_area = sum(_area_km2(poly[0]) for poly in old_polys)
            if len(polys) != len(old_polys) or abs(new_area - old_area) > 0.5:
                restored.append(
                    (f["properties"]["name"], len(old_polys), len(polys), old_area, new_area)
                )
                total_delta += new_area - old_area
    print(f"要素数：{len(features)}；多部件县：{sum(1 for f in features if f['geometry']['type'] == 'MultiPolygon')}")
    if restored:
        print(f"几何变化 {len(restored)} 个县，合计面积 {total_delta:+.1f} km²：")
        for name, o_parts, n_parts, o_area, n_area in sorted(restored, key=lambda r: -(r[4] - r[3])):
            print(
                f"  {name:<12} 部件 {o_parts} → {n_parts}；面积 {o_area:8.1f} → {n_area:8.1f} km²"
                f"（{n_area - o_area:+.1f}）"
            )


def write_county_coords(features: List[Dict[str, Any]]) -> None:
    counties: Dict[str, Any] = {}
    pref_acc: Dict[str, List[Tuple[float, float]]] = {}
    pref_count: Dict[str, int] = {}
    pref_adcode: Dict[str, str] = {}
    for f in features:
        p = f["properties"]
        counties[p["name"]] = {
            "lng": p["centroid"][0],
            "lat": p["centroid"][1],
            "prefecture": p["prefecture"],
            "adcode": p["adcode"],
        }
        pref_acc.setdefault(p["prefecture"], []).append((p["centroid"][0], p["centroid"][1]))
        pref_count[p["prefecture"]] = pref_count.get(p["prefecture"], 0) + 1
        pref_adcode[p["prefecture"]] = p["pref_adcode"]
    prefectures = {
        name: {
            "lng": round(sum(pt[0] for pt in pts) / len(pts), 6),
            "lat": round(sum(pt[1] for pt in pts) / len(pts), 6),
            "countyCount": pref_count[name],
            "adcode": int(pref_adcode[name]),
        }
        for name, pts in pref_acc.items()
    }
    all_pts = [(c["lng"], c["lat"]) for c in counties.values()]
    payload = {
        "schemaVersion": 1,
        "source": "frontend/src/assets/geo/guizhou.json 的 centroid（官方 DataV 区划，GCJ-02→WGS-84）",
        "coordinateSystem": "WGS-84",
        "provinceCenter": {
            "lng": round(sum(p[0] for p in all_pts) / len(all_pts), 2),
            "lat": round(sum(p[1] for p in all_pts) / len(all_pts), 2),
        },
        "prefectures": prefectures,
        "counties": counties,
    }
    COUNTY_COORDS_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"已重生成 {COUNTY_COORDS_PATH.relative_to(ROOT)}（{len(counties)} 县 / {len(prefectures)} 市州）")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="用官方最新区划重建内置 GeoJSON（WGS-84，保留全部部件）")
    ap.add_argument("--source-dir", default=None, help="已下载的 DataV 文件目录（datav_<adcode>_full.json）")
    ap.add_argument("--download", action="store_true", help="缺失文件时联网拉取")
    ap.add_argument("--write", action="store_true", help="校验通过后写盘（默认只做 dry-run 报告）")
    ap.add_argument("--update-county-coords", action="store_true", help="同时重生成 backend/app/data/county_coords.json")
    args = ap.parse_args(argv)

    old = _load_json(GEOJSON_PATH) if GEOJSON_PATH.is_file() else None
    features = build_features(Path(args.source_dir) if args.source_dir else None, args.download)
    errors = validate(features, old)
    report(features, old)
    if errors:
        print("[校验失败] " + "；".join(errors[:10]))
        return 3
    print("[校验通过] 88 要素、环闭合、无重复点、坐标合法、centroid 均在面内")
    if not args.write:
        print("dry-run：未写盘（加 --write 生效）")
        return 0

    payload = {"type": "FeatureCollection", "features": features}
    GEOJSON_PATH.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    print(f"已写入 {GEOJSON_PATH.relative_to(ROOT)}（{GEOJSON_PATH.stat().st_size / 1024:.0f} KB）")
    if args.update_county_coords:
        write_county_coords(features)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
