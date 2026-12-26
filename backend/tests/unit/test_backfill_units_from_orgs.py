# -*- coding: utf-8 -*-
"""B4 旧组织 → 新单位回填脚本测试（dry-run / 幂等 / 冲突 / 层级 / CLI）。"""
import importlib.util
import json
import pathlib
import sqlite3

import pytest
import sqlalchemy as sa

from app.models.unit import Unit, UnitLegacyMap

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "backfill_units_from_orgs.py"


def _load():
    spec = importlib.util.spec_from_file_location("backfill_units_from_orgs", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _make_db(tmp_path, orgs, *, extra_cols=True, create_units=True):
    db_path = tmp_path / "backfill.db"
    conn = sqlite3.connect(str(db_path))
    if extra_cols:
        conn.execute(
            "CREATE TABLE organizations (id INTEGER PRIMARY KEY, name TEXT, code TEXT, "
            "parent_id INTEGER, is_active INTEGER)"
        )
    else:
        conn.execute("CREATE TABLE organizations (id INTEGER PRIMARY KEY, name TEXT)")
    conn.executemany(
        "INSERT INTO organizations VALUES (%s)" % ",".join(["?"] * len(orgs[0])),
        orgs,
    )
    conn.commit()
    conn.close()
    if create_units:
        engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
        Unit.__table__.create(engine)
        UnitLegacyMap.__table__.create(engine)
        engine.dispose()
    return db_path


def _units(db_path):
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(
            "SELECT unit_code, name, unit_type, parent_id, status, legacy_organization_id "
            "FROM units ORDER BY legacy_organization_id"
        ).fetchall()
    finally:
        conn.close()


class TestBackfillHelpers:
    def test_resolve_db_path(self):
        mod = _load()
        assert mod._resolve_db_path("sqlite:///a/b.db") == "a/b.db"
        assert mod._resolve_db_path(" C:/x.db ") == "C:/x.db"
        assert mod._resolve_db_path("") == ""

    def test_missing_db_file_raises(self, tmp_path):
        mod = _load()
        with pytest.raises(ValueError, match="数据库文件不存在"):
            mod.run(str(tmp_path / "nope.db"))

    def test_missing_tables_raises(self, tmp_path):
        mod = _load()
        db = _make_db(tmp_path, [(1, "仅组织", None, None, 1)], create_units=False)
        with pytest.raises(ValueError, match="缺少数据表"):
            mod.run(str(db))


class TestBackfillDryRun:
    def test_plan_maps_fields_without_writing(self, tmp_path):
        mod = _load()
        db = _make_db(
            tmp_path,
            [
                (1, "州局", "C001", None, 1),
                (2, "甲县", "G001", 1, 1),
                (3, "", None, 1, 0),
            ],
        )
        summary = mod.run(str(db))
        assert summary["dry_run"] is True
        assert summary["counts"] == {
            "org_total": 3, "to_create": 3, "skipped_existing": 0,
            "conflicts": 0, "warnings": 0,
        }
        planned = {u["legacy_organization_id"]: u for u in summary["planned_units"]}
        assert planned[1]["unit_code"] == "C001"
        assert planned[1]["unit_type"] == "center"
        assert planned[2]["unit_type"] == "grassroots"
        assert planned[3]["unit_code"] == "LEGACY_3"
        assert "applyed" not in summary
        assert summary["conflicts"] == []
        assert summary["warnings"] == []

    def test_plan_missing_optional_columns(self, tmp_path):
        mod = _load()
        db = _make_db(tmp_path, [(5, None)], extra_cols=False)
        summary = mod.run(str(db))
        assert summary["counts"]["to_create"] == 1
        assert summary["planned_units"] == [
            {"legacy_organization_id": 5, "unit_code": "LEGACY_5", "unit_type": "center"}
        ]
        applied = mod.run(str(db), apply=True)
        assert applied["applied"]["created_units"] == 1
        assert _units(db)[0][:3] == ("LEGACY_5", "组织5", "center")


class TestBackfillApply:
    def test_apply_creates_units_maps_and_parent_links(self, tmp_path):
        mod = _load()
        db = _make_db(
            tmp_path,
            [(1, "州局", "C001", None, 1), (2, "甲县", "G001", 1, 1), (3, "乙县", "", 1, 0)],
        )
        summary = mod.run(str(db), apply=True)
        assert summary["dry_run"] is False
        assert summary["applied"] == {"created_units": 3, "linked_parents": 2, "created_maps": 3}

        rows = _units(db)
        assert rows[0] == ("C001", "州局", "center", None, "active", 1)
        assert rows[1] == ("G001", "甲县", "grassroots", 1, "active", 2)
        assert rows[2][0] == "LEGACY_3"
        assert rows[2][3] == 1
        assert rows[2][4] == "inactive"

        conn = sqlite3.connect(str(db))
        maps = conn.execute(
            "SELECT legacy_organization_id, legacy_org_name, unit_id FROM unit_legacy_map "
            "ORDER BY legacy_organization_id"
        ).fetchall()
        conn.close()
        assert maps == [(1, "州局", 1), (2, "甲县", 2), (3, "乙县", 3)]

    def test_apply_is_idempotent(self, tmp_path):
        mod = _load()
        db = _make_db(tmp_path, [(1, "州局", "C001", None, 1), (2, "甲县", "G001", 1, 1)])
        first = mod.run(str(db), apply=True)
        second = mod.run(str(db), apply=True)
        assert first["applied"]["created_units"] == 2
        assert second["counts"]["to_create"] == 0
        assert second["counts"]["skipped_existing"] == 2
        assert second["applied"]["created_units"] == 0
        assert len(_units(db)) == 2

    def test_conflicts_skipped_without_overwrite(self, tmp_path):
        mod = _load()
        db = _make_db(
            tmp_path,
            [(1, "州局", "C001", None, 1), (2, "甲县", "TAKEN", 1, 1), (3, "乙县", "TAKEN", 1, 1)],
        )
        conn = sqlite3.connect(str(db))
        conn.execute(
            "INSERT INTO units (unit_code, name, unit_type, status, created_at, updated_at, sync_version) "
            "VALUES ('TAKEN', '既有单位', 'center', 'active', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 1)"
        )
        conn.commit()
        conn.close()

        summary = mod.run(str(db), apply=True)
        assert summary["counts"]["to_create"] == 1
        assert summary["counts"]["conflicts"] == 2
        assert {c["legacy_organization_id"] for c in summary["conflicts"]} == {2, 3}
        assert summary["applied"]["created_units"] == 1
        existing = [r for r in _units(db) if r[0] == "TAKEN"]
        assert len(existing) == 1 and existing[0][1] == "既有单位"

    def test_map_only_existing_parent_links_new_child(self, tmp_path):
        """既有父单位仅存在于 unit_legacy_map（units.legacy_organization_id 为空）时仍能挂子。"""
        mod = _load()
        db = _make_db(tmp_path, [(1, "既有父", "P001", None, 1), (2, "新子", "C001", 1, 1)])
        conn = sqlite3.connect(str(db))
        conn.execute(
            "INSERT INTO units (id, unit_code, name, unit_type, status, created_at, updated_at, sync_version) "
            "VALUES (10, 'EXIST', '既有父', 'center', 'active', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 1)"
        )
        conn.execute(
            "INSERT INTO unit_legacy_map (unit_id, legacy_organization_id, legacy_org_name, "
            "created_at, updated_at, sync_version) VALUES (10, 1, '既有父', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 1)"
        )
        conn.commit()
        conn.close()

        summary = mod.run(str(db), apply=True)
        assert summary["counts"]["skipped_existing"] == 1
        assert summary["counts"]["to_create"] == 1
        assert summary["applied"] == {"created_units": 1, "linked_parents": 1, "created_maps": 1}
        rows = {r[0]: r for r in _units(db)}
        assert rows["EXIST"][3] is None
        assert rows["C001"][3] == 10

    def test_dangling_parent_warning_and_no_link(self, tmp_path):
        mod = _load()
        db = _make_db(tmp_path, [(1, "无父组织", "G002", 999, 1)])
        summary = mod.run(str(db), apply=True)
        assert summary["warnings"] == [
            {"legacy_organization_id": 1, "parent_id": 999, "reason": "parent_not_found"}
        ]
        assert summary["applied"] == {"created_units": 1, "linked_parents": 0, "created_maps": 1}
        assert _units(db)[0][3] is None


class TestBackfillCli:
    def test_main_dry_run_and_json_out(self, tmp_path, capsys):
        mod = _load()
        db = _make_db(tmp_path, [(1, "州局", "C001", None, 1)])
        out = tmp_path / "summary.json"
        code = mod.main(["--db", f"sqlite:///{db.as_posix()}", "--json-out", str(out)])
        assert code == 0
        printed = json.loads(capsys.readouterr().out)
        assert printed["dry_run"] is True
        assert json.loads(out.read_text(encoding="utf-8"))["counts"]["to_create"] == 1
        assert len(_units(db)) == 0

    def test_main_apply(self, tmp_path):
        mod = _load()
        db = _make_db(tmp_path, [(1, "州局", "C001", None, 1)])
        assert mod.main(["--db", str(db), "--apply"]) == 0
        assert len(_units(db)) == 1

    def test_main_error_returns_2(self, tmp_path, capsys):
        mod = _load()
        assert mod.main(["--db", str(tmp_path / "missing.db")]) == 2
        assert "失败" in capsys.readouterr().err
