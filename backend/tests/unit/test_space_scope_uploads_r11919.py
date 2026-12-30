"""v1.19.19 回归：恢复空间的上传/导出路径不得回落到默认空间。"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.core.space_context import current_space


SPACE_ID = "sp_0123456789abcdef"


def _space_upload_root(tmp_path: Path) -> Path:
    return tmp_path / SPACE_ID / "uploads"


@pytest.mark.asyncio
async def test_save_upload_file_uses_active_space_uploads(tmp_path, monkeypatch):
    import io

    from fastapi import UploadFile

    from app.core.config import settings
    from app.utils.upload_helper import save_upload_file

    monkeypatch.setattr(settings, "SPACES_DIR", str(tmp_path))
    upload = UploadFile(file=io.BytesIO(b"%PDF-1.4 policy"), filename="policy.pdf")

    with current_space(SPACE_ID):
        info = await save_upload_file(
            upload,
            sub_dir="generic/policies",
            allowed_extensions={"pdf"},
            max_size=1024,
        )

    expected_dir = _space_upload_root(tmp_path) / "generic" / "policies"
    assert Path(info["file_path"]).parent.resolve() == expected_dir.resolve()
    assert Path(info["file_path"]).read_bytes() == b"%PDF-1.4 policy"
    assert info["url"].startswith("/uploads/generic/policies/")


def test_policy_attachment_path_resolves_in_active_space(tmp_path, monkeypatch):
    from app.api.v1.policy import _resolve_safe_upload_path
    from app.core.config import settings

    monkeypatch.setattr(settings, "SPACES_DIR", str(tmp_path))
    expected = _space_upload_root(tmp_path) / "generic" / "policies" / "notice.pdf"

    with current_space(SPACE_ID):
        resolved = _resolve_safe_upload_path("/uploads/generic/policies/notice.pdf")

    assert Path(resolved) == expected
    with current_space(SPACE_ID):
        with pytest.raises(Exception) as exc_info:
            _resolve_safe_upload_path("/uploads/../outside.pdf")
    assert getattr(exc_info.value, "status_code", None) == 400


def test_data_sync_service_current_sync_dir_is_space_scoped(tmp_path, monkeypatch):
    from app.core.config import settings
    from app.services.data_sync_service import DataSyncService

    monkeypatch.setattr(settings, "SPACES_DIR", str(tmp_path))
    svc = DataSyncService.__new__(DataSyncService)
    svc.sync_dir = tmp_path / "legacy-default-data-sync"

    assert svc.current_sync_dir() == svc.sync_dir
    with current_space(SPACE_ID):
        directory = svc.current_sync_dir()

    assert directory == tmp_path / SPACE_ID / "exports" / "data_sync"
    assert directory.is_dir()


@pytest.mark.asyncio
async def test_export_in_worker_thread_uses_submitted_space_db(tmp_path, monkeypatch):
    """Reproduce the reported FK error: the worker must not fall back to default DB."""
    from app.core.config import settings
    from app.core.space_context import get_current_space_id
    from app.services import data_sync_service as dss
    from app.core.async_utils import run_in_thread

    monkeypatch.setattr(settings, "SPACES_DIR", str(tmp_path))
    svc = object.__new__(dss.DataSyncService)
    svc.logger = MagicMock()
    svc.sync_dir = tmp_path / "legacy-default-data-sync"
    svc.sync_dir.mkdir()
    svc.syncable_tables = {"supported_villages": "帮扶村"}
    seen_spaces = []

    def fake_get_db():
        seen_spaces.append(get_current_space_id())
        db = MagicMock()
        yield db

    monkeypatch.setattr(dss, "get_db", fake_get_db)
    monkeypatch.setattr(dss, "safe_commit", lambda *args: None)
    monkeypatch.setattr(svc, "_export_table_data", lambda *args: [{"id": 1}])
    monkeypatch.setattr(svc, "_export_report_ledger", lambda *args: [])

    with current_space(SPACE_ID):
        result = await run_in_thread(
            svc.export_incremental,
            dss.ExportConfig(modules=["supported_villages"]),
        )

    assert result["success"] is True
    assert result["total_records"] == 1
    assert seen_spaces == [SPACE_ID]
    assert Path(result["package_path"]).parent == tmp_path / SPACE_ID / "exports" / "data_sync"


def test_data_sync_upload_dir_is_space_scoped(tmp_path, monkeypatch):
    from app.api.v1.data_sync import _data_sync_upload_dir
    from app.core.config import settings

    monkeypatch.setattr(settings, "SPACES_DIR", str(tmp_path))
    with current_space(SPACE_ID):
        directory = _data_sync_upload_dir()
    assert directory == tmp_path / SPACE_ID / "exports" / "data_sync" / "uploads"


@pytest.mark.asyncio
async def test_search_uses_active_space_sessions(monkeypatch):
    import app.api.v1.search as search_mod

    sessions = []

    class _Session:
        def close(self):
            sessions.append("closed")

    def _new_session():
        session = _Session()
        sessions.append(session)
        return session

    monkeypatch.setattr(search_mod, "new_space_session", _new_session)
    for name in (
        "_append_village_results",
        "_append_project_results",
        "_append_policy_results",
        "_append_school_results",
        "_append_fund_results",
        "_append_user_results",
    ):
        monkeypatch.setattr(search_mod, name, lambda *args, **kwargs: None)

    user = SimpleNamespace(is_superuser=True, id=1)
    with current_space(SPACE_ID):
        result = await search_mod.global_search(q="kw", limit=10, db=None, current_user=user)

    assert result.total == 0
    assert len(sessions) == 12  # 六个新会话 + 六次关闭


@pytest.mark.asyncio
async def test_performance_dashboard_uses_active_space_session(monkeypatch):
    import app.api.v1.monitoring.metrics as metrics_mod

    session = MagicMock()
    session.execute.return_value.scalar.return_value = 0
    monkeypatch.setattr(metrics_mod, "new_space_session", lambda: session)
    monkeypatch.setattr(metrics_mod, "is_admin", lambda _user: True)
    monkeypatch.setattr(metrics_mod.metrics_store, "get_summary", lambda: {})

    with current_space(SPACE_ID):
        response = await metrics_mod.get_performance_dashboard(current_user=SimpleNamespace())

    assert response["data"]["db_stats"]["users"] == 0
    session.close.assert_called_once_with()


def test_business_metrics_session_and_cache_are_space_scoped(monkeypatch):
    from app.services import business_metrics_service as bm

    sentinel = object()
    monkeypatch.setattr("app.core.space_registry.new_space_session", lambda: sentinel)
    service = bm.BusinessMetricsService()

    with current_space(SPACE_ID):
        assert bm._metrics_session() is sentinel
        service._set_cached("fund_approval_metrics", {"total": 1})
        assert f"{SPACE_ID}:fund_approval_metrics" in service._cache
        assert service._get_cached("fund_approval_metrics") == {"total": 1}

    assert service._get_cached("fund_approval_metrics") is None


def test_data_tier_storage_summary_uses_active_space_session(monkeypatch):
    from app.services import data_tier_service as dt

    session = MagicMock()
    monkeypatch.setattr("app.core.space_registry.new_space_session", lambda: session)
    service = dt.DataTierService()
    monkeypatch.setattr(
        service,
        "get_archive_stats",
        lambda _db: {
            "storage": {"hot_db_size": 100, "warm_db_size": 50, "cold_archive_size": 50}
        },
    )

    with current_space(SPACE_ID):
        summary = service.get_storage_summary()

    assert summary["storage_sizes"]["hot_db_size"] == 100
    session.close.assert_called_once_with()


@pytest.mark.asyncio
async def test_audit_log_service_writes_to_active_space(monkeypatch):
    from app.core.security import AuditLogService

    session = MagicMock()
    monkeypatch.setattr("app.core.space_registry.new_space_session", lambda: session)
    with current_space(SPACE_ID):
        await AuditLogService.log(user_id=3, username="local_admin_1", action="export")

    session.add.assert_called_once()
    session.commit.assert_called_once()
    session.close.assert_called_once()


def test_audit_middleware_persists_each_record_to_its_space(monkeypatch):
    from app.core import audit_middleware as am

    session = MagicMock()
    calls = []

    def _new_session(space_id=None):
        calls.append(space_id)
        return session

    monkeypatch.setattr("app.core.space_registry.new_space_session", _new_session)
    am._persist_batch(
        [
            {
                "_space_id": SPACE_ID,
                "user_id": 3,
                "username": "local_admin_1",
                "endpoint": "/api/v1/data-sync/export",
                "method": "POST",
                "response_status": 200,
                "response_time_ms": 5,
                "ip_address": "127.0.0.1",
                "user_agent": "pytest",
            }
        ]
    )

    assert calls == [SPACE_ID]
    session.add_all.assert_called_once()
    session.close.assert_called_once_with()


def test_audit_user_id_cache_is_space_scoped(monkeypatch):
    from app.core import audit_middleware as am

    cache = {}
    default_db = MagicMock()
    default_db.query.return_value.filter.return_value.first.return_value = (7,)
    space_db = MagicMock()
    space_db.query.return_value.filter.return_value.first.return_value = (7,)
    monkeypatch.setattr(am, "_USER_ID_CACHE", cache)
    monkeypatch.setattr("app.core.database.SessionLocal", lambda: default_db)
    monkeypatch.setattr("app.core.space_registry.new_space_session", lambda: space_db)

    assert am._lookup_user_id("same-name") == 7
    with current_space(SPACE_ID):
        assert am._lookup_user_id("same-name") == 7

    assert default_db.query.call_count == 1
    assert space_db.query.call_count == 1
    assert "same-name" in cache
    assert (SPACE_ID, "same-name") in cache


def test_org_policy_cache_is_space_scoped(monkeypatch):
    from app.middleware import org_module_policy_gate as gate

    calls = []
    monkeypatch.setattr(
        gate,
        "load_policy_edit_mode",
        lambda _db, org_id, module: calls.append((org_id, module)) or "disabled",
    )
    gate.clear_policy_cache()
    try:
        db = object()
        assert gate.load_policy_edit_mode_cached(db, 1, "projects") == "disabled"
        assert gate.load_policy_edit_mode_cached(db, 1, "projects") == "disabled"
        assert len(calls) == 1
        with current_space(SPACE_ID):
            assert gate.load_policy_edit_mode_cached(db, 1, "projects") == "disabled"
        assert len(calls) == 2
    finally:
        gate.clear_policy_cache()


def test_error_report_session_helper_uses_active_space_session(monkeypatch):
    from app.api.v1.system import error_report

    sentinel = object()
    monkeypatch.setattr(error_report, "new_space_session", lambda: sentinel)
    with current_space(SPACE_ID):
        assert error_report._session_for_current_space() is sentinel


def test_dashboard_session_and_cache_key_are_space_scoped(monkeypatch):
    import app.api.v1.data.data.dashboard as dashboard

    sentinel = object()
    monkeypatch.setattr(dashboard, "new_space_session", lambda: sentinel)
    with current_space(SPACE_ID):
        assert dashboard._session_for_current_space() is sentinel
        assert dashboard._scoped_cache_key("dashboard_summary:1") == f"{SPACE_ID}:dashboard_summary:1"


@pytest.mark.asyncio
async def test_write_grant_guard_uses_active_space_session(monkeypatch):
    from app.core import grant_guard

    session = MagicMock()
    monkeypatch.setattr("app.core.space_registry.new_space_session", lambda: session)
    monkeypatch.setattr(grant_guard, "current_mode", lambda: "shadow")
    monkeypatch.setattr(grant_guard, "is_write_method", lambda _method: True)
    monkeypatch.setattr(grant_guard, "is_exempt", lambda _path: False)
    monkeypatch.setattr(grant_guard, "is_read_only_post", lambda _request: False)
    monkeypatch.setattr(grant_guard, "resolve_user", lambda _request, _db: None)

    request = SimpleNamespace(method="POST", url=SimpleNamespace(path="/api/v1/test"), scope={})
    with current_space(SPACE_ID):
        await grant_guard.enforce_write_grant(request)

    session.close.assert_called_once_with()


def test_system_config_short_session_is_space_scoped(monkeypatch):
    from app.services import system_config_service as cfg

    sentinel = object()
    monkeypatch.setattr("app.core.space_registry.new_space_session", lambda: sentinel)

    with current_space(SPACE_ID):
        assert cfg._config_session() is sentinel


def test_school_uploads_base_is_space_scoped(tmp_path, monkeypatch):
    from app.api.v1 import school
    from app.core.config import settings

    monkeypatch.setattr(settings, "SPACES_DIR", str(tmp_path))
    default_base = school._school_uploads_base()
    with current_space(SPACE_ID):
        assert Path(school._school_uploads_base()) == tmp_path / SPACE_ID / "uploads"
    assert Path(default_base) == Path(settings.UPLOAD_DIR)


def test_backup_public_dir_guard_recognizes_active_space_uploads(tmp_path, monkeypatch):
    from app.api.v1.system import backup
    from app.core.config import settings

    monkeypatch.setattr(settings, "SPACES_DIR", str(tmp_path))
    with current_space(SPACE_ID):
        candidate = str(tmp_path / SPACE_ID / "uploads" / "sensitive.zip")
        assert backup._is_public_web_dir(candidate) is True


def test_audit_persist_close_error_is_swallowed(monkeypatch):
    from app.core import audit_middleware as am

    session = MagicMock()
    session.close.side_effect = RuntimeError("close failed")
    monkeypatch.setattr("app.core.space_registry.new_space_session", lambda _space: session)
    monkeypatch.setattr(am, "safe_commit", lambda _db: None)

    am._persist_batch(
        [
            {
                "_space_id": SPACE_ID,
                "endpoint": "/api/v1/files/upload",
                "method": "POST",
            }
        ]
    )
    session.close.assert_called_once_with()


@pytest.mark.asyncio
async def test_avatar_upload_writes_to_active_space_uploads(tmp_path, monkeypatch):
    import io

    from fastapi import UploadFile

    from app.api.v1.auth import users as users_mod
    from app.core.config import settings

    monkeypatch.setattr(settings, "SPACES_DIR", str(tmp_path))
    user = SimpleNamespace(id=1, avatar=None, is_shadow_admin=False)
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = user
    monkeypatch.setattr(users_mod, "safe_commit", lambda _db: None)
    avatar = UploadFile(
        file=io.BytesIO(b"\x89PNG\r\n\x1a\n"),
        filename="a.png",
        headers={"content-type": "image/png"},
    )

    with current_space(SPACE_ID):
        result = await users_mod.upload_avatar(
            1, avatar, SimpleNamespace(id=1, is_superuser=True), db
        )

    assert result["code"] == 200
    assert result["avatar_url"].startswith("/uploads/avatars/")
    stored = list((tmp_path / SPACE_ID / "uploads" / "avatars").iterdir())
    assert len(stored) == 1 and stored[0].read_bytes().startswith(b"\x89PNG")


@pytest.mark.asyncio
async def test_policy_file_upload_writes_to_active_space_uploads(tmp_path, monkeypatch):
    """政策附件上传（含表单直传）不能写到默认空间的上传目录。"""
    import io

    from fastapi import UploadFile

    from app.api.v1 import policy as policy_mod
    from app.core.config import settings

    monkeypatch.setattr(settings, "SPACES_DIR", str(tmp_path))
    policy = SimpleNamespace(id=1, file_path=None, file_size=0, file_type=None)
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = policy
    monkeypatch.setattr(policy_mod, "require_policy_operator_role", lambda _user: None)
    monkeypatch.setattr(policy_mod, "_assert_policy_writable", lambda _p, _u: None)
    monkeypatch.setattr(policy_mod, "safe_commit", lambda _db: None)
    upload = UploadFile(file=io.BytesIO(b"%PDF-1.7 notice"), filename="notice.pdf")

    with current_space(SPACE_ID):
        response = await policy_mod.upload_policy_file(
            1, upload, SimpleNamespace(id=1, is_superuser=True), db
        )

    stored = Path(policy.file_path)
    assert response["message"] == "上传成功"
    assert stored.parent == tmp_path / SPACE_ID / "uploads" / "policies"
    assert stored.read_bytes() == b"%PDF-1.7 notice"
    assert policy.file_size == len(b"%PDF-1.7 notice")


def test_map_distances_cache_key_is_space_scoped():
    from app.api.v1 import map as map_mod

    assert map_mod._distances_cache_key(7) == "map_distances:7"
    with current_space(SPACE_ID):
        assert map_mod._distances_cache_key(7) == f"map_distances:{SPACE_ID}:7"
