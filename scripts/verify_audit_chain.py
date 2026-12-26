#!/usr/bin/env python3
"""校验审计哈希链（audit_logs 或 audit_logs_v2）。

用法:
    python scripts/verify_audit_chain.py [--db sqlite:///...] [--table audit_logs|audit_logs_v2]
退出码 0=完整，1=断链/篡改，2=数据库不可用。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / "backend"
sys.path.insert(0, str(BACKEND))


def _load_chain(table: str):
    if table == "audit_logs_v2":
        from app.core.audit_v2 import verify_chain
        from app.models.audit_v2 import AuditLogV2

        return verify_chain, AuditLogV2
    from app.core.audit_chain import verify_chain
    from app.models.audit import AuditLog

    return verify_chain, AuditLog


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="", help="覆盖 DATABASE_URL（默认读配置）")
    parser.add_argument(
        "--table",
        choices=("audit_logs", "audit_logs_v2"),
        default="audit_logs",
        help="校验哪张审计表（默认旧表；新表用 audit_logs_v2）",
    )
    args = parser.parse_args()
    if args.db:
        import os

        os.environ["DATABASE_URL"] = args.db
    try:
        verify_chain, model = _load_chain(args.table)
        from app.core.database import SessionLocal
    except Exception as exc:  # noqa: BLE001
        print(f"[audit-chain] 初始化失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    db = SessionLocal()
    try:
        rows = db.query(model).order_by(model.id.asc()).all()
    finally:
        db.close()
    ok, broken_id = verify_chain(rows)
    if not ok:
        print(f"[audit-chain] FAIL（{args.table}）：首个断链记录 id={broken_id}", file=sys.stderr)
        return 1
    print(f"[audit-chain] OK（{args.table}）：{len(rows)} 条记录链完整")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
