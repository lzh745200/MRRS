# -*- coding: utf-8 -*-
"""把存量权限码中的旧写法迁移为规范码（3.2 权限双通道收敛）。

## 背景

历史数据里有四种写法并存：

- 单数前缀：``village:read`` / ``fund:write``（旧 `PermissionTreePanel` 写出）
- legacy 粗粒度：``village:manage`` / ``data:view``（`PERMISSION_OPTIONS` 17 条）
- 规范页面/模块码：``villages:read`` / ``users-orgs:write``
- 无法识别的脏数据：保持原样并进入报告

本脚本只处理**能匹配目录**的码（`catalog.normalize` / `catalog.expand` 可解析），
其余原样保留并列出，绝不猜测性改写。

## 涉及存储

| 表.列 | 形态 |
|---|---|
| ``users.permissions`` | 逗号分隔字符串 |
| ``users.allowed_permissions`` | JSON 数组字符串 |
| ``rbac_user_permissions.permission`` | 每行一个码 |
| ``rbac_role_permissions.permission`` | 每行一个码 |

## 安全约定（R5）

- 默认 dry-run，不写库；
- ``--apply`` 必须同时给 ``--backup <json>``，写库前先落盘被修改/删除的原始行；
- 只改能匹配的码；重复运行幂等。

用法::

    python scripts/migrate_legacy_permissions.py --dry-run
    python scripts/migrate_legacy_permissions.py --apply --backup deliverables/legacy-perms-backup.json
    python scripts/migrate_legacy_permissions.py --db-url sqlite:///tmp/test.db --dry-run
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def canonical_codes(raw: str, catalog) -> tuple[List[str], bool]:
    """把一个码转成规范码列表；返回 (codes, matched)。"""
    code = (raw or "").strip()
    if not code:
        return [], True
    normalized = catalog.normalize(code)
    if normalized != code and catalog.is_known(normalized):
        return [normalized], True
    if code in catalog.legacy_alias:
        expanded = sorted(catalog.expand([code]))
        return (expanded, True) if expanded else ([code], False)
    if catalog.is_known(code):
        return [code], True
    return [code], False


def _dedupe(items: List[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def migrate_code_list(codes: List[str], catalog) -> Dict[str, Any]:
    """转换一组码（按出现顺序去重），返回结果与统计。"""
    out: List[str] = []
    unmatched: List[str] = []
    for code in codes:
        converted, matched = canonical_codes(code, catalog)
        if not matched:
            unmatched.append(code)
        out.extend(converted)
    out = _dedupe(out)
    before = _dedupe([c for c in codes if c])
    return {
        "before": before,
        "after": out,
        "changed": out != before,
        "unmatched": _dedupe(unmatched),
    }


def _split_csv(raw: Optional[str]) -> List[str]:
    return [part.strip() for part in str(raw or "").split(",") if part.strip()]


def _split_json(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [item.strip() for item in parsed if isinstance(item, str) and item.strip()]


def build_plan(conn, catalog) -> Dict[str, Any]:
    """只读扫描四类存储，生成变更计划（不写库）。"""
    from sqlalchemy import inspect, text

    tables = set(inspect(conn).get_table_names())
    plan: Dict[str, Any] = {
        "users_permissions": [],      # CSV 行
        "users_allowed": [],          # JSON 数组行
        "rbac_user_permissions": [],  # 单码行
        "rbac_role_permissions": [],  # 单码行
        "unmatched": [],
    }

    if "users" in tables:
        rows = conn.execute(text(
            "SELECT id, username, permissions, allowed_permissions FROM users"
        )).mappings().all()
        for row in rows:
            for key, column, splitter, joiner in (
                ("users_permissions", "permissions", _split_csv,
                 lambda codes: ",".join(codes)),
                ("users_allowed", "allowed_permissions", _split_json,
                 lambda codes: json.dumps(codes, ensure_ascii=False)),
            ):
                before = splitter(row[column])
                if not before:
                    continue
                result = migrate_code_list(before, catalog)
                plan["unmatched"].extend(result["unmatched"])
                if result["changed"]:
                    plan[key].append({
                        "id": row["id"],
                        "username": row["username"],
                        "before_value": row[column],
                        "after_value": joiner(result["after"]),
                        "before": result["before"],
                        "after": result["after"],
                    })

    for table, id_column in (("rbac_user_permissions", "user_id"),
                             ("rbac_role_permissions", "role_id")):
        if table not in tables:
            continue
        rows = conn.execute(text(
            f"SELECT id, {id_column} AS owner_id, permission FROM {table} ORDER BY id"
        )).mappings().all()
        existing = {(row["owner_id"], row["permission"]) for row in rows}
        for row in rows:
            code = str(row["permission"] or "").strip()
            converted, matched = canonical_codes(code, catalog)
            if not matched:
                plan["unmatched"].append(code)
                continue
            if converted == [code]:
                continue
            new_codes = [c for c in converted if (row["owner_id"], c) not in existing]
            item = {
                "id": row["id"],
                "owner_id": row["owner_id"],
                "before": code,
                # 若规范码已存在，则该旧行直接删除（避免重复）
                "action": "update" if new_codes else "delete",
                "after_codes": new_codes,
                "after": new_codes[0] if new_codes else None,
            }
            plan[table].append(item)
            for code_new in new_codes:
                existing.add((row["owner_id"], code_new))

    plan["unmatched"] = _dedupe(plan["unmatched"])
    plan["summary"] = {
        "users_permissions": len(plan["users_permissions"]),
        "users_allowed": len(plan["users_allowed"]),
        "rbac_user_permissions": len(plan["rbac_user_permissions"]),
        "rbac_role_permissions": len(plan["rbac_role_permissions"]),
        "unmatched": len(plan["unmatched"]),
    }
    plan["total_rows"] = sum(plan["summary"][k] for k in (
        "users_permissions", "users_allowed", "rbac_user_permissions",
        "rbac_role_permissions",
    ))
    return plan


def apply_plan(conn, plan: Dict[str, Any]) -> None:
    """按计划写库（调用方负责事务与备份）。"""
    from sqlalchemy import text

    for item in plan["users_permissions"]:
        conn.execute(text("UPDATE users SET permissions = :value WHERE id = :id"),
                     {"value": item["after_value"], "id": item["id"]})
    for item in plan["users_allowed"]:
        conn.execute(text("UPDATE users SET allowed_permissions = :value WHERE id = :id"),
                     {"value": item["after_value"], "id": item["id"]})
    for table, id_column in (("rbac_user_permissions", "user_id"),
                             ("rbac_role_permissions", "role_id")):
        for item in plan[table]:
            if item["action"] == "delete":
                conn.execute(text(f"DELETE FROM {table} WHERE id = :id"), {"id": item["id"]})
                continue
            conn.execute(
                text(f"UPDATE {table} SET permission = :perm WHERE id = :id"),
                {"perm": item["after"], "id": item["id"]},
            )
            for extra in item["after_codes"][1:]:
                conn.execute(
                    text(
                        f"INSERT INTO {table} (id, {id_column}, permission) "
                        "VALUES (:id, :owner, :perm)"
                    ),
                    {"id": str(uuid.uuid4()), "owner": item["owner_id"], "perm": extra},
                )


def _make_engine(db_url: Optional[str]):
    from sqlalchemy import create_engine

    if db_url:
        return create_engine(db_url)
    from app.core.database import engine as app_engine  # type: ignore

    return app_engine


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="存量权限码 → 规范码迁移（默认 dry-run）")
    parser.add_argument("--apply", action="store_true", help="真正写库（需同时给 --backup）")
    parser.add_argument("--dry-run", action="store_true", help="只统计不写库（默认）")
    parser.add_argument("--backup", default=None, help="写库前的备份 JSON 路径（--apply 必填）")
    parser.add_argument("--db-url", default=None, help="可选数据库 URL（默认应用配置）")
    parser.add_argument("--json", action="store_true", help="JSON 输出计划")
    args = parser.parse_args(argv)

    if args.apply and not args.backup:
        print("[错误] --apply 必须同时提供 --backup <json>（先备份再写库）", file=sys.stderr)
        return 2

    from app.core.permission_catalog import get_catalog

    catalog = get_catalog()
    engine = _make_engine(args.db_url)
    with engine.connect() as conn:
        plan = build_plan(conn, catalog)

    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2, default=str))
    else:
        print("迁移计划：" + json.dumps(plan["summary"], ensure_ascii=False))
        for key in ("users_permissions", "users_allowed"):
            for item in plan[key]:
                print(f"  users[{item['username']}] {key}: {item['before']} -> {item['after']}")
        for table in ("rbac_user_permissions", "rbac_role_permissions"):
            for item in plan[table]:
                print(f"  {table}[{item['owner_id']}] {item['before']} -> "
                      f"{item['after_codes'] if item['action'] == 'update' else '(DELETE 重复)'}")
        if plan["unmatched"]:
            print("未匹配（保持原样）: " + ", ".join(plan["unmatched"]))

    if not args.apply:
        if not args.json:
            print("[dry-run] 未写库；确认后加 --apply --backup <json> 执行")
        return 0

    backup_path = Path(args.backup)
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    backup = {
        "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "plan": plan,
    }
    backup_path.write_text(json.dumps(backup, ensure_ascii=False, indent=2, default=str) + "\n",
                           encoding="utf-8")
    print(f"[备份] 已写入 {backup_path}")
    with engine.begin() as conn:
        apply_plan(conn, plan)
    engine.dispose()
    print("[已写库] 权限码已迁移为规范码")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
