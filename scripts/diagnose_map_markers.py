#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""地图标记诊断：逐条检查帮扶村/学校是否会显示、坐标是否可靠、是否互相重叠。

只读，不写库。用于排查"某个村在地图上看不到 / 位置不对 / 标记叠在一起"。

用法
----
    python scripts/diagnose_map_markers.py                 # 全量
    python scripts/diagnose_map_markers.py --keyword 新龙村   # 只看关键词
    python scripts/diagnose_map_markers.py --json out.json  # 同时导出 JSON

退出码：0 正常；2 环境/参数错误。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

EARTH_LAT_M = 110540.0
EARTH_LON_M = 111320.0
OVERLAP_METERS = 45.0


def _dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    mid = math.radians((a[1] + b[1]) / 2.0)
    return math.hypot((a[0] - b[0]) * EARTH_LON_M * math.cos(mid), (a[1] - b[1]) * EARTH_LAT_M)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="地图标记显示/坐标/重叠诊断（只读）")
    ap.add_argument("--keyword", default=None, help="只检查名称/县/乡镇包含该关键词的记录")
    ap.add_argument("--json", dest="json_out", default=None, help="导出 JSON 路径")
    ap.add_argument("--limit", type=int, default=0, help="最多输出多少条明细（0=全部）")
    args = ap.parse_args(argv)

    try:
        from app.api.v1.map import _resolve_coords
        from app.core.database import SessionLocal
        from app.models.school import School
        from app.models.supported_village import SupportedVillage
    except Exception as exc:  # noqa: BLE001
        print(f"[错误] 无法加载后端模块：{exc}", file=sys.stderr)
        return 2

    session = SessionLocal()
    try:
        villages = session.query(SupportedVillage).all()
        schools = session.query(School).all()
    finally:
        session.close()

    rows = []
    for kind, records in (("village", villages), ("school", schools)):
        for r in records:
            name = getattr(r, "village_name", None) or getattr(r, "name", "")
            county = getattr(r, "county", None) or getattr(r, "district", None)
            township = getattr(r, "township", None)
            city = getattr(r, "city", None)
            if args.keyword and args.keyword not in f"{name}{county}{township}{city}":
                continue
            lng, lat, estimated, source = _resolve_coords(
                getattr(r, "latitude", None),
                getattr(r, "longitude", None),
                county,
                r.id,
                name,
                township=township,
                city=city,
            )
            issues = []
            if not getattr(r, "is_active", True):
                issues.append("已停用(is_active=false)，接口不返回")
            if getattr(r, "organization_id", None) is None:
                issues.append("organization_id 为空：非超管账号因数据域过滤看不到")
            if source == "fallback":
                issues.append("县/乡镇/市州都匹配不到，按兜底坐标估算（位置不可信）")
            if estimated:
                issues.append(f"坐标为估算（来源={source}）")
            rows.append(
                {
                    "type": kind,
                    "id": r.id,
                    "name": name,
                    "county": county,
                    "city": city,
                    "township": township,
                    "organization_id": getattr(r, "organization_id", None),
                    "is_active": bool(getattr(r, "is_active", True)),
                    "lng": round(float(lng), 6),
                    "lat": round(float(lat), 6),
                    "isEstimated": bool(estimated),
                    "coordinateSource": source,
                    "issues": issues,
                }
            )

    # 重叠检测（同坐标或极近）
    for i, a in enumerate(rows):
        for b in rows[i + 1 :]:
            if a["type"] != b["type"]:
                continue
            if _dist((a["lng"], a["lat"]), (b["lng"], b["lat"])) <= OVERLAP_METERS:
                a["issues"].append(f"与 {b['name']}(id={b['id']}) 坐标重叠")
                b["issues"].append(f"与 {a['name']}(id={a['id']}) 坐标重叠")

    summary = {
        "villages": sum(1 for r in rows if r["type"] == "village"),
        "schools": sum(1 for r in rows if r["type"] == "school"),
        "inactive": sum(1 for r in rows if not r["is_active"]),
        "no_org": sum(1 for r in rows if r["organization_id"] is None),
        "estimated": sum(1 for r in rows if r["isEstimated"]),
        "fallback": sum(1 for r in rows if r["coordinateSource"] == "fallback"),
        "overlapping": sum(1 for r in rows if any("重叠" in x for x in r["issues"])),
    }

    print("== 汇总 ==")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("\n== 明细 ==")
    shown = rows if not args.limit else rows[: args.limit]
    for r in shown:
        flag = "；".join(r["issues"]) if r["issues"] else "正常"
        print(
            f"[{r['type']}] id={r['id']} {r['name']}（{r['county'] or '-'}/{r['township'] or '-'}）"
            f" → ({r['lng']}, {r['lat']}) 来源={r['coordinateSource']} | {flag}"
        )

    if args.json_out:
        Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_out).write_text(
            json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"\n[导出] {args.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
