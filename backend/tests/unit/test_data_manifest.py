# -*- coding: utf-8 -*-
"""数据清单（backup_info.data_manifest）与恢复演练清单对账测试。"""
import json
import sqlite3
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.core import data_manifest as dm
from app.services import restore_drill_service
from app.services.backup_service import BackupService


def _make_db(path: Path, rows=2, with_blob=True) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute('CREATE TABLE "t" (id INTEGER PRIMARY KEY, name TEXT)')
        for i in range(1, rows + 1):
            conn.execute('INSERT INTO "t" (id, name) VALUES (?, ?)', (i, f"n{i}"))
        conn.execute("CREATE TABLE no_pk (v TEXT)")
        conn.execute("INSERT INTO no_pk (v) VALUES ('x')")
        if with_blob:
            conn.execute("CREATE TABLE blobs (id INTEGER PRIMARY KEY, b BLOB)")
            conn.execute("INSERT INTO blobs (id, b) VALUES (1, ?)", (b"\x00\x01",))
        conn.commit()
    finally:
        conn.close()


def _make_zip(zip_path: Path, db_path: Path, *, info=None, uploads=None) -> None:
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.write(db_path, "data/rural_revitalization.db")
        for name, payload in (uploads or {}).items():
            zf.writestr(f"uploads/{name}", payload)
        if info is not None:
            zf.writestr("backup_info.json", info)


@pytest.fixture(autouse=True)
def _reset_status():
    restore_drill_service.RESTORE_DRILL_STATUS.update({
        "status": "never", "checked_at": None, "backup_file": None,
        "error_type": None, "tables_checked": 0,
    })
    yield
    restore_drill_service.RESTORE_DRILL_STATUS.update({
        "status": "never", "checked_at": None, "backup_file": None,
        "error_type": None, "tables_checked": 0,
    })


class TestDbManifest:
    def test_compute_and_compare_equal(self, tmp_path):
        db = tmp_path / "a.db"
        _make_db(db)
        manifest = dm.compute_db_manifest(str(db))
        assert manifest["total_rows"] == 4
        assert manifest["tables"]["t"]["rows"] == 2
        assert len(manifest["tables"]["t"]["sha256"]) == 64
        assert dm.compare_db_manifests(manifest, manifest) == []

    def test_json_default_else_branch(self):
        assert dm._json_default(b"\x0a") == "0a"
        sentinel = object()
        assert dm._json_default(sentinel) == str(sentinel)

    def test_compare_detects_missing_unexpected_rows_digest(self, tmp_path):
        db = tmp_path / "b.db"
        _make_db(db)
        base = dm.compute_db_manifest(str(db))
        assert dm.compare_db_manifests({"tables": {}}, base)[0].startswith("unexpected table")
        assert dm.compare_db_manifests(base, {"tables": {}})[0].startswith("table missing")
        exp_rows = json.loads(json.dumps(base))
        exp_rows["tables"]["t"]["rows"] = 99
        assert "table rows changed" in dm.compare_db_manifests(exp_rows, base)[0]
        exp_digest = json.loads(json.dumps(base))
        exp_digest["tables"]["t"]["sha256"] = "bad"
        assert "table digest changed" in dm.compare_db_manifests(exp_digest, base)[0]
        # rows/tables 缺省容错
        assert dm.compare_db_manifests({}, {}) == []


class TestUploadsManifest:
    def test_entry_and_finalize(self, tmp_path):
        up = tmp_path / "u"
        (up / "sub").mkdir(parents=True)
        f1 = up / "sub" / "a.txt"
        f1.write_bytes(b"abc")
        f2 = up / "b.bin"
        f2.write_bytes(b"\x00\x01")
        entries = [
            dm.build_upload_entry("sub\\a.txt", f1),
            dm.build_upload_entry("b.bin", f2),
        ]
        manifest = dm.finalize_uploads_manifest(entries)
        assert manifest["count"] == 2
        assert manifest["bytes"] == 5
        assert manifest["manifest_sha256"] == dm.finalize_uploads_manifest(list(reversed(entries)))["manifest_sha256"]

    def test_from_zip_ignores_dirs_and_non_uploads(self, tmp_path):
        zip_path = tmp_path / "z.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("uploads/", b"")
            zf.writestr("other/x.txt", b"x")
            zf.writestr("uploads/a.txt", b"abc")
        with zipfile.ZipFile(zip_path) as zf:
            manifest = dm.uploads_manifest_from_zip(zf)
        assert manifest["count"] == 1
        assert manifest["bytes"] == 3

    def test_compare_uploads(self):
        base = {"count": 1, "bytes": 3, "manifest_sha256": "a"}
        assert dm.compare_uploads_manifests(base, dict(base)) == []
        diffs = dm.compare_uploads_manifests(base, {"count": 2, "bytes": 4, "manifest_sha256": "b"})
        assert len(diffs) == 3


class TestReadBackupManifest:
    def _zip(self, tmp_path, writer):
        p = tmp_path / "i.zip"
        with zipfile.ZipFile(p, "w") as zf:
            writer(zf)
        return p

    def test_variants(self, tmp_path):
        cases = [
            lambda zf: None,  # 无 backup_info.json
            lambda zf: zf.writestr("backup_info.json", "not-json"),
            lambda zf: zf.writestr("backup_info.json", "[]"),
            lambda zf: zf.writestr("backup_info.json", json.dumps({"key_fingerprint": "x"})),
            lambda zf: zf.writestr("backup_info.json", json.dumps({"data_manifest": {"format": 1}})),
        ]
        expected = [None, None, None, None, {"format": 1}]
        for writer, want in zip(cases, expected):
            p = self._zip(tmp_path, writer)
            with zipfile.ZipFile(p) as zf:
                assert dm.read_backup_manifest(zf) == want


class TestBackupManifestWritten:
    def test_write_backup_zip_contains_manifest_and_missing_db_branch(self, tmp_path):
        db = tmp_path / "src.db"
        _make_db(db)
        up = tmp_path / "uploads"
        (up / "sub").mkdir(parents=True)
        (up / "sub" / "a.txt").write_bytes(b"abc")
        bdir = tmp_path / "b"
        bdir.mkdir()
        svc = BackupService(MagicMock())
        svc.database_path = str(db)
        svc.uploads_dir = str(up)
        svc.backup_dir = str(bdir)
        with patch("app.services.backup_service._current_key_fingerprint", return_value=None):
            out = bdir / "with_manifest.zip"
            svc._write_backup_zip(str(out), None, "ts", "d", True)
            with zipfile.ZipFile(out) as zf:
                info = json.loads(zf.read("backup_info.json"))
            m = info["data_manifest"]
            assert m["format"] == 1
            assert m["db"]["tables"]["t"]["rows"] == 2
            assert m["uploads"]["count"] == 1

            # 无 DB 源且无 uploads：manifest_source 为 None 的兜底分支
            svc.database_path = str(tmp_path / "missing.db")
            svc.uploads_dir = str(tmp_path / "missing_uploads")
            out2 = bdir / "no_db.zip"
            svc._write_backup_zip(str(out2), None, "ts", "d", False)
            with zipfile.ZipFile(out2) as zf:
                info2 = json.loads(zf.read("backup_info.json"))
            assert info2["data_manifest"]["db"] is None
            assert info2["data_manifest"]["uploads"]["count"] == 0

    def test_non_sqlite_payload_skips_db_manifest(self, tmp_path):
        junk = tmp_path / "junk.db"
        junk.write_bytes(b"not-a-sqlite-database" * 100)
        bdir = tmp_path / "b2"
        bdir.mkdir()
        svc = BackupService(MagicMock())
        svc.database_path = str(junk)
        svc.uploads_dir = str(tmp_path / "no_up")
        svc.backup_dir = str(bdir)
        with patch("app.services.backup_service._current_key_fingerprint", return_value=None):
            out = bdir / "junk.zip"
            svc._write_backup_zip(str(out), str(junk), "ts", "d", False)
        with zipfile.ZipFile(out) as zf:
            info = json.loads(zf.read("backup_info.json"))
        assert info["data_manifest"]["db"] is None


class TestDrillManifestVerification:
    def test_manifest_pass_and_mismatch(self, tmp_path):
        db = tmp_path / "src.db"
        _make_db(db)
        bdir = tmp_path / "backups"
        bdir.mkdir()
        manifest = {
            "format": 1,
            "db": dm.compute_db_manifest(str(db)),
            "uploads": {"count": 1, "bytes": 3, "manifest_sha256": ""},
        }
        with zipfile.ZipFile(tmp_path / "probe.zip", "w") as zf:
            zf.writestr("uploads/a.txt", b"abc")
        with zipfile.ZipFile(tmp_path / "probe.zip") as zf:
            manifest["uploads"] = dm.uploads_manifest_from_zip(zf)

        # 正常通过（manifest 全量）
        _make_zip(bdir / "backup_ok.zip", db, info=json.dumps({"data_manifest": manifest}),
                  uploads={"a.txt": b"abc"})
        res = restore_drill_service.run_restore_drill(backup_dir=str(bdir))
        assert res["status"] == "ok"

        # DB 摘要不一致
        db2 = tmp_path / "src2.db"
        _make_db(db2, rows=3)
        bad_dir1 = tmp_path / "bad1"
        bad_dir1.mkdir()
        _make_zip(bad_dir1 / "backup_bad_db.zip", db2,
                  info=json.dumps({"data_manifest": manifest}), uploads={"a.txt": b"abc"})
        res = restore_drill_service.run_restore_drill(backup_dir=str(bad_dir1))
        assert res["status"] == "fail"
        assert res["error_type"] == "DatabaseError"

        # uploads 清单不一致
        bad_dir2 = tmp_path / "bad2"
        bad_dir2.mkdir()
        _make_zip(bad_dir2 / "backup_bad_up.zip", db,
                  info=json.dumps({"data_manifest": manifest}), uploads={"a.txt": b"xyz"})
        res = restore_drill_service.run_restore_drill(backup_dir=str(bad_dir2))
        assert res["status"] == "fail"
        assert res["error_type"] == "DatabaseError"

        # 清单缺少 db/uploads 键（仅 format）→ 不比对，仍通过
        ok2_dir = tmp_path / "ok2"
        ok2_dir.mkdir()
        _make_zip(ok2_dir / "backup_min.zip", db,
                  info=json.dumps({"data_manifest": {"format": 1}}))
        res = restore_drill_service.run_restore_drill(backup_dir=str(ok2_dir))
        assert res["status"] == "ok"
