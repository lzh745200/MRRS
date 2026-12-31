# -*- coding: utf-8 -*-
"""迁移自证：admin_recovery_001 创建 admin_recovery_keys。"""
import importlib.util
import pathlib

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

ROOT = pathlib.Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "alembic" / "versions" / "admin_recovery_001_create_admin_recovery_keys.py"


def _load():
    spec = importlib.util.spec_from_file_location("admin_recovery_001_create", MIGRATION)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _run(conn, fn):
    ctx = MigrationContext.configure(conn)
    with Operations.context(ctx):
        fn()


class TestAdminRecoveryMigration:
    def test_upgrade_creates_table_and_indexes(self):
        engine = sa.create_engine("sqlite:///:memory:")
        with engine.connect() as conn:
            conn.execute(sa.text("CREATE TABLE users (id INTEGER PRIMARY KEY)"))
            conn.execute(sa.text("INSERT INTO users (id) VALUES (1)"))
            conn.commit()
            mod = _load()
            _run(conn, mod.upgrade)
            assert sa.inspect(conn).has_table("admin_recovery_keys")
            cols = {c["name"] for c in sa.inspect(conn).get_columns("admin_recovery_keys")}
            assert {"user_id", "username", "key_hash", "key_hint", "status", "failed_attempts"} <= cols
            indexes = {
                row[0]
                for row in conn.execute(
                    sa.text("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='admin_recovery_keys'")
                )
            }
            assert {
                "ix_admin_recovery_keys_user_id",
                "ix_admin_recovery_keys_username",
                "ix_admin_recovery_keys_status",
            } <= indexes
            conn.execute(
                sa.text(
                    "INSERT INTO admin_recovery_keys (user_id, username, key_hash, created_at, updated_at, sync_version) "
                    "VALUES (1, 'admin', 'hash', '2026-12-31', '2026-12-31', 1)"
                )
            )
            assert conn.execute(sa.text("SELECT key_hint FROM admin_recovery_keys")).scalar() == ""
            conn.commit()
        engine.dispose()

    def test_upgrade_idempotent_downgrade_and_noop(self):
        engine = sa.create_engine("sqlite:///:memory:")
        with engine.connect() as conn:
            mod = _load()
            _run(conn, mod.upgrade)
            assert sa.inspect(conn).has_table("admin_recovery_keys")
            _run(conn, mod.upgrade)
            _run(conn, mod.downgrade)
            assert not sa.inspect(conn).has_table("admin_recovery_keys")
            _run(conn, mod.downgrade)
        engine.dispose()
