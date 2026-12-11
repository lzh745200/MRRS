#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把库中已有的帮扶村/学校坐标从 GCJ-02 批量转换为 WGS-84（**默认 dry-run，不写库**）。

为什么需要
----------
`frontend/src/assets/geo/guizhou.json` 在 2026-12-11 之前是 GCJ-02（火星坐标），
`MapPicker` 是在这张 ECharts 地图上取点的，因此**历史上通过地图选取保存的坐标都是 GCJ-02**。
GeoJSON 转成 WGS-84 之后，这些旧坐标在矢量视图与瓦片视图上都会偏移约 200~500 m。

本脚本把 `supported_villages` / `schools` 的经纬度按 GCJ-02 → WGS-84 迭代反算。
**只在你确认这些坐标来源于旧地图取点时执行**；手工录入或来自 WGS-84 数据源的坐标不要转换。

用法
----
    # 先看影响范围（不写库）
    python scripts/convert_marker_coords_gcj02.py --dry-run

    # 确认后执行，并先备份将被修改的行
    python scripts/convert_marker_coords_gcj02.py --apply --backup deliverables/marker-coords-backup.json

退出码：0 成功；2 参数/环境错误。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

_GCJ_A = 6378245.0
_GCJ_EE = 0.00669342162296594323
EARTH_LAT_M = 110540.0
EARTH_LON_M = 111320.0


def _transform_lat(x: float, y: float) -> float:
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * math.pi) + 320.0 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lon(x: float, y: float) -> float:
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    return ret


def gcj02_to_wgs84(lon: float, lat: float) -> tuple[float, float]:
    """GCJ-02 → WGS-84（迭代收敛，误差 < 0.5 m）。"""
    wlon, wlat = lon, lat
    for _ in range(6):
        dlat = _transform_lat(wlon - 105.0, wlat - 35.0)
        dlon = _transform_lon(wlon - 105.0, wlat - 35.0)
        radlat = math.radians(wlat)
        magic = 1.0 - _GCJ_EE * math.sin(radlat) ** 2
        sqrtmagic = math.sqrt(magic)
        dlat = (dlat * 180.0) / ((_GCJ_A * (1.0 - _GCJ_EE)) / (magic * sqrtmagic) * math.pi)
        dlon = (dlon * 180.0) / (_GCJ_A / sqrtmagic * math.cos(radlat) * math.pi)
        wlon = lon - dlon
        wlat = lat - dlat
    return wlon, wlat


def _shift_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    return math.hypot(
        (lon2 - lon1) * EARTH_LON_M * math.cos(math.radians(lat1)),
        (lat2 - lat1) * EARTH_LAT_M,
    )


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="帮扶村/学校坐标 GCJ-02 → WGS-84 批量转换")
    ap.add_argument("--apply", action="store_true", help="真正写库（默认只做 dry-run）")
    ap.add_argument("--dry-run", action="store_true", help="只统计不写库（默认行为）")
    ap.add_argument("--backup", default=None, help="写库前把将被修改的行导出到该 JSON 路径")
    ap.add_argument("--limit", type=int, default=0, help="最多处理多少行（0=不限）")
    args = ap.parse_args(argv)

    try:
        from app.core.database import SessionLocal
        from app.models.school import School
        from app.models.supported_village import SupportedVillage
    except Exception as exc:  # noqa: BLE001
        print(f"[错误] 无法加载后端模型：{exc}", file=sys.stderr)
        return 2

    session = SessionLocal()
    backup: dict = {}
    stats = {"villages": {"rows": 0, "with_coords": 0, "converted": 0, "max_shift_m": 0.0},
             "schools": {"rows": 0, "with_coords": 0, "converted": 0, "max_shift_m": 0.0}}
    try:
        for key, model in (("villages", SupportedVillage), ("schools", School)):
            rows = session.query(model).all()
            if args.limit:
                rows = rows[: args.limit]
            stats[key]["rows"] = len(rows)
            changed = []
            for row in rows:
                lat, lng = row.latitude, row.longitude
                if lat is None or lng is None:
                    continue
                stats[key]["with_coords"] += 1
                try:
                    lat_f, lng_f = float(lat), float(lng)
                except (TypeError, ValueError):
                    continue
                if not (math.isfinite(lat_f) and math.isfinite(lng_f)):
                    continue
                new_lng, new_lat = gcj02_to_wgs84(lng_f, lat_f)
                shift = _shift_m(lng_f, lat_f, new_lng, new_lat)
                stats[key]["max_shift_m"] = max(stats[key]["max_shift_m"], shift)
                changed.append((row, lat_f, lng_f, new_lat, new_lng))
            stats[key]["converted"] = len(changed)
            backup[key] = [
                {"id": row.id, "latitude": lat_f, "longitude": lng_f}
                for row, lat_f, lng_f, _nlat, _nlng in changed
            ]
            if args.apply:
                for row, _lat_f, _lng_f, new_lat, new_lng in changed:
                    row.latitude = new_lat
                    row.longitude = new_lng
        if args.apply:
            if args.backup:
                path = Path(args.backup)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(backup, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                print(f"[备份] 已写入 {path}")
            session.commit()
            print("[已写库] 坐标已转换为 WGS-84")
        else:
            session.rollback()
            print("[dry-run] 未写库；确认无误后加 --apply 执行")
    finally:
        session.close()

    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
