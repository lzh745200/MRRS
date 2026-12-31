# -*- coding: utf-8 -*-
"""迁移自证：report_receipt_001 为 report_receipts 追加回执包元数据列。"""
import importlib.util
import pathlib

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

ROOT = pathlib.Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "alembic" / "versions" / "report_receipt_001_extend_report_receipts.py"


def _load():
    spec = importlib.util.spec_from_file_location("report_receipt_001_extend", MIGRATION)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _run(conn, fn):
    ctx = MigrationContext.configure(conn)
    with Operations.context(ctx):
        fn()


def _old_table(conn):
    conn.execute(sa.text("CREATE TABLE units (id INTEGER PRIMARY KEY, unit_code TEXT)"))
    conn.execute(sa.text("INSERT INTO units (id, unit_code) VALUES (1, '100001')"))
    conn.execute(
        sa.text(
            "CREATE TABLE report_receipts ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, package_id VARCHAR(64) NOT NULL, "
            "unit_id INTEGER NOT NULL, unit_code VARCHAR(64) NOT NULL, "
            "period VARCHAR(16) NOT NULL, seq INTEGER NOT NULL, result VARCHAR(16) NOT NULL, "
            "message TEXT, acknowledged_at DATETIME, acknowledged_by INTEGER, "
            "legacy_report_id INTEGER, created_at DATETIME NOT NULL, "
            "updated_at DATETIME NOT NULL, sync_version BIGINT NOT NULL)"
        )
    )
    conn.commit()


class TestReportReceiptMigration:
    def test_upgrade_adds_columns_and_index(self):
        engine = sa.create_engine("sqlite:///:memory:")
        with engine.connect() as conn:
            _old_table(conn)
            mod = _load()
            _run(conn, mod.upgrade)
            cols = {c["name"] for c in sa.inspect(conn).get_columns("report_receipts")}
            for name in (
                "receipt_id", "receipt_file_path", "receipt_sha256",
                "receipt_signer_key_id", "receipt_signer_fingerprint",
                "receipt_signed_at", "center_code",
            ):
                assert name in cols
            indexes = {
                row[0]
                for row in conn.execute(
                    sa.text("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='report_receipts'")
                )
            }
            assert "ix_report_receipts_receipt_id" in indexes
            conn.execute(
                sa.text(
                    "INSERT INTO report_receipts "
                    "(package_id, unit_id, unit_code, period, seq, result, created_at, updated_at, sync_version) "
                    "VALUES ('p1', 1, '100001', '2026-12', 1, 'accepted', '2026-12-31', '2026-12-31', 1)"
                )
            )
            assert conn.execute(sa.text("SELECT COUNT(*) FROM report_receipts")).scalar() == 1
            conn.commit()
        engine.dispose()

    def test_upgrade_idempotent_and_downgrade_roundtrip(self):
        engine = sa.create_engine("sqlite:///:memory:")
        with engine.connect() as conn:
            _old_table(conn)
            mod = _load()
            _run(conn, mod.upgrade)
            _run(conn, mod.upgrade)
            _run(conn, mod.downgrade)
            cols = {c["name"] for c in sa.inspect(conn).get_columns("report_receipts")}
            assert "receipt_id" not in cols and "package_id" in cols
            _run(conn, mod.downgrade)
            assert sa.inspect(conn).has_table("report_receipts")
        engine.dispose()

    def test_upgrade_without_table_is_noop(self):
        engine = sa.create_engine("sqlite:///:memory:")
        with engine.connect() as conn:
            mod = _load()
            _run(conn, mod.upgrade)
            _run(conn, mod.downgrade)
            assert not sa.inspect(conn).has_table("report_receipts")
        engine.dispose()
