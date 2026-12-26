#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""旧组织 → 新单位映射回填（B4）。

只读旧 ``organizations``（不改动旧表），按确定性规则生成 ``units`` 与
``unit_legacy_map`` 记录；默认 dry-run，仅输出计划，带 ``--apply`` 才写库。
幂等：已存在映射（``unit_legacy_map.legacy_organization_id`` 或
``units.legacy_organization_id``）的组织跳过；``unit_code`` 冲突不与既有单位
覆盖，记入 conflicts 供人工处理。

映射规则：
- ``unit_code``：优先旧组织 ``code``；为空时回退 ``LEGACY_<id>``；
- ``name``：旧组织 ``name``（缺失回退 ``组织<id>``）；
- ``unit_type``：无上级（``parent_id`` 为空）→ ``center``，否则 ``grassroots``；
- ``status``：旧组织 ``is_active`` 为假 → ``inactive``，否则 ``active``；
- 层级：先插单位，再按父子关系补 ``parent_id``；父组织未映射记警告。

用法：
    python backend/scripts/backfill_units_from_orgs.py --db backend/data/app.db
    python backend/scripts/backfill_units_from_orgs.py --db app.db --apply --json-out plan.json
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

REQUIRED_TABLES = ("organizations", "units", "unit_legacy_map")


def _resolve_db_path(raw: str) -> str:
    path = (raw or "").strip()
    if path.startswith("sqlite:///"):
        path = path[len("sqlite:///"):]
    return path


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _load_orgs(conn: sqlite3.Connection) -> list[dict]:
    cols = _columns(conn, "organizations")
    select_cols = ["id"]
    select_cols.append("name" if "name" in cols else "NULL AS name")
    select_cols.append("code" if "code" in cols else "NULL AS code")
    select_cols.append("parent_id" if "parent_id" in cols else "NULL AS parent_id")
    select_cols.append("is_active" if "is_active" in cols else "1 AS is_active")
    rows = conn.execute(
        "SELECT " + ", ".join(select_cols) + " FROM organizations ORDER BY id"
    ).fetchall()
    return [
        {
            "id": int(row[0]),
            "name": row[1],
            "code": row[2],
            "parent_id": row[3],
            "is_active": row[4],
        }
        for row in rows
    ]


def _load_existing(conn: sqlite3.Connection) -> dict:
    units_by_legacy: dict[int, int] = {}
    for row in conn.execute(
        "SELECT id, legacy_organization_id FROM units WHERE legacy_organization_id IS NOT NULL"
    ).fetchall():
        units_by_legacy[int(row[1])] = int(row[0])
    map_legacy: set[int] = set()
    for legacy_id, unit_id in conn.execute(
        "SELECT legacy_organization_id, unit_id FROM unit_legacy_map"
    ).fetchall():
        map_legacy.add(int(legacy_id))
        # 仅映射行已存在（units.legacy_organization_id 为空）时也要能补子组织 parent_id
        units_by_legacy.setdefault(int(legacy_id), int(unit_id))
    codes = {
        str(row[0])
        for row in conn.execute("SELECT unit_code FROM units").fetchall()
        if row[0] is not None
    }
    return {"units_by_legacy": units_by_legacy, "codes": codes, "map_legacy": map_legacy}


def build_plan(conn: sqlite3.Connection) -> dict:
    """只读计算回填计划（幂等/冲突/孤儿父级均显式列出）。"""
    existing = _load_existing(conn)
    known_legacy = set(existing["units_by_legacy"]) | existing["map_legacy"]
    taken_codes = set(existing["codes"])
    planned_codes: set[str] = set()

    plan_units: list[dict] = []
    skipped: list[int] = []
    conflicts: list[dict] = []
    warnings: list[dict] = []

    orgs = _load_orgs(conn)
    org_ids = {org["id"] for org in orgs}
    for org in orgs:
        if org["id"] in known_legacy:
            skipped.append(org["id"])
            continue
        code = (org["code"] or "").strip() if isinstance(org["code"], str) else ""
        unit_code = code or f"LEGACY_{org['id']}"
        if unit_code in taken_codes or unit_code in planned_codes:
            conflicts.append(
                {"legacy_organization_id": org["id"], "unit_code": unit_code,
                 "reason": "unit_code_taken"}
            )
            continue
        name = (org["name"] or "").strip() if isinstance(org["name"], str) else ""
        active_flag = org["is_active"]
        status = "inactive" if active_flag in (0, False, "0") else "active"
        parent_id = org["parent_id"]
        if parent_id is not None and parent_id not in org_ids:
            warnings.append(
                {"legacy_organization_id": org["id"], "parent_id": parent_id,
                 "reason": "parent_not_found"}
            )
        plan_units.append(
            {
                "legacy_organization_id": org["id"],
                "unit_code": unit_code,
                "name": name or f"组织{org['id']}",
                "unit_type": "center" if parent_id is None else "grassroots",
                "parent_legacy_organization_id": parent_id,
                "status": status,
            }
        )
        planned_codes.add(unit_code)

    return {
        "units": plan_units,
        "skipped": skipped,
        "conflicts": conflicts,
        "warnings": warnings,
        "counts": {
            "org_total": len(orgs),
            "to_create": len(plan_units),
            "skipped_existing": len(skipped),
            "conflicts": len(conflicts),
            "warnings": len(warnings),
        },
    }


def apply_plan(conn: sqlite3.Connection, plan: dict) -> dict:
    """在单事务内落地计划（插入 units → 回填 parent_id → 插入 unit_legacy_map）。"""
    existing = _load_existing(conn)
    id_by_legacy: dict[int, int] = dict(existing["units_by_legacy"])
    created_units = 0
    linked_parents = 0

    new_ids: dict[int, int] = {}
    with conn:
        for unit in plan["units"]:
            cur = conn.execute(
                "INSERT INTO units (unit_code, name, unit_type, parent_id, status, "
                "legacy_organization_id, created_at, updated_at, sync_version) "
                "VALUES (?, ?, ?, NULL, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 1)",
                (
                    unit["unit_code"],
                    unit["name"],
                    unit["unit_type"],
                    unit["status"],
                    unit["legacy_organization_id"],
                ),
            )
            new_id = int(cur.lastrowid)
            new_ids[unit["legacy_organization_id"]] = new_id
            id_by_legacy[unit["legacy_organization_id"]] = new_id
            created_units += 1

        for unit in plan["units"]:
            parent_legacy = unit["parent_legacy_organization_id"]
            parent_unit_id = id_by_legacy.get(parent_legacy) if parent_legacy is not None else None
            if parent_unit_id is None:
                continue
            conn.execute(
                "UPDATE units SET parent_id = ? WHERE id = ?",
                (parent_unit_id, new_ids[unit["legacy_organization_id"]]),
            )
            linked_parents += 1

        for unit in plan["units"]:
            conn.execute(
                "INSERT INTO unit_legacy_map (unit_id, legacy_organization_id, "
                "legacy_org_name, created_at, updated_at, sync_version) "
                "VALUES (?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 1)",
                (
                    id_by_legacy[unit["legacy_organization_id"]],
                    unit["legacy_organization_id"],
                    unit["name"],
                ),
            )

    return {"created_units": created_units, "linked_parents": linked_parents,
            "created_maps": created_units}


def run(db_path: str, apply: bool = False) -> dict:
    """打开 sqlite 库并执行计划/落地；库文件或表缺失抛 ValueError。"""
    path = Path(_resolve_db_path(db_path))
    if not path.is_file():
        raise ValueError(f"数据库文件不存在: {path}")
    conn = sqlite3.connect(str(path))
    try:
        missing = [t for t in REQUIRED_TABLES if not _table_exists(conn, t)]
        if missing:
            raise ValueError("缺少数据表（请先执行迁移）: " + ", ".join(missing))
        plan = build_plan(conn)
        summary = {"dry_run": not apply, "counts": dict(plan["counts"]),
                   "conflicts": plan["conflicts"], "warnings": plan["warnings"]}
        if apply:
            summary["applied"] = apply_plan(conn, plan)
        else:
            summary["planned_units"] = [
                {k: u[k] for k in ("legacy_organization_id", "unit_code", "unit_type")}
                for u in plan["units"]
            ]
        return summary
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="旧组织 → 新单位映射回填（默认 dry-run）")
    parser.add_argument("--db", default=os.environ.get("DATABASE_URL", ""), help="sqlite 数据库路径")
    parser.add_argument("--apply", action="store_true", help="实际写库（缺省仅演练）")
    parser.add_argument("--json-out", default="", help="将结果摘要写入 JSON 文件")
    args = parser.parse_args(argv)
    try:
        summary = run(args.db, apply=args.apply)
    except (ValueError, sqlite3.Error) as exc:
        print(f"[backfill-units] 失败: {exc}", file=sys.stderr)
        return 2
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI 入口
    raise SystemExit(main())
