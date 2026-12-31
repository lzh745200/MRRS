"""迁移自证：report_package_001 创建 report_packages / report_receipts。"""
import importlib.util
import pathlib

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

ROOT = pathlib.Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "alembic" / "versions" / "report_package_001_create_report_packages.py"


def _load():
    spec = importlib.util.spec_from_file_location("report_package_001_create_report_packages", MIGRATION)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _run(conn, fn):
    ctx = MigrationContext.configure(conn)
    with Operations.context(ctx):
        fn()


@pytest.fixture()
def bind():
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        conn.execute(
            sa.text("CREATE TABLE units (id INTEGER PRIMARY KEY, unit_code TEXT)")
        )
        conn.execute(sa.text("INSERT INTO units (id, unit_code) VALUES (1, '100001')"))
        conn.commit()
        yield conn
    engine.dispose()


def _indexes(conn, table):
    rows = conn.execute(
        sa.text("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=:t"),
        {"t": table},
    ).fetchall()
    return {r[0] for r in rows}


class TestReportPackageMigration:
    def test_upgrade_creates_tables_and_indexes(self, bind):
        mod = _load()
        _run(bind, mod.upgrade)
        insp = sa.inspect(bind)
        assert insp.has_table("report_packages")
        assert insp.has_table("report_receipts")
        pkg_idx = _indexes(bind, "report_packages")
        assert "ix_report_packages_package_id" in pkg_idx
        for col in ("unit_id", "unit_code", "period", "sha256", "signer_key_id", "status", "legacy_package_id"):
            assert f"ix_report_packages_{col}" in pkg_idx
        receipt_idx = _indexes(bind, "report_receipts")
        assert "ix_report_receipts_package_id" in receipt_idx
        for col in ("unit_id", "unit_code", "period", "legacy_report_id"):
            assert f"ix_report_receipts_{col}" in receipt_idx

    def test_report_package_row_and_unique_constraints(self, bind):
        mod = _load()
        _run(bind, mod.upgrade)
        insert = sa.text(
            "INSERT INTO report_packages "
            "(package_id, unit_id, unit_code, period, seq, file_path, sha256, signature, signer_key_id) "
            "VALUES ('pkg-1', 1, '100001', '2026-12', 1, 'a.mrpack', :sha, 'sig', 'uk_abc')"
        )
        bind.execute(insert, {"sha": "a" * 64})
        assert bind.execute(sa.text("SELECT COUNT(*) FROM report_packages")).scalar() == 1
        # package_id 唯一
        with pytest.raises(sa.exc.IntegrityError):
            bind.execute(insert, {"sha": "b" * 64})
        bind.rollback()
        bind.execute(insert, {"sha": "a" * 64})
        # (unit_id, period, seq) 唯一
        with pytest.raises(sa.exc.IntegrityError):
            bind.execute(
                sa.text(
                    "INSERT INTO report_packages "
                    "(package_id, unit_id, unit_code, period, seq, file_path, sha256, signature, signer_key_id) "
                    "VALUES ('pkg-2', 1, '100001', '2026-12', 1, 'b.mrpack', :sha, 'sig', 'uk_abc')"
                ),
                {"sha": "c" * 64},
            )

    def test_report_receipt_row_and_unique_package_id(self, bind):
        mod = _load()
        _run(bind, mod.upgrade)
        insert = sa.text(
            "INSERT INTO report_receipts "
            "(package_id, unit_id, unit_code, period, seq, result) "
            "VALUES ('pkg-1', 1, '100001', '2026-12', 1, 'accepted')"
        )
        bind.execute(insert)
        assert bind.execute(sa.text("SELECT COUNT(*) FROM report_receipts")).scalar() == 1
        with pytest.raises(sa.exc.IntegrityError):
            bind.execute(insert)

    def test_upgrade_is_idempotent(self, bind):
        mod = _load()
        _run(bind, mod.upgrade)
        _run(bind, mod.upgrade)
        assert sa.inspect(bind).has_table("report_packages")
        assert sa.inspect(bind).has_table("report_receipts")

    def test_downgrade_removes_tables_and_keeps_units(self, bind):
        mod = _load()
        _run(bind, mod.upgrade)
        _run(bind, mod.downgrade)
        insp = sa.inspect(bind)
        assert not insp.has_table("report_packages")
        assert not insp.has_table("report_receipts")
        assert insp.has_table("units")
        assert bind.execute(sa.text("SELECT COUNT(*) FROM units")).scalar() == 1
        # 重复降级为幂等空操作
        _run(bind, mod.downgrade)
