# -*- coding: utf-8 -*-
"""迁移自证：unit_001 创建 units / unit_legacy_map / unit_grants（B4）。"""
import importlib.util
import pathlib

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

ROOT = pathlib.Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "alembic" / "versions" / "unit_001_create_units.py"


def _load():
    spec = importlib.util.spec_from_file_location("unit_001_create_units", MIGRATION)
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
        conn.execute(sa.text("CREATE TABLE organizations (id INTEGER PRIMARY KEY, name TEXT)"))
        conn.execute(sa.text("INSERT INTO organizations (id, name) VALUES (1, 'legacy-org')"))
        conn.commit()
        yield conn
    engine.dispose()


class TestUnit001Migration:
    def test_upgrade_creates_tables_and_keeps_organizations(self, bind):
        mod = _load()
        _run(bind, mod.upgrade)
        insp = sa.inspect(bind)
        for table in ("units", "unit_legacy_map", "unit_grants"):
            assert insp.has_table(table)
        assert bind.execute(sa.text("SELECT name FROM organizations WHERE id=1")).scalar() == "legacy-org"

        unit_cols = {c["name"] for c in insp.get_columns("units")}
        assert {"id", "unit_code", "name", "unit_type", "parent_id", "status",
                "legacy_organization_id", "created_at", "updated_at", "sync_version"} <= unit_cols
        map_cols = {c["name"] for c in insp.get_columns("unit_legacy_map")}
        assert {"id", "unit_id", "legacy_organization_id", "legacy_org_name"} <= map_cols
        grant_cols = {c["name"] for c in insp.get_columns("unit_grants")}
        assert {"id", "unit_id", "form_code", "grant_level", "updated_by"} <= grant_cols

        # 单位编码唯一
        bind.execute(
            sa.text(
                "INSERT INTO units (unit_code, name, unit_type, status, created_at, updated_at, sync_version) "
                "VALUES ('C001', '汇总中心', 'center', 'active', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 1)"
            )
        )
        with pytest.raises(sa.exc.IntegrityError):
            bind.execute(
                sa.text(
                    "INSERT INTO units (unit_code, name, unit_type, status, created_at, updated_at, sync_version) "
                    "VALUES ('C001', '重复', 'center', 'active', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 1)"
                )
            )
        bind.rollback()

    def test_upgrade_is_idempotent(self, bind):
        mod = _load()
        _run(bind, mod.upgrade)
        _run(bind, mod.upgrade)
        assert sa.inspect(bind).has_table("units")
        assert sa.inspect(bind).has_table("unit_grants")

    def test_downgrade_drops_new_tables_keeps_legacy(self, bind):
        mod = _load()
        _run(bind, mod.upgrade)
        _run(bind, mod.downgrade)
        insp = sa.inspect(bind)
        assert not insp.has_table("units")
        assert not insp.has_table("unit_legacy_map")
        assert not insp.has_table("unit_grants")
        assert insp.has_table("organizations")
        assert bind.execute(sa.text("SELECT name FROM organizations WHERE id=1")).scalar() == "legacy-org"
