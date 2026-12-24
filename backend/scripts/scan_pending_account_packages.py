#!/usr/bin/env python
"""只读预检：在途账号包、待补空码组织与账号包目录中的未导入文件。

不改任何数据、不创建目录/文件；数据库以 SQLite ``mode=ro`` + ``PRAGMA query_only``
打开。支持 ``--json`` 输出纯 JSON 供升级前现场核对或脚本消费。

预检结果只是现场报告：实际补齐由 Alembic 数据迁移 ``org_code_backfill_001`` 用
共享的 ``org_code_backfill_service`` 执行。默认数据库为
``backend/data/rural_revitalization.db``（也可用 ``DATABASE_URL`` 覆盖），可用
``--database`` 显式指定。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

from app.services import org_code_backfill_service as backfill_service  # noqa: E402

_PACKAGE_FILE_RE = re.compile(r"^account-package-(?P<package_id>.+)\.apkg$", re.IGNORECASE)


def default_database_path() -> Path:
    """不创建目录/文件的默认库路径推断。"""
    raw_url = os.environ.get("DATABASE_URL", "")
    if raw_url:
        try:
            url = make_url(raw_url)
            if url.get_backend_name() == "sqlite" and url.database and url.database != ":memory:":
                return Path(url.database)
        except Exception:  # noqa: BLE001 - 无法解析时退回传统路径
            pass
    return _BACKEND_DIR / "data" / "rural_revitalization.db"


def default_package_directory() -> Path:
    """账号包目录（不调用会 mkdir 的路径助手）。"""
    upload_dir = os.environ.get("UPLOAD_DIR", "")
    if upload_dir:
        return Path(upload_dir) / "account_packages"
    return _BACKEND_DIR / "uploads" / "account_packages"


def open_readonly_engine(database: Path):
    """用 SQLite URI 只读模式打开数据库；文件不存在时不创建。"""
    resolved = database.expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"数据库不存在: {resolved}")
    uri = f"{resolved.as_uri()}?mode=ro"

    def _connect() -> sqlite3.Connection:
        connection = sqlite3.connect(uri, uri=True)
        connection.execute("PRAGMA query_only = ON")
        return connection

    return create_engine("sqlite+pysqlite://", creator=_connect)


def _package_id_from_filename(file_name: str) -> str:
    match = _PACKAGE_FILE_RE.match(file_name)
    if match:
        return match.group("package_id")
    return Path(file_name).stem


def scan_package_directory(
    package_dir: Optional[Path],
    exported_package_ids: Sequence[str],
    receipt_package_ids: Sequence[str],
) -> dict[str, Any]:
    """只读列出目录中的 .apkg，并标注与 export/receipt 台账的关系。"""
    if package_dir is None:
        return {
            "path": None,
            "exists": False,
            "total_apkg_files": 0,
            "unimported_count": 0,
            "files": [],
            "unimported_files": [],
        }
    resolved = package_dir.expanduser().resolve()
    if not resolved.is_dir():
        return {
            "path": str(resolved),
            "exists": False,
            "total_apkg_files": 0,
            "unimported_count": 0,
            "files": [],
            "unimported_files": [],
        }

    exported = set(exported_package_ids)
    receipted = set(receipt_package_ids)
    files: list[dict[str, Any]] = []
    for child in sorted(resolved.iterdir(), key=lambda item: item.name):
        if not child.is_file() or child.suffix.lower() != ".apkg":
            continue
        package_id = _package_id_from_filename(child.name)
        if package_id in receipted:
            status = "imported"
        elif package_id in exported:
            status = "pending_receipt"
        else:
            status = "unregistered"
        try:
            size_bytes: Optional[int] = child.stat().st_size
        except OSError:
            size_bytes = None
        files.append(
            {
                "file_name": child.name,
                "package_id": package_id,
                "size_bytes": size_bytes,
                "status": status,
            }
        )
    unimported = [item for item in files if item["status"] != "imported"]
    return {
        "path": str(resolved),
        "exists": True,
        "total_apkg_files": len(files),
        "unimported_count": len(unimported),
        "files": files,
        "unimported_files": unimported,
    }


def build_report(
    scan: backfill_service.OrgCodeBackfillScan,
    database: Path,
    package_dir: Optional[Path],
) -> dict[str, Any]:
    payload = scan.to_dict()
    directory_report = scan_package_directory(
        package_dir, scan.exported_package_ids, scan.receipt_package_ids
    )
    payload["database"] = str(database.expanduser().resolve())
    payload["read_only"] = True
    payload["package_directory"] = directory_report
    payload["summary"] = {
        **payload["summary"],
        "unimported_package_files": directory_report["unimported_count"],
    }
    return payload


def _describe_name(package: dict[str, Any]) -> str:
    if package.get("organization_name"):
        return str(package["organization_name"])
    problem = package.get("name_problem") or "unknown"
    return f"<{problem}>"


def render_text(payload: dict[str, Any]) -> str:
    summary = payload["summary"]
    lines = [
        f"数据库（只读）: {payload['database']}",
        "摘要: "
        f"在途账号包 {summary['pending_account_packages']} 个；"
        f"空码组织 {summary['empty_code_organizations']} 个；"
        f"包候选回填 {summary['package_backfill_candidates']} 个；"
        f"待人工确认 {summary['blocking_manual_confirm']} 个；"
        f"冲突 {summary['conflicts']} 条；"
        f"已满足在途包 {summary['already_satisfied_packages']} 个；"
        f"未导入包文件 {summary['unimported_package_files']} 个。",
    ]
    lines.append("在途账号包（无回执）:")
    if not payload["pending_account_packages"]:
        lines.append("  （无）")
    for package in payload["pending_account_packages"]:
        lines.append(
            f"  - {package['package_id']} → target_org_code={package['target_org_code'] or '<空>'} "
            f"组织名={_describe_name(package)} state={package.get('state')}"
        )
    lines.append("待补空码组织:")
    if not payload["empty_code_organizations"]:
        lines.append("  （无）")
    for org in payload["empty_code_organizations"]:
        action = org["planned_action"]
        if action == "backfill_from_pending_package":
            detail = f"账号包唯一候选回填 {org.get('target_org_code')}"
        else:
            detail = f"blocking/manual-confirm（{org.get('blocking_reason') or '需人工确认'}），保留空码"
        lines.append(f"  - 组织 {org['id']} {org['name']} → {detail}")
    if payload["conflicts"]:
        lines.append("冲突/跳过（不猜，保留空码）:")
        for conflict in payload["conflicts"]:
            lines.append(
                f"  - {conflict['reason']} target_org_code={conflict['target_org_code']} "
                f"organization_ids={conflict['organization_ids']} package_ids={conflict['package_ids']} "
                f"{conflict['detail']}"
            )
    if payload["blocking_manual_confirm"]:
        lines.append("blocking/manual-confirm（保留原值，不自动补齐）:")
        for item in payload["blocking_manual_confirm"]:
            lines.append(
                f"  - 组织 {item['organization_id']} {item['organization_name']} "
                f"current_code={item['current_code']!r} reason={item['reason']} {item['detail']}"
            )
    directory = payload["package_directory"]
    lines.append(f"账号包目录: {directory.get('path')}")
    if not directory.get("exists"):
        lines.append("  （目录不存在/未扫描）")
    else:
        lines.append(
            f"  .apkg 共 {directory['total_apkg_files']} 个，未导入 {directory['unimported_count']} 个"
        )
        for item in directory["unimported_files"]:
            lines.append(
                f"  - {item['file_name']}（{item['status']}，{item['size_bytes']} bytes）"
            )
    lines.append("提示: 本脚本只读，不改任何数据；实际补齐由 Alembic 迁移执行。")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database",
        type=Path,
        default=None,
        help="SQLite 数据库路径（默认 DATABASE_URL 或 backend/data/rural_revitalization.db）",
    )
    parser.add_argument(
        "--package-dir",
        type=Path,
        default=None,
        help="账号包目录（默认 UPLOAD_DIR/account_packages 或 backend/uploads/account_packages）",
    )
    parser.add_argument("--no-package-dir", action="store_true", help="不扫描账号包目录")
    parser.add_argument("--json", action="store_true", dest="as_json", help="仅输出 JSON")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="严格模式：存在在途包、冲突或 blocking/manual-confirm 时退出码 2（默认成功即退出 0）",
    )
    args = parser.parse_args(argv)

    database = args.database or default_database_path()
    package_dir: Optional[Path]
    if args.no_package_dir:
        package_dir = None
    else:
        package_dir = args.package_dir or default_package_directory()

    try:
        engine = open_readonly_engine(database)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    try:
        with engine.connect() as connection:
            scan = backfill_service.scan_org_code_backfill(connection)
            payload = build_report(scan, database, package_dir)
    finally:
        engine.dispose()

    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(render_text(payload))

    if args.strict and (
        payload["summary"]["pending_account_packages"]
        or payload["summary"]["conflicts"]
        or payload["summary"]["blocking_manual_confirm"]
        or payload["summary"]["unimported_package_files"]
    ):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
