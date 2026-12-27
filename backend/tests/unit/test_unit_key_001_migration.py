"""迁移自证：unit_key_001 创建 unit_package_keys。"""
import importlib.util
import pathlib

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

ROOT = pathlib.Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "alembic" / "versions" / "unit_key_001_create_unit_package_keys.py"


def _load():
    spec = importlib.util.spec_from_file_location("unit_key_001_create_unit_package_keys", MIGRATION)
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
        conn.execute(sa.text("INSERT INTO units (id, unit_code) VALUES (1, 'G001')"))
        conn.commit()
        yield conn
    engine.dispose()


def _indexes(conn):
    rows = conn.execute(
        sa.text("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='unit_package_keys'")
    ).fetchall()
    return {r[0] for r in rows}


class TestUnitKeyMigration:
    def test_upgrade_creates_table_and_indexes(self, bind):
        mod = _load()
        _run(bind, mod.upgrade)
        assert sa.inspect(bind).has_table("unit_package_keys")
        idx = _indexes(bind)
        assert "ix_unit_package_keys_key_id" in idx
        assert "ix_unit_package_keys_unit_id" in idx

    def test_row_can_be_inserted_and_key_id_unique(self, bind):
        mod = _load()
        _run(bind, mod.upgrade)
        insert = sa.text(
            "INSERT INTO unit_package_keys "
            "(unit_id, key_id, public_key, fingerprint, not_before) "
            "VALUES (1, 'uk_abc', 'aa', 'ff', CURRENT_TIMESTAMP)"
        )
        bind.execute(insert)
        assert bind.execute(sa.text("SELECT COUNT(*) FROM unit_package_keys")).scalar() == 1
        with pytest.raises(sa.exc.IntegrityError):
            bind.execute(insert)

    def test_upgrade_is_idempotent(self, bind):
        mod = _load()
        _run(bind, mod.upgrade)
        _run(bind, mod.upgrade)
        assert sa.inspect(bind).has_table("unit_package_keys")

    def test_downgrade_removes_table(self, bind):
        mod = _load()
        _run(bind, mod.upgrade)
        _run(bind, mod.downgrade)
        assert not sa.inspect(bind).has_table("unit_package_keys")
        assert bind.execute(sa.text("SELECT COUNT(*) FROM units")).scalar() == 1
