"""迁移自证：user_principal_001 为 users 加 principal_type/unit_id（只加可空列，保留旧数据）。"""
import importlib.util
import pathlib

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

ROOT = pathlib.Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "alembic" / "versions" / "user_principal_001_add_fields.py"


def _load():
    spec = importlib.util.spec_from_file_location("user_principal_001_add_fields", MIGRATION)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _run(conn, fn):
    ctx = MigrationContext.configure(conn)
    with Operations.context(ctx):
        fn()


def _columns(conn):
    return {row[1] for row in conn.execute(sa.text("PRAGMA table_info(users)")).fetchall()}


def _indexes(conn):
    return {row[1] for row in conn.execute(sa.text("PRAGMA index_list(users)")).fetchall()}


def test_upgrade_adds_nullable_columns_and_keeps_legacy_rows():
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        conn.execute(sa.text("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT)"))
        conn.execute(sa.text("INSERT INTO users (id, username) VALUES (1, 'legacy')"))
        conn.commit()
        mod = _load()
        _run(conn, mod.upgrade)
        cols = _columns(conn)
        assert {"principal_type", "unit_id"} <= cols
        assert {"ix_users_principal_type", "ix_users_unit_id"} <= _indexes(conn)
        row = conn.execute(
            sa.text("SELECT username, principal_type, unit_id FROM users WHERE id=1")
        ).fetchone()
        assert row == ("legacy", None, None)
        # 存在性守卫：重复升级/已含新列的库不报错
        _run(conn, mod.upgrade)
        assert {"principal_type", "unit_id"} <= _columns(conn)
    engine.dispose()


def test_downgrade_removes_columns_and_keeps_rows():
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        conn.execute(sa.text("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT)"))
        conn.execute(sa.text("INSERT INTO users (id, username) VALUES (1, 'legacy')"))
        conn.commit()
        mod = _load()
        _run(conn, mod.upgrade)
        _run(conn, mod.downgrade)
        cols = _columns(conn)
        assert "principal_type" not in cols and "unit_id" not in cols
        assert conn.execute(sa.text("SELECT username FROM users WHERE id=1")).scalar() == "legacy"
    engine.dispose()
