"""v1.19.12：已禁用特性统一返回 403 + 中文说明 + 审计。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.api.v1 import machine_code as machine_code_module
from app.core.disabled_features import (
    DISABLED_FEATURE_ACTION,
    FEATURE_ADMIN_RESTORE,
    FEATURE_LABELS,
    FEATURE_MACHINE_CODE_ORGANIZATION,
    FEATURE_OFFLINE_MAP_DOWNLOAD,
    raise_feature_disabled,
)
from app.models.audit import AuditLog
from app.models.control import ControlAuditLog

ORG_DETAIL = machine_code_module._ORG_PASS_CODE_DISABLED_DETAIL


@pytest.fixture
def control_db(tmp_path, monkeypatch):
    """把控制面指向临时库，并确保 control_audit_logs 表存在。"""
    from app.core import control_db as control_db_module
    from app.core.config import settings

    url = f"sqlite:///{(tmp_path / 'control.db').as_posix()}"
    monkeypatch.setattr(settings, "CONTROL_DATABASE_URL", url)
    control_db_module.reset_control_db()
    control_db_module.init_control_db()
    try:
        yield url
    finally:
        control_db_module.reset_control_db()


def _business_logs():
    from app.core.database import SessionLocal

    db = SessionLocal()
    try:
        rows = db.query(AuditLog).filter(AuditLog.action == DISABLED_FEATURE_ACTION).all()
        for row in rows:
            db.expunge(row)
        return rows
    finally:
        db.close()


def _control_logs():
    from app.core.control_db import control_session

    with control_session() as db:
        rows = db.query(ControlAuditLog).filter(ControlAuditLog.action == DISABLED_FEATURE_ACTION).all()
        for row in rows:
            db.expunge(row)
        return rows


def _request(client, method: str, path: str, body):
    if body is None:
        return client.request(method.upper(), path)
    return client.request(method.upper(), path, json=body)


DISABLED_ENDPOINTS = [
    pytest.param(
        "post",
        "/api/v1/system/admin/restore?filename=backup_2026_01_01.db",
        None,
        FEATURE_ADMIN_RESTORE,
        ("已停用", "备份管理", "密钥指纹"),
        None,
        id="admin-restore",
    ),
    pytest.param(
        "post",
        "/api/v1/offline-map/download",
        None,
        FEATURE_OFFLINE_MAP_DOWNLOAD,
        ("不支持在线抓取瓦片", "map/tiles/import"),
        None,
        id="offline-map-download",
    ),
    pytest.param(
        "get",
        "/api/v1/machine-code/organization/1/verification-code",
        None,
        FEATURE_MACHINE_CODE_ORGANIZATION,
        ("组织通行码功能已停用", "机器码获取"),
        ORG_DETAIL,
        id="org-verification-code",
    ),
    pytest.param(
        "post",
        "/api/v1/machine-code/organization/create",
        {"organization_id": 1, "verification_code": "ABC123"},
        FEATURE_MACHINE_CODE_ORGANIZATION,
        ("组织通行码功能已停用", "机器码获取"),
        ORG_DETAIL,
        id="org-pass-code-create",
    ),
    pytest.param(
        "get",
        "/api/v1/machine-code/organization/list?page=1&page_size=20",
        None,
        FEATURE_MACHINE_CODE_ORGANIZATION,
        ("组织通行码功能已停用", "机器码获取"),
        ORG_DETAIL,
        id="org-pass-code-list",
    ),
    pytest.param(
        "get",
        "/api/v1/machine-code/organization/export",
        None,
        FEATURE_MACHINE_CODE_ORGANIZATION,
        ("组织通行码功能已停用", "机器码获取"),
        ORG_DETAIL,
        id="org-pass-code-export",
    ),
    pytest.param(
        "delete",
        "/api/v1/machine-code/organization/1",
        None,
        FEATURE_MACHINE_CODE_ORGANIZATION,
        ("组织通行码功能已停用", "机器码获取"),
        ORG_DETAIL,
        id="org-pass-code-delete",
    ),
]


@pytest.mark.parametrize(
    "method,path,body,feature_key,fragments,exact_detail", DISABLED_ENDPOINTS
)
def test_disabled_endpoint_returns_403_chinese_and_audits(
    auth_client, control_db, method, path, body, feature_key, fragments, exact_detail
):
    response = _request(auth_client, method, path, body)
    assert response.status_code == 403, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, str) and detail
    assert any("\u4e00" <= ch <= "\u9fff" for ch in detail)
    for fragment in fragments:
        assert fragment in detail
    if exact_detail is not None:
        assert detail == exact_detail

    business = _business_logs()
    assert len(business) == 1
    log = business[0]
    assert log.action == DISABLED_FEATURE_ACTION
    assert log.resource_type == "disabled_feature"
    assert log.resource_id == feature_key
    assert log.user_id == 1
    assert log.username == "admin"
    assert log.level == "warning"
    assert log.new_value["feature_key"] == feature_key
    assert log.new_value["feature_name"] == FEATURE_LABELS[feature_key]
    assert log.new_value["detail"] == detail
    assert log.new_value["status_code"] == 403

    control = _control_logs()
    assert len(control) == 1
    row = control[0]
    assert row.action == DISABLED_FEATURE_ACTION
    assert row.target_type == "feature"
    assert row.target_id == feature_key
    assert row.actor_user_id == 1
    assert row.actor_username == "admin"
    assert row.actor_space_id == "default"
    assert row.detail == detail


@pytest.mark.parametrize(
    "method,path,body,feature_key,fragments,exact_detail", DISABLED_ENDPOINTS
)
def test_disabled_endpoint_still_requires_admin(
    client_with_regular_user_auth,
    control_db,
    method,
    path,
    body,
    feature_key,
    fragments,
    exact_detail,
):
    response = _request(client_with_regular_user_auth, method, path, body)
    assert response.status_code == 403, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, str) and detail
    assert detail != ORG_DETAIL
    # 非管理员在权限检查处被拒，不应写出「已停用」审计。
    assert _business_logs() == []
    assert _control_logs() == []


@pytest.mark.parametrize(
    "method,path,body,feature_key,fragments,exact_detail", DISABLED_ENDPOINTS
)
def test_disabled_endpoint_requires_login(
    client, control_db, method, path, body, feature_key, fragments, exact_detail
):
    response = _request(client, method, path, body)
    assert response.status_code == 401, response.text
    assert _business_logs() == []
    assert _control_logs() == []


def test_helper_without_user_or_db_still_audits_anonymously(client, control_db):
    key = "v11912_helper_anonymous"
    with pytest.raises(HTTPException) as exc_info:
        raise_feature_disabled(None, key, "匿名调用也要留痕")
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "匿名调用也要留痕"

    business = _business_logs()
    assert len(business) == 1
    assert business[0].user_id is None
    assert business[0].username is None
    assert business[0].resource_id == key
    assert business[0].new_value["detail"] == "匿名调用也要留痕"

    control = _control_logs()
    assert len(control) == 1
    assert control[0].actor_user_id is None
    assert control[0].actor_username is None
    assert control[0].target_id == key
    assert control[0].detail == "匿名调用也要留痕"


def test_helper_uses_audit_context_user_and_request_ip(client, control_db):
    from app.middleware import audit_context

    audit_context.set_current_user(77)
    try:
        with pytest.raises(HTTPException) as exc_info:
            raise_feature_disabled(
                None,
                "v11912_helper_context",
                "上下文用户",
                request=SimpleNamespace(client=SimpleNamespace(host="10.1.2.3")),
            )
    finally:
        audit_context.set_current_user(None)
    assert exc_info.value.status_code == 403

    business = _business_logs()
    assert len(business) == 1
    assert business[0].user_id == 77
    assert business[0].user_ip == "10.1.2.3"
    control = _control_logs()
    assert len(control) == 1
    assert control[0].actor_user_id == 77
    assert control[0].ip_address == "10.1.2.3"


def test_helper_still_raises_403_when_business_audit_fails(client, control_db):
    with patch("app.utils.audit_logger.AuditLogger.log", side_effect=RuntimeError("db down")):
        with pytest.raises(HTTPException) as exc_info:
            raise_feature_disabled(None, "v11912_helper_audit_failure", "审计失败仍拒绝")
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "审计失败仍拒绝"
    assert _control_logs()[0].target_id == "v11912_helper_audit_failure"


def test_preserved_machine_code_endpoints_still_work(auth_client, control_db):
    svc = MagicMock()
    svc.get_machine_code.return_value = "MACHINE-TEST"
    svc.get_machine_info.return_value = {"hostname": "test"}
    with patch("app.api.v1.machine_code.MachineCodeService", return_value=svc):
        response = auth_client.get("/api/v1/machine-code/get-machine-code")
    assert response.status_code == 200
    assert response.json()["data"]["machine_code"] == "MACHINE-TEST"

    with patch("app.api.v1.machine_code.MachineCodeService", return_value=svc):
        response = auth_client.get("/api/v1/machine-code/machine-info")
    assert response.status_code == 200
    assert response.json()["data"] == {"hostname": "test"}

    with patch("app.api.v1.machine_code.MachineCodeService") as service_cls:
        service_cls.return_value.list_machine_codes.return_value = ([], 0)
        response = auth_client.get("/api/v1/machine-code/admin/list")
    assert response.status_code == 200
    assert response.json()["code"] == 200

    with patch("app.api.v1.machine_code.check_rate_limit", new=AsyncMock(return_value=True)), patch(
        "app.api.v1.machine_code.RecoveryCodeService.check", return_value=True
    ):
        response = auth_client.post(
            "/api/v1/machine-code/verify-machine-code",
            json={"machine_code": "MACHINE-TEST", "verification_code": "CODE0001"},
        )
    assert response.status_code == 200
    assert response.json()["data"]["is_valid"] is True


def test_disabled_org_routes_still_registered_and_core_routes_kept():
    from app.main import app

    paths = {getattr(route, "path", "") for route in app.routes}
    for suffix in (
        "/machine-code/organization/{org_id}/verification-code",
        "/machine-code/organization/create",
        "/machine-code/organization/list",
        "/machine-code/organization/export",
        "/machine-code/organization/{pass_code_id}",
    ):
        assert any(path.endswith(suffix) for path in paths), suffix
    for suffix in (
        "/machine-code/get-machine-code",
        "/machine-code/verify-machine-code",
        "/machine-code/recovery-code",
        "/machine-code/machine-info",
    ):
        assert any(path.endswith(suffix) for path in paths), suffix
