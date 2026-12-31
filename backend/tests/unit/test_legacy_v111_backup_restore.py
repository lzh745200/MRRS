# -*- coding: utf-8 -*-
"""真实 1.19.11 schema 备份经旧覆盖恢复入口恢复后的完整性与兼容性验证。

与 ``test_legacy_backup_restore_api.py``（以当前模型建库再删一张表）互补：
本文件显式构造 **1.19.11 真实 schema 形态**（alembic head 为 ``perf_link_deadline_indexes_001``、
无 ``units``/``unit_legacy_map``/``unit_grants``/``audit_logs_v2``/``unit_package_keys``、
``users`` 无 ``principal_type``/``unit_id``），打包成 1.19.11 的备份包格式后走恢复，
断言：迁移到当前 head、新增表/列齐全、播种数据零丢失、完整性/外键通过、上传附件恢复。
"""
from __future__ import annotations

import json
import sqlite3
import zipfile
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

import app.models  # noqa: F401 - 注册全部模型
from app.models.base import Base
from app.services.backup_service import BackupService

OLD_11911_REV = "perf_link_deadline_indexes_001"
TABLES_AFTER_11911 = (
    "unit_package_keys",
    "units",
    "unit_legacy_map",
    "unit_grants",
    "audit_logs_v2",
)


def _build_db(path: Path, *, old_schema: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    engine = sa.create_engine(f"sqlite:///{path.as_posix()}")
    try:
        Base.metadata.create_all(bind=engine)
    finally:
        engine.dispose()
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        if old_schema:
            for table in TABLES_AFTER_11911:
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            for idx in ("ix_users_principal_type", "ix_users_unit_id"):
                conn.execute(f"DROP INDEX IF EXISTS {idx}")
            conn.execute("ALTER TABLE users DROP COLUMN principal_type")
            conn.execute("ALTER TABLE users DROP COLUMN unit_id")
            rev = OLD_11911_REV
        else:
            conn.execute("DROP TABLE IF EXISTS alembic_version")
            rev = None
        if rev:
            conn.execute("INSERT INTO alembic_version VALUES (?)", (rev,))
        conn.execute(
            "INSERT INTO supported_villages (village_name, is_active) VALUES (?, ?)",
            ("1.19.11旧村标记", 1),
        )
        conn.execute(
            "INSERT INTO users (username, hashed_password, is_active) VALUES (?, ?, ?)",
            ("legacy_11911_user", "hashed-x", 1),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def legacy_zip(tmp_path: Path):
    src_db = tmp_path / "src" / "data" / "rural_revitalization.db"
    _build_db(src_db, old_schema=True)
    zip_path = tmp_path / "backup_20261201_020000_abc123.zip"
    info = {
        "format_version": 2,
        "app_version": "1.19.11",
        "schema_revision": OLD_11911_REV,
        "timestamp": "20261201_020000",
        "description": "1.19.11 手动备份",
        "include_uploads": True,
    }
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(src_db, "data/rural_revitalization.db")
        zf.writestr("uploads/legacy_note.txt", "legacy-upload-content")
        zf.writestr("backup_info.json", json.dumps(info, ensure_ascii=False))
    return zip_path


@pytest.fixture()
def svc(tmp_path: Path):
    live_db = tmp_path / "live" / "data" / "rural_revitalization.db"
    live_up = tmp_path / "live" / "uploads"
    _build_db(live_db, old_schema=False)
    live_up.mkdir(parents=True, exist_ok=True)
    (live_up / "live_only.txt").write_text("current", encoding="utf-8")
    engine = sa.create_engine(f"sqlite:///{live_db.as_posix()}")
    db = sessionmaker(bind=engine)()
    bdir = tmp_path / "backups"
    bdir.mkdir(parents=True, exist_ok=True)
    service = BackupService(db=db, backup_dir=str(bdir))
    service.database_path = str(live_db)
    service.uploads_dir = str(live_up)
    yield service, live_db, live_up
    db.close()
    engine.dispose()


def _scalar(db_path: Path, sql: str):
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


class TestReal11911BackupRestore:
    def test_restore_migrates_and_preserves_data(self, svc, legacy_zip, monkeypatch):
        monkeypatch.setattr("app.core.pii_crypto.key_fingerprint", lambda: "0" * 16)
        service, live_db, live_up = svc

        # 旧备份未记录指纹 → 兼容放行并显式提示 pii_key_unverified
        result = service.restore_backup(str(legacy_zip), operator="tester")
        assert result["success"] is True
        assert result.get("pii_key_unverified") is True

        # 已迁移到当前 head
        head = [r[0] for r in _scalar(Path(service.database_path), "SELECT version_num FROM alembic_version")]
        assert head == ["admin_recovery_001"]

        # 新表/新列已由迁移补齐
        rows = _scalar(Path(service.database_path), "SELECT name FROM sqlite_master WHERE type='table'")
        tables = {r[0] for r in rows}
        for t in ("units", "unit_grants", "audit_logs_v2", "report_packages", "report_receipts"):
            assert t in tables

        # 播种数据零丢失
        villages = _scalar(Path(service.database_path), "SELECT village_name FROM supported_villages")
        assert ("1.19.11旧村标记",) in villages
        users = _scalar(Path(service.database_path), "SELECT username FROM users")
        assert ("legacy_11911_user",) in users

        # 完整性 + 外键通过
        assert _scalar(Path(service.database_path), "PRAGMA integrity_check") == [("ok",)]
        assert _scalar(Path(service.database_path), "PRAGMA foreign_key_check") == []

        # 附件已恢复
        assert (live_up / "legacy_note.txt").read_text(encoding="utf-8") == "legacy-upload-content"

    def test_encrypted_11911_backup_with_password_restores(self, svc, legacy_zip):
        service, _live_db, _live_up = svc
        password = "manual-pwd-11911"
        BackupService._encrypt_file(str(legacy_zip), password)
        assert BackupService._is_encrypted(str(legacy_zip)) is True

        result = service.restore_backup(str(legacy_zip), password=password, operator="tester")
        assert result["success"] is True
        assert _scalar(Path(service.database_path), "PRAGMA integrity_check") == [("ok",)]
        head = _scalar(Path(service.database_path), "SELECT version_num FROM alembic_version")
        assert head == [("admin_recovery_001",)]


class TestLegacy11911UploadEndpoint:
    def test_upload_encrypted_11911_without_password_uses_runtime_key(self, tmp_path, monkeypatch):
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch

        from fastapi.testclient import TestClient

        from app.core.database import get_db
        from app.core.security import get_current_user
        from app.main import app

        zip_path = tmp_path / "backup_20261201_020000_rt.zip"
        src_db = tmp_path / "src_rt" / "rural_revitalization.db"
        _build_db(src_db, old_schema=True)
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(src_db, "data/rural_revitalization.db")
            zf.writestr("uploads/rt.txt", "rt")
            zf.writestr("backup_info.json", json.dumps({"app_version": "1.19.11"}))
        BackupService._encrypt_file(str(zip_path), "rt-secret-key-001")

        live_db = tmp_path / "live_rt" / "data" / "rural_revitalization.db"
        live_up = tmp_path / "live_rt" / "uploads"
        _build_db(live_db, old_schema=False)
        live_up.mkdir(parents=True, exist_ok=True)

        admin = SimpleNamespace(id=1, role="super_admin", username="root", is_superuser=True)
        original = app.dependency_overrides.copy()
        app.dependency_overrides[get_current_user] = lambda: admin
        app.dependency_overrides[get_db] = lambda: MagicMock()
        try:
            with (
                patch("app.utils.paths.get_backup_path", return_value=tmp_path / "uploads_tmp"),
                patch("app.utils.paths.get_database_path", return_value=live_db),
                patch("app.utils.paths.get_uploads_path", return_value=live_up),
                patch("app.utils.paths.get_runtime_uploads_path", return_value=live_up),
                patch("app.utils.runtime_secrets.get_or_create_secret", return_value="rt-secret-key-001"),
                patch("app.utils.audit_logger.AuditLogger.log_safely") as mock_audit,
            ):
                resp = TestClient(app, raise_server_exceptions=False).post(
                    "/api/v1/system/backup/upload-restore",
                    files={"file": ("old_11911.zip", zip_path.read_bytes(), "application/zip")},
                )
        finally:
            app.dependency_overrides = original

        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["database_restored"] is True
        # 已迁移到 head 且旧数据仍在
        assert _scalar(live_db, "SELECT version_num FROM alembic_version") == [("admin_recovery_001",)]
        assert ("1.19.11旧村标记",) in _scalar(live_db, "SELECT village_name FROM supported_villages")
        assert _scalar(live_db, "PRAGMA integrity_check") == [("ok",)]
        # 临时上传包已清理
        assert list((tmp_path / "uploads_tmp").glob("upload_*")) == []
        actions = [c.kwargs.get("action") for c in mock_audit.call_args_list]
        assert "system_restore" in actions
