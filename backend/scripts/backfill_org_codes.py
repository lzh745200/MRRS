#!/usr/bin/env python
"""受控补齐组织空码：仅按人工确认的映射逐条校验，成功后才写库并写审计。

输入 JSON 为组织 ID 到行政区划代码的映射对象，也支持
``{"items": [{"organization_id": 1, "code": "522701"}]}``。
全部条目先校验（真实区划码、父子一致、ID/代码不重复、组织仍为空码）；
任何一条不合法即整批拒绝，不产生部分写入。不修改已有非空编码，不生成 ORG- 占位码。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Sequence

_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from app.services.organization_code_service import OrganizationCodeService  # noqa: E402


class MappingError(ValueError):
    """映射文件或映射校验不通过（拒绝整批，不触碰数据库）。"""


@dataclass(frozen=True)
class PlanItem:
    organization_id: int
    organization_name: str
    code: str
    old_code: Optional[str]


def default_database_path() -> Path:
    raw_url = os.environ.get("DATABASE_URL", "")
    if raw_url.startswith("sqlite:///"):
        return Path(raw_url[len("sqlite:///"):])
    return _BACKEND_DIR / "data" / "rural_revitalization.db"


def normalize_mapping(payload: Any) -> list[tuple[int, str]]:
    """把两种受支持的 JSON 形态归一为按输入顺序的 (organization_id, code)。"""
    if isinstance(payload, dict) and "items" in payload:
        payload = payload.get("items")
    if isinstance(payload, dict):
        rows = [{"organization_id": key, "code": value} for key, value in payload.items()]
    elif isinstance(payload, list):
        rows = payload
    else:
        raise MappingError("映射必须是对象或数组")

    result: list[tuple[int, str]] = []
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise MappingError(f"第 {index} 项不是对象")
        org_id = row.get("organization_id")
        if isinstance(org_id, str) and org_id.strip().isdigit():
            org_id = int(org_id.strip())
        org_code = row.get("code")
        if not isinstance(org_id, int) or isinstance(org_id, bool) or org_id <= 0:
            raise MappingError(f"第 {index} 项 organization_id 必须是正整数")
        if not isinstance(org_code, str) or not org_code.strip():
            raise MappingError(f"第 {index} 项 code 必须是非空字符串")
        if org_code != org_code.strip():
            raise MappingError(f"第 {index} 项 code 不允许首尾空白")
        result.append((org_id, org_code))
    if not result:
        raise MappingError("映射不能为空")
    return result


def _as_text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _is_empty_code(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def validate_mapping(connection: sqlite3.Connection, mapping: Sequence[tuple[int, str]]) -> list[PlanItem]:
    """读取当前组织并在无写入事务中校验所有目标；任一条失败即抛 MappingError。"""
    rows = connection.execute(
        "SELECT id, name, code, parent_id FROM organizations ORDER BY id"
    ).fetchall()
    organizations = {int(row[0]): row for row in rows}
    used_codes = {_as_text(row[2]) for row in rows if not _is_empty_code(row[2])}
    seen_ids: set[int] = set()
    seen_codes: set[str] = set()
    plan: list[PlanItem] = []

    for organization_id, raw_code in mapping:
        if organization_id in seen_ids:
            raise MappingError(f"组织 {organization_id} 在映射中重复")
        if organization_id not in organizations:
            raise MappingError(f"组织 {organization_id} 不存在")
        seen_ids.add(organization_id)
        _, name, old_code, parent_id = organizations[organization_id]
        if not _is_empty_code(old_code):
            raise MappingError(f"组织 {organization_id} 已有非空编码，禁止覆盖")

        parent_code: Optional[str] = None
        if parent_id is not None:
            parent = organizations.get(int(parent_id))
            if parent is None:
                raise MappingError(f"组织 {organization_id} 的上级组织不存在")
            if not _is_empty_code(parent[2]):
                parent_code = _as_text(parent[2])
        try:
            code = OrganizationCodeService.validate_admin_code(raw_code, parent_code)
        except (TypeError, ValueError) as exc:
            raise MappingError(f"组织 {organization_id} 的编码无效: {exc}") from exc

        if code in seen_codes:
            raise MappingError(f"规范化后的编码 {code} 在映射中重复")
        if code in used_codes:
            raise MappingError(f"编码 {code} 已被其它组织占用")
        seen_codes.add(code)
        plan.append(PlanItem(organization_id, _as_text(name), code, old_code))
    return plan


def apply_mapping(database: Path, mapping: Sequence[tuple[int, str]]) -> list[PlanItem]:
    """单事务执行全部 UPDATE 和审计写入；任何失败都回滚并抛出。"""
    if not database.is_file():
        raise MappingError(f"数据库不存在: {database}")
    connection = sqlite3.connect(str(database), timeout=30)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN IMMEDIATE")
        try:
            plan = validate_mapping(connection, mapping)
            for item in plan:
                cursor = connection.execute(
                    "UPDATE organizations SET code = ? WHERE id = ? "
                    "AND (code IS NULL OR TRIM(code) = '')",
                    (item.code, item.organization_id),
                )
                if cursor.rowcount != 1:
                    raise MappingError(f"组织 {item.organization_id} 的编码在写入时发生变化，已回滚")
                audit_metadata = json.dumps(
                    {"source": "backfill_org_codes", "organization_name": item.organization_name},
                    ensure_ascii=False,
                )
                connection.execute(
                    "INSERT INTO audit_logs "
                    "(user_id, username, action, resource_type, resource_id, old_value, new_value, "
                    "status, level, request_path, request_method, metadata) "
                    "VALUES (NULL, ?, 'update', 'organization', ?, ?, ?, 'success', 'info', ?, 'CLI', ?)",
                    (
                        "backfill_org_codes",
                        str(item.organization_id),
                        json.dumps({"code": item.old_code}, ensure_ascii=False),
                        json.dumps({"code": item.code}, ensure_ascii=False),
                        "backend/scripts/backfill_org_codes.py",
                        audit_metadata,
                    ),
                )
            connection.commit()
            return plan
        except Exception:
            connection.rollback()
            raise
    finally:
        connection.close()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mapping", type=Path, required=True, help="人工确认后的 JSON 映射文件")
    parser.add_argument(
        "--database",
        type=Path,
        default=None,
        help="SQLite 数据库路径（默认 DATABASE_URL 或 backend/data/rural_revitalization.db）",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="仅输出 JSON")
    args = parser.parse_args(argv)
    try:
        payload = json.loads(args.mapping.read_text(encoding="utf-8-sig"))
        mapping = normalize_mapping(payload)
        database = args.database or default_database_path()
        plan = apply_mapping(database, mapping)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"拒绝执行，未写入任何组织编码: {exc}", file=sys.stderr)
        return 2

    data = [
        {
            "organization_id": item.organization_id,
            "organization_name": item.organization_name,
            "old_code": item.old_code,
            "new_code": item.code,
        }
        for item in plan
    ]
    if args.as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(f"已更新 {len(plan)} 个组织的空码，并写入对应审计记录:")
        for item in plan:
            print(f"  - {item.organization_id} {item.organization_name}: {item.old_code!r} -> {item.code}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
