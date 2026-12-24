"""v1.19.12 组织空码回填 CLI：先全量校验、再单事务写码并留审计。"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
_SCRIPT = _BACKEND_DIR / "scripts" / "backfill_org_codes.py"
_spec = importlib.util.spec_from_file_location("backfill_org_codes_module", _SCRIPT)
assert _spec and _spec.loader
backfill = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = backfill
_spec.loader.exec_module(backfill)


def _make_db(tmp_path: Path) -> Path:
    database = tmp_path / "codes.db"
    connection = sqlite3.connect(database)
    connection.executescript(
        """
        CREATE TABLE organizations (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, code TEXT, parent_id INTEGER
        );
        CREATE TABLE audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, username TEXT,
            action TEXT NOT NULL, resource_type TEXT, resource_id TEXT,
            old_value JSON, new_value JSON, status TEXT, level TEXT,
            request_path TEXT, request_method TEXT, metadata JSON,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO organizations VALUES (1, '黔南州', '522700', NULL);
        INSERT INTO organizations VALUES (2, '都匀市', NULL, 1);
        INSERT INTO organizations VALUES (3, '福泉市', '  ', 1);
        INSERT INTO organizations VALUES (4, '贵阳市', NULL, NULL);
        INSERT INTO organizations VALUES (5, '待人工确认', NULL, NULL);
        """
    )
    connection.commit()
    connection.close()
    return database


def _rows(database: Path, sql: str) -> list[tuple]:
    connection = sqlite3.connect(database)
    try:
        return connection.execute(sql).fetchall()
    finally:
        connection.close()


def test_normalize_mapping_supports_object_list_and_rejects_bad_input():
    assert backfill.normalize_mapping({"2": "522701"}) == [(2, "522701")]
    with pytest.raises(backfill.MappingError):
        backfill.normalize_mapping({"2": " 522701 "})
    assert backfill.normalize_mapping(
        {"items": [{"organization_id": "2", "code": "522701"}]}
    ) == [(2, "522701")]
    assert backfill.normalize_mapping([{"organization_id": 2, "code": "522701"}]) == [(2, "522701")]
    for bad in ([], {}, None, [{"organization_id": True, "code": "522701"}],
                [{"organization_id": 2, "code": ""}], [{"organization_id": 2, "code": " 522701"}]):
        with pytest.raises(backfill.MappingError):
            backfill.normalize_mapping(bad)


def test_validate_mapping_requires_blank_sources_and_valid_authoritative_codes(tmp_path):
    database = _make_db(tmp_path)
    connection = sqlite3.connect(database)
    try:
        plan = backfill.validate_mapping(connection, [(2, "522701"), (3, "522702")])
        assert [(p.organization_id, p.code, p.old_code) for p in plan] == [
            (2, "522701", None), (3, "522702", "  "),
        ]
        with pytest.raises(backfill.MappingError, match="已有非空编码"):
            backfill.validate_mapping(connection, [(1, "522700")])
        with pytest.raises(backfill.MappingError, match="不存在"):
            backfill.validate_mapping(connection, [(999, "522701")])
        with pytest.raises(backfill.MappingError, match="编码无效"):
            backfill.validate_mapping(connection, [(2, "522799")])
        with pytest.raises(backfill.MappingError, match="编码无效"):
            backfill.validate_mapping(connection, [(2, "520102")])
        with pytest.raises(backfill.MappingError, match="重复"):
            backfill.validate_mapping(connection, [(2, "522701"), (2, "522701")])
        with pytest.raises(backfill.MappingError, match="重复"):
            backfill.validate_mapping(connection, [(2, "522701"), (3, "522701")])
        with pytest.raises(backfill.MappingError, match="占用"):
            backfill.validate_mapping(connection, [(4, "522700")])
        # 校验不写入任何东西
        assert _rows(database, "SELECT COUNT(*) FROM audit_logs") == [(0,)]
        assert _rows(database, "SELECT code FROM organizations WHERE id=2") == [(None,)]
    finally:
        connection.close()


def test_apply_mapping_writes_codes_and_audit_then_rejects_second_apply(tmp_path):
    database = _make_db(tmp_path)
    plan = backfill.apply_mapping(database, [(2, "522701"), (3, "522702"), (4, "520100")])
    assert [item.code for item in plan] == ["522701", "522702", "520100"]
    assert _rows(
        database, "SELECT id, code FROM organizations ORDER BY id"
    ) == [(1, "522700"), (2, "522701"), (3, "522702"), (4, "520100"), (5, None)]
    audits = _rows(
        database,
        "SELECT action, resource_type, resource_id, old_value, new_value, username, "
        "request_method, metadata FROM audit_logs ORDER BY id",
    )
    assert len(audits) == 3
    assert audits[0][:3] == ("update", "organization", "2")
    assert json.loads(audits[0][3]) == {"code": None}
    assert json.loads(audits[0][4]) == {"code": "522701"}
    assert audits[0][5:] == (
        "backfill_org_codes", "CLI", '{"source": "backfill_org_codes", "organization_name": "都匀市"}',
    )
    assert json.loads(audits[1][3]) == {"code": "  "}
    with pytest.raises(backfill.MappingError, match="已有非空编码"):
        backfill.apply_mapping(database, [(2, "522701")])
    assert _rows(database, "SELECT COUNT(*) FROM audit_logs") == [(3,)]


def test_apply_mapping_rolls_back_every_row_when_audit_write_fails(tmp_path):
    database = _make_db(tmp_path)
    connection = sqlite3.connect(database)
    connection.execute(
        "CREATE TRIGGER fail_audit BEFORE INSERT ON audit_logs "
        "BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END"
    )
    connection.commit()
    connection.close()
    with pytest.raises(sqlite3.IntegrityError, match="audit unavailable"):
        backfill.apply_mapping(database, [(2, "522701"), (3, "522702")])
    assert _rows(database, "SELECT id, code FROM organizations WHERE id IN (2,3) ORDER BY id") == [
        (2, None), (3, "  "),
    ]
    assert _rows(database, "SELECT COUNT(*) FROM audit_logs") == [(0,)]


def test_cli_exits_zero_with_json_and_two_on_rejected_mapping(tmp_path, capsys):
    database = _make_db(tmp_path)
    mapping = tmp_path / "mapping.json"
    mapping.write_text(json.dumps({"2": "522701"}), encoding="utf-8")
    assert backfill.main(["--mapping", str(mapping), "--database", str(database), "--json"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output == [{
        "organization_id": 2, "organization_name": "都匀市", "old_code": None, "new_code": "522701",
    }]
    assert backfill.main(["--mapping", str(mapping), "--database", str(database)]) == 2
    assert "拒绝执行，未写入任何组织编码" in capsys.readouterr().err
    broken = tmp_path / "broken.json"
    broken.write_text("{not-json", encoding="utf-8")
    assert backfill.main(["--mapping", str(broken), "--database", str(database)]) == 2
    assert backfill.main(["--mapping", str(tmp_path / "missing.json"), "--database", str(database)]) == 2
