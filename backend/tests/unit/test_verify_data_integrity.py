# -*- coding: utf-8 -*-
"""数据完整性快照/对账脚本（backend/scripts/verify_data_integrity.py）回归测试。"""

import copy
import hashlib
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "verify_data_integrity.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("verify_data_integrity_under_test", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


vdi = _load_script()


@pytest.fixture()
def env(tmp_path):
    db_dir = tmp_path / "data"
    db_dir.mkdir()
    db = db_dir / "rehearsal.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO items (id, name) VALUES (1, 'alpha'), (2, 'beta')")
    conn.execute("CREATE TABLE audit_logs (id INTEGER PRIMARY KEY, action TEXT, created_at TEXT)")
    conn.execute("INSERT INTO audit_logs (id, action, created_at) VALUES (1, 'seed', '2026-01-01')")
    conn.commit()
    conn.close()
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    (uploads / "a.txt").write_text("hello", encoding="utf-8")
    snap = vdi.take_snapshot(str(db), str(uploads), 500000, "tester")
    out = tmp_path / "baseline.json"
    vdi._write_json_with_sha(str(out), snap)
    return {"db": db, "uploads": uploads, "snap": snap, "out": out}


class TestSnapshot:
    def test_meta_and_content(self, env):
        snap = env["snap"]
        meta = snap["meta"]
        assert meta["tool"] == "verify_data_integrity.py"
        assert meta["tool_version"] == vdi.TOOL_VERSION
        assert meta["operator"] == "tester"
        assert len(meta["script_sha256"]) == 64
        assert len(meta["git_commit"]) in (0, 40)
        assert meta["generated_at"]
        assert meta["host"]
        assert meta["platform"]
        assert meta["python"]
        assert snap["integrity"] == "ok"
        assert snap["fk_violations"] == 0
        assert snap["tables"] == {"items": 2, "audit_logs": 1}
        assert set(snap["digests"]) == {"items", "audit_logs"}
        assert snap["audit"] == {"count": 1, "max_id": 1}
        assert snap["db_sha256"] == hashlib.sha256(env["db"].read_bytes()).hexdigest()
        assert snap["db_size"] == env["db"].stat().st_size
        assert snap["uploads"]["count"] == 1
        assert snap["uploads"]["bytes"] == 5
        assert snap["uploads"]["files"][0]["path"] == "a.txt"

    def test_sidecar_sha256(self, env):
        sha_file = Path(str(env["out"]) + ".sha256")
        assert sha_file.is_file()
        expected = hashlib.sha256(env["out"].read_bytes()).hexdigest()
        assert sha_file.read_text(encoding="utf-8").strip() == f"{expected}  {env['out'].name}"

    def test_digest_handles_bytes(self, tmp_path):
        db = tmp_path / "blob.db"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE b (id INTEGER PRIMARY KEY, payload BLOB)")
        conn.execute("INSERT INTO b (id, payload) VALUES (1, ?)", (b"\x00\xff",))
        conn.commit()
        conn.close()
        snap = vdi.take_snapshot(str(db), str(tmp_path / "none"), 500000, "t")
        assert snap["tables"] == {"b": 1}
        assert snap["digests"]["b"]


class TestCompare:
    def _current(self, env):
        return vdi.take_snapshot(str(env["db"]), str(env["uploads"]), 500000, "tester")

    def test_identical_passes_strict(self, env):
        result = vdi.compare(env["snap"], self._current(env), {}, False, True)
        assert result["passed"] is True
        assert result["failures"] == []
        assert result["warnings"] == []

    def test_row_loss_fails(self, env):
        conn = sqlite3.connect(str(env["db"]))
        conn.execute("DELETE FROM items WHERE id = 2")
        conn.commit()
        conn.close()
        result = vdi.compare(env["snap"], self._current(env), {}, False, True)
        assert result["passed"] is False
        assert any("row loss: items 2 -> 1" in msg for msg in result["failures"])

    def test_digest_change_same_count_fails(self, env):
        conn = sqlite3.connect(str(env["db"]))
        conn.execute("UPDATE items SET name = 'tampered' WHERE id = 1")
        conn.commit()
        conn.close()
        result = vdi.compare(env["snap"], self._current(env), {}, False, True)
        assert result["passed"] is False
        assert any("content digest changed" in msg for msg in result["failures"])

    def test_row_increase_is_warning(self, env):
        conn = sqlite3.connect(str(env["db"]))
        conn.execute("INSERT INTO items (id, name) VALUES (3, 'gamma')")
        conn.commit()
        conn.close()
        result = vdi.compare(env["snap"], self._current(env), {}, False, True)
        assert result["passed"] is True
        assert any("row increased: items 2 -> 3" in msg for msg in result["warnings"])

    def test_uploads_change_fails(self, env):
        (env["uploads"] / "b.txt").write_text("new", encoding="utf-8")
        result = vdi.compare(env["snap"], self._current(env), {}, False, True)
        assert result["passed"] is False
        assert any(msg.startswith("uploads count:") for msg in result["failures"])
        allowed = vdi.compare(env["snap"], self._current(env), {}, True, True)
        assert allowed["passed"] is True

    def test_allow_rename(self, env):
        conn = sqlite3.connect(str(env["db"]))
        conn.execute("ALTER TABLE items RENAME TO legacy_items")
        conn.commit()
        conn.close()
        result = vdi.compare(env["snap"], self._current(env), {"items": "legacy_items"}, False, True)
        assert result["passed"] is True

    def test_strict_tool_mismatch_fails(self, env):
        baseline = copy.deepcopy(env["snap"])
        baseline["meta"]["script_sha256"] = "0" * 64
        current = self._current(env)
        strict = vdi.compare(baseline, current, {}, False, True)
        assert strict["passed"] is False
        assert any("tool script changed" in msg for msg in strict["failures"])
        relaxed = vdi.compare(baseline, current, {}, False, False)
        assert relaxed["passed"] is True
        assert any("tool script changed" in msg for msg in relaxed["warnings"])

    def test_strict_missing_meta_fails(self, env):
        baseline = copy.deepcopy(env["snap"])
        baseline["meta"].pop("script_sha256")
        result = vdi.compare(baseline, self._current(env), {}, False, True)
        assert result["passed"] is False
        assert any("tool metadata missing" in msg for msg in result["failures"])

    def test_integrity_failure_and_fk_violation(self, env):
        current = self._current(env)
        current["integrity"] = "not ok"
        current["fk_violations"] = 2
        result = vdi.compare(env["snap"], current, {}, False, True)
        assert result["passed"] is False
        assert "integrity_check=not ok" in result["failures"]
        assert "foreign_key_check=2" in result["failures"]

    def test_audit_max_id_regression_fails(self, env):
        current = self._current(env)
        current["audit"] = {"count": 0, "max_id": 0}
        result = vdi.compare(env["snap"], current, {}, False, True)
        assert result["passed"] is False
        assert any("audit max_id went backwards" in msg for msg in result["failures"])


def test_write_json_with_sha(tmp_path):
    out = tmp_path / "payload.json"
    digest = vdi._write_json_with_sha(str(out), {"ok": True, "note": "中文"})
    assert json.loads(out.read_text(encoding="utf-8")) == {"ok": True, "note": "中文"}
    side = Path(str(out) + ".sha256").read_text(encoding="utf-8").strip()
    assert side == f"{digest}  payload.json"
