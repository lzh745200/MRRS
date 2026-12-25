# -*- coding: utf-8 -*-
"""只读报告：当前已激活授权矩阵的单位清单与写守卫 enforce 预计影响范围。

评审 #13 要求：进入 enforce 前用**只读脚本**生成「当前激活矩阵单位清单 + 预计
影响范围」。本脚本**只读打开 SQLite**（``file:...?mode=ro``，不写库、不改任何
状态、不建表、不写审计），可安全地在生产现场运行。

判定口径与 ``app/services/effective_grant_service.get_grant_matrix_for_org``
一致：单位自身及其上级链（遇 ``inherit_from_parent=0`` 截断、带环检测）的
``org_grants`` 合并（深者优先），``active = 有合并授权 或 grant_version>0``；
被超管停用（``system_configs`` 的 ``org_grant_suspended:<id>`` = ``1``）的单位
一律视为未激活（写守卫回落 legacy，不拦截）。

用法：
    python scripts/report_grant_matrix_scope.py --db path/to/rural_revitalization.db
    python scripts/report_grant_matrix_scope.py --db ... --json

退出码：0 = 成功（无论是否有激活单位）；2 = 参数/数据库错误。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

SUSPENDED_PREFIX = "org_grant_suspended:"
VALID_LEVELS = ("view", "edit", "none")


def _connect_ro(db_path: str) -> sqlite3.Connection:
    """以只读模式打开 SQLite（绝不写库）。

    用 ``Path.as_uri()`` 生成 URI：路径含空格 / ``#`` / 中文时可正确转义；
    手工拼 ``file:<path>?mode=ro`` 会在 ``#`` 处截断而打开错误路径。
    """
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def _load(conn: sqlite3.Connection):
    conn.row_factory = sqlite3.Row
    orgs = {
        int(r["id"]): dict(r)
        for r in conn.execute(
            "SELECT id, code, name, parent_id, grant_version, grant_source, "
            "inherit_from_parent FROM organizations"
        ).fetchall()
    }
    grants: dict[int, dict[str, str]] = {}
    for row in conn.execute(
        "SELECT organization_id, module_key, level FROM org_grants"
    ).fetchall():
        if row["level"] in VALID_LEVELS:
            grants.setdefault(int(row["organization_id"]), {})[row["module_key"]] = row["level"]
    suspended = {
        int(str(r["key"])[len(SUSPENDED_PREFIX):])
        for r in conn.execute(
            "SELECT key, value FROM system_configs WHERE key LIKE ? AND value = '1'",
            (SUSPENDED_PREFIX + "%",),
        ).fetchall()
        if str(r["key"])[len(SUSPENDED_PREFIX):].isdigit()
    }
    users: dict[int, int] = {}
    try:
        for row in conn.execute(
            "SELECT organization_id, COUNT(*) AS n FROM users "
            "WHERE is_active = 1 AND NOT (is_superuser = 1 OR role = 'super_admin') "
            "GROUP BY organization_id"
        ).fetchall():
            if row["organization_id"] is not None:
                users[int(row["organization_id"])] = int(row["n"])
    except sqlite3.OperationalError:
        # 极老库 / 测试替身库缺 users 列：用户计数按 0，不影响单位清单
        users = {}
    return orgs, grants, suspended, users


def _effective_levels(org_id: int, orgs: dict, grants: dict) -> dict[str, str]:
    """按 effective_grant_service 同口径合并：自身→上级，深者优先，遇截断停止。"""
    chain: list[int] = []
    visited: set[int] = set()
    current: int | None = org_id
    while current is not None and current in orgs and current not in visited:
        visited.add(current)
        chain.append(current)
        org = orgs[current]
        if not org.get("inherit_from_parent"):
            break
        parent = org.get("parent_id")
        current = int(parent) if parent else None
    merged: dict[str, str] = {}
    for node_id in reversed(chain):  # 根 → 叶，叶覆盖
        merged.update(grants.get(node_id, {}))
    return merged


def build_report(db_path: str) -> dict:
    conn = _connect_ro(db_path)
    try:
        orgs, grants, suspended, users = _load(conn)
    finally:
        conn.close()

    active: list[dict] = []
    for org_id, org in sorted(orgs.items()):
        levels = _effective_levels(org_id, orgs, grants)
        version = int(org.get("grant_version") or 0)
        if org_id in suspended:
            continue
        if not levels and not version:
            continue  # 未下发授权 → legacy
        edit_mods = sorted(k for k, v in levels.items() if v == "edit")
        view_mods = sorted(k for k, v in levels.items() if v == "view")
        none_mods = sorted(k for k, v in levels.items() if v == "none")
        active.append(
            {
                "org_id": org_id,
                "code": org.get("code") or "",
                "name": org.get("name") or "",
                "grant_version": version,
                "grant_source": org.get("grant_source") or "",
                "modules": {
                    "edit": edit_mods,
                    "view": view_mods,
                    "none": none_mods,
                    "total": len(levels),
                },
                "active_non_admin_users": users.get(org_id, 0),
                "enforce_would_block_modules": sorted(view_mods + none_mods),
            }
        )

    return {
        "db": str(Path(db_path)),
        "read_only": True,
        "active_org_count": len(active),
        "suspended_org_count": len(suspended),
        "active_orgs": active,
    }


def _print_text(report: dict) -> None:
    print("=== 单位授权矩阵生效范围（只读报告） ===")
    print("数据库: %s" % report["db"])
    print("激活矩阵单位数: %d（其中超管停用: %d）" % (
        report["active_org_count"], report["suspended_org_count"]
    ))
    if not report["active_orgs"]:
        print("当前没有已激活授权矩阵的单位：写守卫（GRANT_GUARD_MODE）对任何单位都按 legacy 放行。")
        return
    print("")
    print("%-8s %-12s %-20s %-6s %-8s %-8s %s" % (
        "ORG_ID", "CODE", "NAME", "VER", "USERS", "EDIT_N", "写守卫 enforce 将拦截的模块（view/none）"
    ))
    for item in report["active_orgs"]:
        mods = item["modules"]
        print("%-8d %-12s %-20s %-6d %-8d %-8d %s" % (
            item["org_id"],
            item["code"][:12],
            (item["name"] or "")[:20],
            item["grant_version"],
            item["active_non_admin_users"],
            len(mods["edit"]),
            ",".join(item["enforce_would_block_modules"]) or "-",
        ))
    print("")
    print("说明：enforce 后，上表单位内**非超管**用户对 view 模块与**矩阵未声明的模块**")
    print("      （默认按 none 裁决）的写接口将返回 403；仅 edit 模块放行。")
    print("      建议先用 GRANT_GUARD_MODE=shadow 观察 would_block 指标再切换。")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读生成授权矩阵单位清单与 enforce 影响范围")
    parser.add_argument("--db", help="SQLite 业务库路径（默认读取应用配置）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    db_path = args.db
    if not db_path:
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
            from app.utils.paths import get_database_path

            db_path = str(get_database_path())
        except Exception as exc:  # noqa: BLE001 - CLI 兜底：提示用户显式传 --db
            print("无法解析默认数据库路径，请使用 --db 指定: %s" % exc, file=sys.stderr)
            return 2
    if not Path(db_path).is_file():
        print("数据库文件不存在: %s" % db_path, file=sys.stderr)
        return 2
    try:
        report = build_report(db_path)
    except sqlite3.Error as exc:
        print("读取数据库失败（只读打开）: %s" % exc, file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_text(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
