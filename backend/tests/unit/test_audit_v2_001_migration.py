"""迁移自证：audit_v2_001 创建 audit_logs_v2 + 只追加触发器。"""
import importlib.util
import pathlib

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

ROOT = pathlib.Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "alembic" / "versions" / "audit_v2_001_create_table.py"


def _load():
    spec = importlib.util.spec_from_file_location("audit_v2_001_create_table", MIGRATION)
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
            sa.text("CREATE TABLE audit_logs (id INTEGER PRIMARY KEY, action TEXT)")
        )
        conn.execute(sa.text("INSERT INTO audit_logs (id, action) VALUES (1, 'legacy')"))
        conn.commit()
        yield conn
    engine.dispose()


def _triggers(conn):
    rows = conn.execute(
        sa.text("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='audit_logs_v2'")
    ).fetchall()
    return {r[0] for r in rows}


class TestAuditV2Migration:
    def test_upgrade_creates_table_and_triggers_keeps_old_data(self, bind):
        mod = _load()
        _run(bind, mod.upgrade)
        assert sa.inspect(bind).has_table("audit_logs_v2")
        assert _triggers(bind) == {"audit_logs_v2_no_update", "audit_logs_v2_no_delete"}
        # 旧表数据不受影响
        assert bind.execute(sa.text("SELECT action FROM audit_logs WHERE id=1")).scalar() == "legacy"
        # 新表可追加
        bind.execute(
            sa.text(
                "INSERT INTO audit_logs_v2 (action, status, level, created_at) "
                "VALUES ('test', 'success', 'info', CURRENT_TIMESTAMP)"
            )
        )
        assert bind.execute(sa.text("SELECT COUNT(*) FROM audit_logs_v2")).scalar() == 1

    def test_update_and_delete_are_blocked(self, bind):
        mod = _load()
        _run(bind, mod.upgrade)
        bind.execute(
            sa.text(
                "INSERT INTO audit_logs_v2 (action, status, level, created_at) "
                "VALUES ('test', 'success', 'info', CURRENT_TIMESTAMP)"
            )
        )
        with pytest.raises(sa.exc.DatabaseError):
            bind.execute(sa.text("UPDATE audit_logs_v2 SET action='tampered'"))
        with pytest.raises(sa.exc.DatabaseError):
            bind.execute(sa.text("DELETE FROM audit_logs_v2"))

    def test_upgrade_is_idempotent(self, bind):
        mod = _load()
        _run(bind, mod.upgrade)
        _run(bind, mod.upgrade)
        assert sa.inspect(bind).has_table("audit_logs_v2")
        assert _triggers(bind) == {"audit_logs_v2_no_update", "audit_logs_v2_no_delete"}

    def test_downgrade_removes_table_and_triggers(self, bind):
        mod = _load()
        _run(bind, mod.upgrade)
        _run(bind, mod.downgrade)
        assert not sa.inspect(bind).has_table("audit_logs_v2")
        assert _triggers(bind) == set()
        assert bind.execute(sa.text("SELECT action FROM audit_logs WHERE id=1")).scalar() == "legacy"
