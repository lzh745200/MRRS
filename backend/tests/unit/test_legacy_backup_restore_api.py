"""旧版备份包经旧覆盖恢复入口（/restore、/upload-restore）的兼容回归。

历史背景：1.19.12 曾以 403 停用两个旧覆盖入口，导致 1.19.11 等旧版备份包在
「恢复为新空间」路径（严格 fail-closed、不自动尝试平台密钥）下报「需要密码」。
本文件锁定旧入口恢复后的关键契约：

1. 旧格式包（旧库名 ``data/assistance.db``、无 ``backup_info.json``、无
   ``alembic_version``、无 PII 指纹）可上传恢复，自动迁移到当前 head，数据保留；
2. 结果显式带 ``pii_key_unverified``，并写入成功审计（白名单 details）；
3. 历史默认加密包（运行时密钥）未填密码时自动兜底解密（P0）；
4. 成功路径统一写 ``system_restore`` 审计，旧入口失败清理临时上传文件；
5. 响应错误文案不带内部异常原文（W1 错误细节不出站）。
"""

from __future__ import annotations

import io
import json
import shutil
import sqlite3
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.core.database import get_db
from app.core.security import get_current_user


def _admin():
    return SimpleNamespace(id=1, role="super_admin", username="root", is_superuser=True)


@pytest.fixture(scope="module")
def legacy_db_template(tmp_path_factory):
    """按当前模型建一个「旧库」模板：缺 alembic_version、缺一张新表、带标记数据。"""
    from sqlalchemy import create_engine

    import app.models  # noqa: F401 - 注册全部模型
    from app.models.base import Base

    path = tmp_path_factory.mktemp("legacy-db") / "template.db"
    engine = create_engine(f"sqlite:///{path}")
    try:
        Base.metadata.create_all(bind=engine)
    finally:
        engine.dispose()

    conn = sqlite3.connect(str(path))
    try:
        conn.execute("DROP TABLE IF EXISTS account_package_receipts")
        conn.execute("DROP TABLE IF EXISTS alembic_version")
        conn.execute("CREATE TABLE compat_marker (id INTEGER PRIMARY KEY, note TEXT)")
        conn.execute("INSERT INTO compat_marker (id, note) VALUES (1, 'legacy-data')")
        conn.commit()
    finally:
        conn.close()
    return path


def _legacy_zip(tmp_path: Path, template: Path, *, encrypted_password: str | None = None) -> Path:
    donor = tmp_path / "donor.db"
    shutil.copyfile(template, donor)
    zip_path = tmp_path / "legacy_backup.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        # 历史库名；无 backup_info.json（无 PII 指纹）
        zf.write(donor, "data/assistance.db")
    if encrypted_password:
        from app.services.backup_service import BackupService

        BackupService._encrypt_file(str(zip_path), encrypted_password)
    return zip_path


def _live_paths(tmp_path: Path):
    live_dir = tmp_path / "live"
    db_path = live_dir / "data" / "rural_revitalization.db"
    uploads_dir = live_dir / "uploads"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    uploads_dir.mkdir(parents=True, exist_ok=True)
    # 现场库放一个可用的当前 schema 库（便于快照/完整性校验）
    shutil.copyfile(_TEMPLATE_REF["path"], db_path)
    return live_dir, db_path, uploads_dir


_TEMPLATE_REF: dict[str, Path] = {}


@pytest.fixture
def client(legacy_db_template):
    from app.main import app

    _TEMPLATE_REF["path"] = legacy_db_template
    original = app.dependency_overrides.copy()
    app.dependency_overrides[get_current_user] = _admin
    app.dependency_overrides[get_db] = lambda: MagicMock()
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides = original


def _audit_calls(mock_log_safely):
    return [c.kwargs for c in mock_log_safely.call_args_list if c.kwargs.get("action") == "system_restore"]


class TestLegacyUploadRestoreApi:
    def test_old_zip_without_fingerprint_restores_and_audits(self, client, tmp_path, legacy_db_template):
        zip_path = _legacy_zip(tmp_path, legacy_db_template)
        _live_dir, db_path, uploads_dir = _live_paths(tmp_path)
        content = zip_path.read_bytes()

        with (
            patch("app.utils.paths.get_backup_path", return_value=tmp_path / "uploads"),
            patch("app.utils.paths.get_database_path", return_value=db_path),
            patch("app.utils.paths.get_uploads_path", return_value=uploads_dir),
            patch("app.utils.paths.get_runtime_uploads_path", return_value=uploads_dir),
            patch("app.utils.audit_logger.AuditLogger.log_safely") as mock_audit,
        ):
            resp = client.post(
                "/api/v1/system/backup/upload-restore",
                files={"file": ("old_backup.zip", content, "application/zip")},
            )

        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["success"] is True
        assert data["database_restored"] is True
        assert data.get("pii_key_unverified") is True

        # 临时上传包已清理
        assert list((tmp_path / "uploads").glob("upload_*")) == []

        # 数据库恢复 + 自动迁移（无 alembic_version 的旧库）并保留数据
        conn = sqlite3.connect(str(db_path))
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            assert "compat_marker" in tables
            assert conn.execute("SELECT note FROM compat_marker").fetchone()[0] == "legacy-data"
            assert "account_package_receipts" in tables
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        finally:
            conn.close()

        # 成功审计（白名单字段，resource_id 用落盘安全名）
        calls = _audit_calls(mock_audit)
        assert len(calls) == 1
        kw = calls[0]
        assert kw["resource_type"] == "backup"
        assert kw["resource_id"].startswith("upload_")
        assert kw["details"] == {
            "filename": kw["resource_id"],
            "restored": True,
            "pii_key_unverified": True,
        }
        # details 必须可 JSON 序列化
        json.dumps(kw["details"])

    def test_old_default_encrypted_zip_uses_runtime_key_fallback(self, client, tmp_path, legacy_db_template):
        """P0 根因回归：历史默认加密包未填密码 → 自动用本机运行时密钥解密并恢复。"""
        zip_path = _legacy_zip(tmp_path, legacy_db_template, encrypted_password="runtime-secret-xyz")
        _live_dir, db_path, uploads_dir = _live_paths(tmp_path)
        content = zip_path.read_bytes()

        with (
            patch("app.utils.paths.get_backup_path", return_value=tmp_path / "uploads"),
            patch("app.utils.paths.get_database_path", return_value=db_path),
            patch("app.utils.paths.get_uploads_path", return_value=uploads_dir),
            patch("app.utils.paths.get_runtime_uploads_path", return_value=uploads_dir),
            patch("app.utils.runtime_secrets.get_or_create_secret", return_value="runtime-secret-xyz"),
            patch("app.utils.audit_logger.AuditLogger.log_safely") as mock_audit,
        ):
            resp = client.post(
                "/api/v1/system/backup/upload-restore",
                files={"file": ("old_encrypted.zip", content, "application/zip")},
            )

        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["database_restored"] is True
        assert list((tmp_path / "uploads").glob("upload_*")) == []

        conn = sqlite3.connect(str(db_path))
        try:
            assert conn.execute("SELECT note FROM compat_marker").fetchone()[0] == "legacy-data"
        finally:
            conn.close()
        calls = _audit_calls(mock_audit)
        assert len(calls) == 1

    def test_wrong_password_400_does_not_leak_detail_or_break_live_db(self, client, tmp_path, legacy_db_template):
        zip_path = _legacy_zip(tmp_path, legacy_db_template, encrypted_password="right-password")
        _live_dir, db_path, uploads_dir = _live_paths(tmp_path)
        before = db_path.read_bytes()
        content = zip_path.read_bytes()

        with (
            patch("app.utils.paths.get_backup_path", return_value=tmp_path / "uploads"),
            patch("app.utils.paths.get_database_path", return_value=db_path),
            patch("app.utils.paths.get_uploads_path", return_value=uploads_dir),
            patch("app.utils.paths.get_runtime_uploads_path", return_value=uploads_dir),
        ):
            resp = client.post(
                "/api/v1/system/backup/upload-restore",
                files={"file": ("enc.zip", content, "application/zip")},
                data={"password": "wrong-password"},
            )

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "密码" in detail
        assert "wrong-password" not in detail
        assert "InvalidToken" not in detail
        assert list((tmp_path / "uploads").glob("upload_*")) == []
        assert db_path.read_bytes() == before


class TestRestoreEndpointAuditAndError:
    def test_restore_audits_whitelist_result_flags(self, client, tmp_path):
        filename = "legacy.zip"
        (tmp_path / filename).write_bytes(b"PK")
        svc = MagicMock()
        svc.restore_backup.return_value = {
            "success": True,
            "pii_key_unverified": True,
            "key_mismatch": {"forced": True},
            "extra_internal": {"should": "not be in audit"},
        }

        with (
            patch("app.utils.paths.get_backup_path", return_value=tmp_path),
            patch("app.api.v1.system.backup.get_backup_service", return_value=svc),
            patch("app.api.v1.system.backup._resolve_auto_backup_password", return_value="auto-key"),
            patch("app.utils.audit_logger.AuditLogger.log_safely") as mock_audit,
        ):
            resp = client.post("/api/v1/system/backup/restore", json={"filename": filename})

        assert resp.status_code == 200, resp.text
        svc.restore_backup.assert_called_once()
        call = svc.restore_backup.call_args
        assert call.kwargs["password"] == "auto-key"
        assert call.kwargs["operator"] == "root"
        calls = _audit_calls(mock_audit)
        assert len(calls) == 1
        assert calls[0]["resource_id"] == filename
        assert calls[0]["details"] == {
            "filename": filename,
            "restored": True,
            "pii_key_unverified": True,
            "key_mismatch": True,
        }
        json.dumps(calls[0]["details"])

    def test_upload_restore_backup_restore_error_generic_400(self, client, tmp_path):
        valid_zip = io.BytesIO()
        with zipfile.ZipFile(valid_zip, "w") as zf:
            zf.writestr("data/rural_revitalization.db", b"db")
        from app.services.backup_service import BackupRestoreError

        svc = MagicMock()
        svc.restore_backup.side_effect = BackupRestoreError("内部路径 C:/secret/leak")

        with (
            patch("app.utils.paths.get_backup_path", return_value=tmp_path),
            patch("app.api.v1.system.backup.get_backup_service", return_value=svc),
        ):
            resp = client.post(
                "/api/v1/system/backup/upload-restore",
                files={"file": ("bad.zip", valid_zip.getvalue(), "application/zip")},
            )

        assert resp.status_code == 400
        assert "C:/secret/leak" not in resp.json()["detail"]
        assert list(tmp_path.glob("upload_*")) == []

    def test_restore_audit_helpers_tolerate_non_dict_and_missing_file(self, tmp_path):
        from app.api.v1.system.backup import _cleanup_uploaded_file, _restore_audit_details

        assert _restore_audit_details("x.zip", None) == {"filename": "x.zip", "restored": False}
        assert _restore_audit_details("x.zip", {}) == {"filename": "x.zip", "restored": False}
        # 判空 / 不存在的文件均为安全无操作
        _cleanup_uploaded_file(None)
        _cleanup_uploaded_file("")
        assert _cleanup_uploaded_file(str(tmp_path / "missing.zip")) is None

    @pytest.mark.parametrize(
        "path,payload",
        [
            ("/api/v1/system/backup/restore", {"filename": "x.zip"}),
            ("/api/v1/system/backup/upload-restore", None),
        ],
    )
    def test_production_requires_confirm_password_header(self, client, path, payload):
        """旧入口恢复必须保留高风险二次确认依赖（缺省返回 428 REAUTH_REQUIRED）。"""
        from app.core.config import settings

        with patch.object(settings, "ENVIRONMENT", "production"):
            if payload is not None:
                resp = client.post(path, json=payload)
            else:
                resp = client.post(path, files={"file": ("x.zip", b"PK", "application/zip")})
        assert resp.status_code == 428
        assert resp.json()["detail"] == "REAUTH_REQUIRED"

    @pytest.mark.parametrize(
        "path,payload",
        [
            ("/api/v1/system/backup/restore", {"filename": "x.zip"}),
            ("/api/v1/system/backup/upload-restore", None),
        ],
    )
    def test_non_default_space_cannot_use_legacy_overwrite_restore(self, client, path, payload):
        """其他数据空间里的超管不得调用会覆盖当前空间的旧覆盖恢复入口。

        角色检查通过也不能替代空间边界：只有默认空间会话里的本地超级管理员才允许。
        403 必须在解析文件/创建备份服务之前返回，上传路径也不能先落盘。
        """
        with (
            patch("app.services.space_restore_service.get_current_space_id", return_value="other-space"),
            patch("app.api.v1.system.backup._resolve_backup_file_path") as mock_resolve,
            patch("app.api.v1.system.backup.get_backup_service") as mock_get_service,
        ):
            if payload is not None:
                resp = client.post(path, json=payload)
            else:
                resp = client.post(path, files={"file": ("x.zip", b"PK", "application/zip")})

        assert resp.status_code == 403
        assert "仅默认" in resp.json()["detail"]
        mock_resolve.assert_not_called()
        mock_get_service.assert_not_called()
