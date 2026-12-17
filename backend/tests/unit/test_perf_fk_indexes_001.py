"""perf_fk_indexes_001 迁移自证：旧库 44 个外键列无索引 → 升级补索引且可重入/可回退。"""

import importlib.util
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine

_MIG = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "perf_fk_indexes_001.py"
_spec = importlib.util.spec_from_file_location("perf_fk_indexes_001", _MIG)
mig = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mig)


def _run(engine, fn):
    with engine.begin() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            fn()


def _indexes(conn, table):
    return {
        row[1]: [info[2] for info in conn.exec_driver_sql(f"PRAGMA index_info({row[1]})")]
        for row in conn.exec_driver_sql(f"PRAGMA index_list({table})")
    }


def _legacy_db(tmp_path):
    """只建 3 张代表性旧表（其余 41 张表不存在，覆盖跳过分支）。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE funds (id INTEGER PRIMARY KEY, school_id INTEGER)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE users (id INTEGER PRIMARY KEY, permission_pack_id INTEGER)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE work_logs (id INTEGER PRIMARY KEY, school_id INTEGER)"
        )
    return engine


def test_upgrade_adds_fk_indexes_and_is_idempotent(tmp_path):
    engine = _legacy_db(tmp_path)
    _run(engine, mig.upgrade)
    _run(engine, mig.upgrade)

    with engine.connect() as conn:
        assert _indexes(conn, "funds")["ix_funds_school_id"] == ["school_id"]
        assert _indexes(conn, "users")["ix_users_permission_pack_id"] == ["permission_pack_id"]
        assert _indexes(conn, "work_logs")["ix_work_logs_school_id"] == ["school_id"]


def test_downgrade_removes_fk_indexes(tmp_path):
    engine = _legacy_db(tmp_path)
    _run(engine, mig.upgrade)
    _run(engine, mig.downgrade)

    with engine.connect() as conn:
        assert "ix_funds_school_id" not in _indexes(conn, "funds")
        assert "ix_users_permission_pack_id" not in _indexes(conn, "users")
        assert "ix_work_logs_school_id" not in _indexes(conn, "work_logs")


def test_covers_all_forty_four_columns():
    assert len(mig._INDEXES) == 44
    names = [item[0] for item in mig._INDEXES]
    assert len(names) == len(set(names)), "索引名不得重复"
    assert ("ix_funds_school_id", "funds", "school_id") in mig._INDEXES
    assert ("ix_visit_records_household_id", "visit_records", "household_id") in mig._INDEXES


def test_chain_links_to_previous_head():
    assert mig.revision == "perf_fk_indexes_001"
    assert mig.down_revision == "account_package_sync_version_002"
