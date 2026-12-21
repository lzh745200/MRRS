"""perf_link_deadline_indexes_001 迁移自证：旧库 messages.link / todos.deadline 无索引 → 升级补索引且可重入/可回退。"""

import importlib.util
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect

_MIG = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "perf_link_deadline_indexes_001.py"
_spec = importlib.util.spec_from_file_location("perf_link_deadline_indexes_001", _MIG)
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
    """只建 messages/todos 两张旧表（其它表不存在，覆盖跳过分支）。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE messages (id INTEGER PRIMARY KEY, link VARCHAR(500))"
        )
        conn.exec_driver_sql(
            "CREATE TABLE todos (id INTEGER PRIMARY KEY, deadline VARCHAR(20))"
        )
    return engine


def test_upgrade_adds_indexes_and_is_idempotent(tmp_path):
    engine = _legacy_db(tmp_path)
    _run(engine, mig.upgrade)
    _run(engine, mig.upgrade)

    with engine.connect() as conn:
        assert _indexes(conn, "messages")["ix_messages_link"] == ["link"]
        assert _indexes(conn, "todos")["ix_todos_deadline"] == ["deadline"]


def test_downgrade_removes_indexes(tmp_path):
    engine = _legacy_db(tmp_path)
    _run(engine, mig.upgrade)
    _run(engine, mig.downgrade)

    with engine.connect() as conn:
        assert "ix_messages_link" not in _indexes(conn, "messages")
        assert "ix_todos_deadline" not in _indexes(conn, "todos")


def test_upgrade_skips_missing_tables(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'empty.db'}")
    _run(engine, mig.upgrade)
    _run(engine, mig.downgrade)
    assert inspect(engine).get_table_names() == []


def test_chain_links_to_previous_head():
    assert mig.revision == "perf_link_deadline_indexes_001"
    assert mig.down_revision == "perf_fk_indexes_001"
    assert len(mig._INDEXES) == 2
