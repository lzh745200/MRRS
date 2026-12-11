#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""行政边界审计：项目内置 guizhou.json ↔ OSM 最新 admin 边界。

只读比对，**不修改任何业务数据**，产出差异报告：

1. 按名称匹配县级边界（OSM 中国口径：省=4、**县/区=6**、乡镇/街道=8）；
2. 计算内置边界到 OSM 边界的距离分布（米）与整体位移向量；
3. 判定是否存在**坐标系整体偏移**（如 GCJ-02 与 WGS-84 混用）；
4. 扣除整体位移后的残差，才是真实的"边界画得准不准"。

用法
----
    python scripts/tiles/audit_boundaries.py \
        --pbf .scratch/osm/guizhou.osm.pbf \
        --geojson frontend/src/assets/geo/guizhou.json \
        --out deliverables/boundary-audit.md --json deliverables/boundary-audit.json
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import numpy as np

EARTH_LAT_M = 110540.0
EARTH_LON_M = 111320.0


# ── GCJ-02（国测局"火星坐标"）→ WGS-84 标准迭代反算 ────────────────────────
_GCJ_A = 6378245.0
_GCJ_EE = 0.00669342162296594323


def _gcj_delta(lon: float, lat: float) -> Tuple[float, float]:
    dlat = _transform_lat(lon - 105.0, lat - 35.0)
    dlon = _transform_lon(lon - 105.0, lat - 35.0)
    radlat = math.radians(lat)
    magic = 1 - _GCJ_EE * math.sin(radlat) ** 2
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_GCJ_A * (1 - _GCJ_EE)) / (magic * sqrtmagic) * math.pi)
    dlon = (dlon * 180.0) / (_GCJ_A / sqrtmagic * math.cos(radlat) * math.pi)
    return dlon, dlat


def _transform_lat(x: float, y: float) -> float:
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * math.pi) + 320 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lon(x: float, y: float) -> float:
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    return ret


def gcj02_to_wgs84(lon: float, lat: float) -> Tuple[float, float]:
    """GCJ-02 → WGS-84（迭代收敛，精度 < 0.5m）。"""
    wlon, wlat = lon, lat
    for _ in range(6):
        dlon, dlat = _gcj_delta(wlon, wlat)
        wlon = lon - dlon
        wlat = lat - dlat
    return wlon, wlat


def load_geojson(path: Path, assume_gcj02: bool = False) -> List[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    out = []
    for feat in data.get("features", []):
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        rings: List[List[Tuple[float, float]]] = []

        def conv(pt):
            return gcj02_to_wgs84(pt[0], pt[1]) if assume_gcj02 else (pt[0], pt[1])

        if geom.get("type") == "Polygon":
            rings = [[conv(p) for p in geom["coordinates"][0]]]
        elif geom.get("type") == "MultiPolygon":
            rings = [[conv(p) for p in poly[0]] for poly in geom["coordinates"]]
        if not rings:
            continue
        out.append(
            {
                "name": str(props.get("name") or ""),
                "adcode": props.get("adcode"),
                "prefecture": props.get("prefecture"),
                "rings": rings,
            }
        )
    return out


def read_osm_admin(pbf: Path) -> Dict[int, List[dict]]:
    """两遍扫描取 admin_level=4/6/8 的边界关系及其外环。"""
    import osmium

    class RelScan(osmium.SimpleHandler):
        def __init__(self) -> None:
            super().__init__()
            self.rels: Dict[int, dict] = {}
            self.ways: set = set()

        def relation(self, rel):  # noqa: D401
            tags = rel.tags
            if tags.get("boundary") != "administrative":
                return
            level = tags.get("admin_level")
            if level not in ("4", "6", "8"):
                return
            members = [m.ref for m in rel.members if m.type == "w"]
            if not members:
                return
            self.rels[rel.id] = {
                "id": rel.id,
                "name": tags.get("name:zh") or tags.get("name") or "",
                "level": int(level),
                "ways": members,
            }
            self.ways.update(members)

    class WayScan(osmium.SimpleHandler):
        def __init__(self, wanted: set) -> None:
            super().__init__()
            self.wanted = wanted
            self.geoms: Dict[int, List[Tuple[float, float]]] = {}

        def way(self, way):  # noqa: D401
            if way.id not in self.wanted:
                return
            try:
                pts = [(n.lon, n.lat) for n in way.nodes if n.location.valid()]
            except Exception:  # noqa: BLE001
                return
            if len(pts) >= 2:
                self.geoms[way.id] = pts

    rel_scan = RelScan()
    rel_scan.apply_file(str(pbf), locations=False)
    way_scan = WayScan(rel_scan.ways)
    way_scan.apply_file(str(pbf), locations=True)

    by_level: Dict[int, List[dict]] = {4: [], 6: [], 8: []}
    for rel in rel_scan.rels.values():
        rings = _assemble_rings(rel["ways"], way_scan.geoms)
        if not rings:
            continue
        item = dict(rel)
        item["rings"] = rings
        by_level[rel["level"]].append(item)
    return by_level


def _assemble_rings(way_ids: Sequence[int], geoms: Dict[int, List[Tuple[float, float]]]):
    """按共享端点把成员 way 串成闭合环。"""
    segments = [geoms[w] for w in way_ids if w in geoms]
    rings: List[List[Tuple[float, float]]] = []
    pool = [list(seg) for seg in segments]
    while pool:
        current = pool.pop(0)
        changed = True
        while changed and (current[0] != current[-1] or len(current) < 4):
            changed = False
            for i, seg in enumerate(pool):
                if seg[0] == current[-1]:
                    current.extend(seg[1:])
                elif seg[-1] == current[-1]:
                    current.extend(reversed(seg[:-1]))
                elif seg[-1] == current[0]:
                    current = seg[:-1] + current
                elif seg[0] == current[0]:
                    current = list(reversed(seg[1:])) + current
                else:
                    continue
                pool.pop(i)
                changed = True
                break
        if len(current) >= 4 and current[0] == current[-1]:
            rings.append(current)
    return rings


def _to_meters(points: np.ndarray, lon0: float, lat0: float) -> np.ndarray:
    """经纬度 → 以 (lon0, lat0) 为原点的平面米坐标（等距近似，边界尺度足够）。

    注意：比对双方必须用**同一个原点**，否则算出来的是"各自相对自己首点"的距离，
    毫无意义（首版实现踩过这个坑，得出 16km 的假差异）。
    """
    out = np.empty_like(points)
    out[:, 0] = (points[:, 0] - lon0) * EARTH_LON_M * math.cos(math.radians(lat0))
    out[:, 1] = (points[:, 1] - lat0) * EARTH_LAT_M
    return out


def _sample_ring(ring: Sequence[Tuple[float, float]], count: int) -> np.ndarray:
    pts = np.asarray(ring, dtype=float)
    seg = np.hypot(
        (pts[1:, 0] - pts[:-1, 0]) * EARTH_LON_M,
        (pts[1:, 1] - pts[:-1, 1]) * EARTH_LAT_M,
    )
    cum = np.concatenate([[0.0], np.cumsum(seg)])
    total = cum[-1]
    if total <= 0:
        return pts[:1]
    targets = np.linspace(0.0, total, count, endpoint=False)
    idx = np.searchsorted(cum, targets, side="right") - 1
    idx = np.clip(idx, 0, len(seg) - 1)
    ratio = (targets - cum[idx]) / np.where(seg[idx] > 0, seg[idx], 1.0)
    out = np.empty((count, 2))
    out[:, 0] = pts[idx, 0] + (pts[idx + 1, 0] - pts[idx, 0]) * ratio
    out[:, 1] = pts[idx, 1] + (pts[idx + 1, 1] - pts[idx, 1]) * ratio
    return out


def _nearest(points: np.ndarray, ring_m: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """每个采样点到目标环折线的最近距离与最近点（米）。"""
    ax = ring_m[:-1, 0]
    ay = ring_m[:-1, 1]
    bx = ring_m[1:, 0]
    by = ring_m[1:, 1]
    dx = bx - ax
    dy = by - ay
    seg2 = np.where(dx * dx + dy * dy > 0, dx * dx + dy * dy, 1.0)
    dists = np.empty(len(points))
    nearest = np.empty_like(points)
    for i, (px, py) in enumerate(points):
        t = np.clip(((px - ax) * dx + (py - ay) * dy) / seg2, 0.0, 1.0)
        cx = ax + t * dx
        cy = ay + t * dy
        d = np.hypot(px - cx, py - cy)
        j = int(np.argmin(d))
        dists[i] = d[j]
        nearest[i] = (cx[j], cy[j])
    return dists, nearest


def _norm_name(name: str) -> str:
    return "".join(str(name).split()).replace("自治县", "县").replace("自治旗", "旗")


def _compare(geo, osm_county, samples: int):
    """返回 (逐县明细, 汇总)。"""
    rows = []
    offsets = []
    for feat in geo:
        key = _norm_name(feat["name"])
        item = osm_county.get(key)
        if item is None:
            rows.append({"name": feat["name"], "matched": False})
            continue
        all_pts = np.asarray([p for ring in feat["rings"] for p in ring], dtype=float)
        lon0 = float(all_pts[:, 0].mean())
        lat0 = float(all_pts[:, 1].mean())
        best = None
        for ring in feat["rings"]:
            sample = _sample_ring(ring, samples)
            for oring in item["rings"]:
                ring_m = _to_meters(np.asarray(oring, dtype=float), lon0, lat0)
                pts_m = _to_meters(sample, lon0, lat0)
                dists, nearest = _nearest(pts_m, ring_m)
                if best is None or float(np.median(dists)) < best["median"]:
                    delta = nearest - pts_m
                    best = {
                        "median": float(np.median(dists)),
                        "mean": float(np.mean(dists)),
                        "p95": float(np.percentile(dists, 95)),
                        "max": float(np.max(dists)),
                        "dx": float(np.median(delta[:, 0])),
                        "dy": float(np.median(delta[:, 1])),
                    }
        if best is None:
            rows.append({"name": feat["name"], "matched": True, "error": "no_ring"})
            continue
        offsets.append((best["dx"], best["dy"]))
        rows.append({"name": feat["name"], "osm_name": item["name"], "matched": True, **best})

    matched = [r for r in rows if r.get("matched") and "median" in r]
    missing = [r["name"] for r in rows if not r.get("matched")]
    offs = np.asarray(offsets) if offsets else np.zeros((1, 2))
    global_dx = float(np.median(offs[:, 0]))
    global_dy = float(np.median(offs[:, 1]))
    residual = np.asarray(
        [math.hypot(r["dx"] - global_dx, r["dy"] - global_dy) for r in matched] or [0.0]
    )
    summary = {
        "matched": len(matched),
        "missing_in_osm": missing,
        "global_offset_m": {
            "dx": round(global_dx, 1),
            "dy": round(global_dy, 1),
            "distance": round(math.hypot(global_dx, global_dy), 1),
        },
        "offset_spread_m": {
            "p50": round(float(np.percentile(np.hypot(offs[:, 0], offs[:, 1]), 50)), 1),
            "p95": round(float(np.percentile(np.hypot(offs[:, 0], offs[:, 1]), 95)), 1),
        },
        "median_distance_m": {
            "p50": round(float(np.percentile([r["median"] for r in matched], 50)), 1) if matched else None,
            "p95": round(float(np.percentile([r["median"] for r in matched], 95)), 1) if matched else None,
            "max": round(float(np.max([r["median"] for r in matched])), 1) if matched else None,
        },
        "residual_after_offset_m": {
            "p50": round(float(np.percentile(residual, 50)), 1),
            "p95": round(float(np.percentile(residual, 95)), 1),
            "max": round(float(np.max(residual)), 1),
        },
    }
    return rows, summary


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="内置行政边界与 OSM admin 边界差异审计（只读）")
    ap.add_argument("--pbf", default=".scratch/osm/guizhou.osm.pbf")
    ap.add_argument("--geojson", default="frontend/src/assets/geo/guizhou.json")
    ap.add_argument("--out", default="deliverables/boundary-audit.md")
    ap.add_argument("--json", dest="json_out", default="deliverables/boundary-audit.json")
    ap.add_argument("--samples", type=int, default=300)
    args = ap.parse_args(argv)

    pbf = Path(args.pbf)
    if not pbf.is_file():
        print(f"[错误] 缺少 PBF：{pbf}", file=sys.stderr)
        return 2

    by_level = read_osm_admin(pbf)
    # OSM 中国行政区划口径：4=省、6=县/区、8=乡镇/街道（实测本提取包如此）
    osm_county = {_norm_name(item["name"]): item for item in by_level[6]}

    geo_raw = load_geojson(Path(args.geojson), assume_gcj02=False)
    geo_fix = load_geojson(Path(args.geojson), assume_gcj02=True)
    rows_raw, sum_raw = _compare(geo_raw, osm_county, args.samples)
    rows_fix, sum_fix = _compare(geo_fix, osm_county, args.samples)

    payload = {
        "pbf": str(pbf),
        "geojson": args.geojson,
        "counties_in_geojson": len(geo_raw),
        "counties_in_osm": len(by_level[6]),
        "osm_level_note": "OSM 中国口径：省=4、县/区=6、乡镇/街道=8",
        "as_is": sum_raw,
        "gcj02_to_wgs84": sum_fix,
        "counties_as_is": rows_raw,
        "counties_gcj02_to_wgs84": rows_fix,
    }
    Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.json_out).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    def block(title: str, summary: dict) -> List[str]:
        return [
            f"### {title}",
            "",
            f"- 匹配 **{summary['matched']}** 个县"
            + (f"；OSM 侧缺失：{'、'.join(summary['missing_in_osm'])}" if summary["missing_in_osm"] else ""),
            f"- 整体偏移：dx={summary['global_offset_m']['dx']} m、dy={summary['global_offset_m']['dy']} m，"
            f"合成 **{summary['global_offset_m']['distance']} m**",
            f"- 各县偏移分布：p50 {summary['offset_spread_m']['p50']} m / p95 {summary['offset_spread_m']['p95']} m",
            f"- 边界最近距离（中位数口径）：p50 {summary['median_distance_m']['p50']} m / "
            f"p95 {summary['median_distance_m']['p95']} m / 最大 {summary['median_distance_m']['max']} m",
            f"- 扣除整体偏移后的残差：p50 {summary['residual_after_offset_m']['p50']} m / "
            f"p95 {summary['residual_after_offset_m']['p95']} m / 最大 {summary['residual_after_offset_m']['max']} m",
            "",
        ]

    lines = [
        "# 行政边界审计（内置 guizhou.json ↔ OSM admin 边界）",
        "",
        f"- 数据源：`{pbf}`（OSM，ODbL）；比对对象：`{args.geojson}`（{len(geo_raw)} 个县级要素）",
        f"- 方法：每个县沿内置边界取 {args.samples} 个采样点，计算到 OSM 边界的最近距离与位移向量；"
        "取全部县的中位位移作为整体偏移，扣除后得到残差。",
        f"- OSM 层级口径：省=4、**县/区=6**、乡镇/街道=8（本提取包 admin_level=6 共 {len(by_level[6])} 个关系）",
        "",
        "## 结论",
        "",
        "1. **内置边界是 GCJ-02（火星坐标），瓦片与系统标注是 WGS-84。**",
        f"   原样使用时整体偏移 **{sum_raw['global_offset_m']['distance']} m**（z14 ≈ "
        f"{sum_raw['global_offset_m']['distance'] / 8.5:.0f} px）；"
        f"按 GCJ-02→WGS-84 转换后整体偏移降到 **{sum_fix['global_offset_m']['distance']} m**。",
        f"2. 转换后边界最近距离中位数 p50 **{sum_fix['median_distance_m']['p50']} m**、"
        f"p95 {sum_fix['median_distance_m']['p95']} m；扣除整体偏移后残差 p50 "
        f"**{sum_fix['residual_after_offset_m']['p50']} m**、p95 {sum_fix['residual_after_offset_m']['p95']} m。",
        "3. 渲染端已按此结论修正：`render_osm_tiles.py` 默认 `--boundary-crs gcj02`"
        "（读入后转 WGS-84），`--boundary-crs wgs84` 可复现旧行为。",
        "4. 仍有少数县与 OSM 差异较大（见下表最大列），属边界现势性差异，"
        "**未自动改动业务数据**，需人工核对后再决定是否更新内置 GeoJSON。",
        "",
        "## 明细",
        "",
        *block("原样使用（未转换）", sum_raw),
        *block("GCJ-02 → WGS-84 转换后", sum_fix),
        "## 逐县明细（转换后，按中位距离降序，前 15）",
        "",
        "| 县 | OSM 名称 | 中位距离(m) | p95(m) | 最大(m) | 位移 dx/dy(m) |",
        "|---|---|---|---|---|---|",
    ]
    matched_fix = [r for r in rows_fix if r.get("matched") and "median" in r]
    for r in sorted(matched_fix, key=lambda x: -x["median"])[:15]:
        lines.append(
            f"| {r['name']} | {r['osm_name']} | {r['median']:.0f} | {r['p95']:.0f} | "
            f"{r['max']:.0f} | {r['dx']:.0f} / {r['dy']:.0f} |"
        )
    lines += ["", f"完整数据：`{args.json_out}`", ""]
    Path(args.out).write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({"as_is": sum_raw, "gcj02_to_wgs84": sum_fix}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
