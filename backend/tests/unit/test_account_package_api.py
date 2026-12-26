"""账号包 API 集成：超管导出/下载/列表、pristine 预览/确认。"""
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.core.database import get_db
from app.core.grant_signing import generate_keypair
from app.core.security import get_current_user, get_password_hash
from app.main import app
from app.models.base import Base
from app.models.organization import Organization
from app.models.user import User
from app.services.account_package_service import AccountPackageService
from app.services.machine_code_service import MachineCodeService
from app.utils.audit_logger import AuditLogger


def _db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)()


@pytest.fixture
def api_env(tmp_path, monkeypatch):
    priv, pub = generate_keypair()
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_ENABLED", True)
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_SIGNING_KEY", priv)
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_PUBKEY", pub)
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_KDF_ITERATIONS", 310_000)
    # P4：本文件验证错误码映射，不验证限流；关闭速率闸门避免连续失败请求被 429 打断。
    # 锁定/速率行为由 test_account_package_rate_limit.py 专门覆盖。
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_ATTEMPT_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(AccountPackageService, "package_dir", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(MachineCodeService, "get_machine_code", staticmethod(lambda: "MC-API-123"))
    monkeypatch.setattr("app.api.v1.account_package._client_is_loopback", lambda request: True)
    return tmp_path


def _use_db(db, user):
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: user


def _org(db, code="520000", name="州局", parent=None, level="1"):
    org = Organization(code=code, name=name, parent_id=getattr(parent, "id", None), level=level, is_active=True)
    db.add(org); db.commit(); db.refresh(org)
    return org


def test_export_download_list_revoke(client, api_env):
    source = _db()
    root = _org(source)
    _org(source, "520100", "市局", root, "2")
    admin = SimpleNamespace(id=1, username="root", role="super_admin", is_superuser=True, organization_id=root.id)
    _use_db(source, admin)
    try:
        body = {
            "organization_code": "520100", "organization_name": "市局", "parent_code": "520000",
            "admin_username": "api_admin", "admin_full_name": "管理员",
            "target_machine_code": "MC-API-123", "package_password": "passw0rd-pass",
            "grants": {"projects": "edit"}, "valid_days": 7,
            "accounts": [{"username": "api_admin", "full_name": "管理员", "role": "admin", "data_scope": "org"}],
        }
        r = client.post("/api/v1/account-packages/export", json=body)
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert data["accounts"][0]["one_time_password"]
        assert data["authorization"]["page_count"] == 1
        assert data["authorization"]["module_count"] == 1
        pid = data["package_id"]

        assert client.get(f"/api/v1/account-packages/{pid}/download").status_code == 200
        listed = client.get("/api/v1/account-packages")
        assert listed.status_code == 200 and listed.json()["data"]["total"] == 1
        revoked = client.post(f"/api/v1/account-packages/{pid}/revoke", json={"reason": "test"})
        assert revoked.status_code == 200
        assert revoked.json()["data"]["state"] == "revoked"
    finally:
        app.dependency_overrides.clear()


def test_export_long_term_validity(client, api_env):
    source = _db()
    root = _org(source)
    _org(source, "520100", "市局", root, "2")
    admin = SimpleNamespace(id=1, username="root", role="super_admin", is_superuser=True, organization_id=root.id)
    _use_db(source, admin)
    try:
        body = {
            "organization_code": "520100", "organization_name": "市局", "parent_code": "520000",
            "admin_username": "long_admin", "admin_full_name": "长期管理员",
            "target_machine_code": "MC-API-123", "package_password": "passw0rd-pass",
            "grants": {"projects": "view"}, "valid_days": 0,
        }
        r = client.post("/api/v1/account-packages/export", json=body)
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert data["expires_at"] is None

        listed = client.get("/api/v1/account-packages")
        assert listed.status_code == 200
        assert listed.json()["data"]["items"][0]["expires_at"] is None
    finally:
        app.dependency_overrides.clear()


def test_pristine_preview_confirm(client, api_env):
    source = _db()
    root = _org(source)
    _org(source, "520100", "市局", root, "2")
    admin = SimpleNamespace(id=1, username="root", role="super_admin", is_superuser=True, organization_id=root.id)
    _use_db(source, admin)
    r = client.post("/api/v1/account-packages/export", json={
        "organization_code": "520100", "organization_name": "市局", "parent_code": "520000",
        "admin_username": "p_admin", "admin_full_name": "管理员",
        "target_machine_code": "MC-API-123", "package_password": "passw0rd-pass",
        "grants": {"projects": "view"},
    })
    assert r.status_code == 200, r.text
    pid = r.json()["data"]["package_id"]
    raw = (api_env / f"account-package-{pid}.apkg").read_bytes()

    target = _db()
    _org(target, "520000")
    app.dependency_overrides[get_db] = lambda: target
    app.dependency_overrides.pop(get_current_user, None)
    try:
        files = {"file": ("pkg.apkg", raw, "application/octet-stream")}
        preview = client.post("/api/v1/account-packages/preview", files=files, data={"password": "passw0rd-pass"})
        assert preview.status_code == 200, preview.text
        assert preview.json()["data"]["admin"]["username"] == "p_admin"
        confirm = client.post("/api/v1/account-packages/confirm", files=files, data={"password": "passw0rd-pass"})
        assert confirm.status_code == 200, confirm.text
        assert confirm.json()["data"]["users"][0]["username"] == "p_admin"
    finally:
        app.dependency_overrides.clear()


def test_initialized_login_import_then_login_and_force_change_password(client, api_env):
    """闭环：已初始化机器登录页匿名导入 → 初始密码登录 → 强制改密 → 新密码登录。"""
    source = _db()
    root = _org(source)
    _org(source, "520100", "市局", root, "2")
    admin = SimpleNamespace(id=1, username="root", role="super_admin", is_superuser=True, organization_id=root.id)
    _use_db(source, admin)
    r = client.post("/api/v1/account-packages/export", json={
        "organization_code": "520100", "organization_name": "市局", "parent_code": "520000",
        "admin_username": "e2e_admin", "admin_full_name": "闭环管理员",
        "target_machine_code": "MC-API-123", "package_password": "passw0rd-pass",
        "grants": {"projects": "view"},
    })
    assert r.status_code == 200, r.text
    exported = r.json()["data"]
    pid = exported["package_id"]
    initial_password = exported["accounts"][0]["one_time_password"]
    raw = (api_env / f"account-package-{pid}.apkg").read_bytes()

    # 目标机不是全新机器：已有本地管理员 + 同名单位（同机再次导入的典型现场）。
    target = _db()
    _org(target, "520000")
    _org(target, "520100", "市局", None, "2")
    target.add(User(
        username="local_admin",
        hashed_password=get_password_hash("Local#Admin2026"),
        role="super_admin",
        is_superuser=True,
        is_active=True,
        must_change_password=False,
    ))
    target.commit()
    app.dependency_overrides[get_db] = lambda: target
    app.dependency_overrides.pop(get_current_user, None)
    try:
        files = {"file": ("pkg.apkg", raw, "application/octet-stream")}
        preview = client.post("/api/v1/account-packages/preview", files=files, data={"password": "passw0rd-pass"})
        assert preview.status_code == 200, preview.text
        preview_data = preview.json()["data"]
        assert preview_data["signer_trusted"] is True
        assert preview_data["organization_exists"] is True

        confirm = client.post("/api/v1/account-packages/confirm", files=files, data={"password": "passw0rd-pass"})
        assert confirm.status_code == 200, confirm.text
        confirmed = confirm.json()["data"]
        assert confirmed["organization_created"] is False
        assert confirmed["users"][0]["username"] == "e2e_admin"

        login = client.post("/api/v1/auth/login", json={"username": "e2e_admin", "password": initial_password})
        assert login.status_code == 200, login.text
        login_body = login.json()
        assert login_body["must_change_password"] is True
        token = login_body["data"]["access_token"]
        user_id = login_body["data"]["user"]["id"]

        changed = client.put(
            f"/api/v1/users/{user_id}/password",
            json={"old_password": initial_password, "new_password": "Changed#Pass2026"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert changed.status_code == 200, changed.text

        old_login = client.post("/api/v1/auth/login", json={"username": "e2e_admin", "password": initial_password})
        assert old_login.status_code == 401
        new_login = client.post("/api/v1/auth/login", json={"username": "e2e_admin", "password": "Changed#Pass2026"})
        assert new_login.status_code == 200, new_login.text
        assert new_login.json()["must_change_password"] is False
    finally:
        app.dependency_overrides.clear()


def test_export_error_paths_and_download_missing(client, api_env):
    source = _db(); root = _org(source)
    admin = SimpleNamespace(id=1, username="root", role="super_admin", is_superuser=True, organization_id=root.id)
    _use_db(source, admin)
    try:
        # 功能关闭
        settings.ACCOUNT_PACKAGE_ENABLED = False
        r = client.post("/api/v1/account-packages/export", json={
            "organization_code": "520100", "admin_username": "u", "admin_full_name": "u",
            "target_machine_code": "MC-API-123", "package_password": "passw0rd-pass",
        })
        assert r.status_code == 403 and r.json()["detail"]["code"] == "AP_DISABLED"
        settings.ACCOUNT_PACKAGE_ENABLED = True
        # 弱口令
        r = client.post("/api/v1/account-packages/export", json={
            "organization_code": "520100", "admin_username": "u", "admin_full_name": "u",
            "target_machine_code": "MC-API-123", "package_password": "short",
        })
        assert r.status_code == 422
        # 组织不存在
        r = client.post("/api/v1/account-packages/export", json={
            "organization_code": "520100", "admin_username": "u", "admin_full_name": "u",
            "target_machine_code": "MC-API-123", "package_password": "passw0rd-pass",
        })
        assert r.status_code == 404
        assert client.get("/api/v1/account-packages/not-a-uuid/download").status_code == 400
        assert client.get("/api/v1/account-packages/11111111-1111-1111-1111-111111111111/download").status_code == 404
        assert client.post("/api/v1/account-packages/11111111-1111-1111-1111-111111111111/revoke", json={}).status_code == 404
    finally:
        settings.ACCOUNT_PACKAGE_ENABLED = True
        app.dependency_overrides.clear()


def test_admin_list_and_preview_errors(client, api_env, monkeypatch):
    db = _db(); org = _org(db)
    admin = SimpleNamespace(id=2, username="admin", role="admin", is_superuser=False, organization_id=org.id)
    _use_db(db, admin)
    try:
        listed = client.get("/api/v1/account-packages")
        assert listed.status_code == 200
        receipts = client.get("/api/v1/account-packages/receipts?limit=1&offset=0")
        assert receipts.status_code == 200
        payload = receipts.json()["data"]
        assert payload["limit"] == 1
        assert payload["offset"] == 0
        assert payload["total"] == 0
        assert payload["items"] == []
    finally:
        app.dependency_overrides.clear()

    # 非回环匿名预览
    monkeypatch.setattr("app.api.v1.account_package._client_is_loopback", lambda request: False)
    files = {"file": ("pkg.apkg", b"bad", "application/octet-stream")}
    assert client.post("/api/v1/account-packages/preview", files=files, data={"password": "x"}).status_code == 403

    # 超过大小上限
    monkeypatch.setattr("app.api.v1.account_package._client_is_loopback", lambda request: True)
    monkeypatch.setattr("app.api.v1.account_package.MAX_PACKAGE_BYTES", 1)
    assert client.post("/api/v1/account-packages/preview", files=files, data={"password": "x"}).status_code == 413

def test_authorization_catalog_and_can_issue_routes(client, api_env):
    db = _db()
    root = _org(db)
    admin = SimpleNamespace(id=1, username="root", role="admin", is_superuser=True, organization_id=root.id)
    _use_db(db, admin)
    try:
        catalog = client.get("/api/v1/account-packages/authorization-catalog")
        assert catalog.status_code == 200, catalog.text
        data = catalog.json()["data"]
        assert len(data["pages"]) == 54
        assert len(data["modules"]) == 33  # 含 B4 新增 units 模块
        assert data["catalog_version"]

        status = client.get("/api/v1/account-packages/can-issue")
        assert status.status_code == 200, status.text
        info = status.json()["data"]
        assert info["can_issue"] is True
        assert info["enabled"] is True
        assert info["signing_key_configured"] is True

        non_super = SimpleNamespace(id=3, username="admin2", role="admin", is_superuser=False, organization_id=root.id)
        app.dependency_overrides[get_current_user] = lambda: non_super
        blocked = client.get("/api/v1/account-packages/can-issue")
        assert blocked.status_code == 200, blocked.text
        assert blocked.json()["data"]["can_issue"] is False
        assert blocked.json()["data"]["reason_code"] == "AP_FORBIDDEN"
    finally:
        app.dependency_overrides.clear()


def test_export_audit_records_authorization_summary(client, api_env, monkeypatch):
    db = _db()
    root = _org(db)
    _org(db, "520100", "市局", root, "2")
    admin = SimpleNamespace(id=1, username="root", role="super_admin", is_superuser=True, organization_id=root.id)
    _use_db(db, admin)
    captured = []
    monkeypatch.setattr(AuditLogger, "log", staticmethod(lambda **kwargs: captured.append(kwargs)))
    try:
        body = {
            "organization_code": "520100", "organization_name": "市局", "parent_code": "520000",
            "admin_username": "audit_admin", "admin_full_name": "管理员",
            "target_machine_code": "MC-API-123", "package_password": "passw0rd-pass",
            "grants": {"projects": "edit"},
        }
        response = client.post("/api/v1/account-packages/export", json=body)
        assert response.status_code == 200, response.text
    finally:
        app.dependency_overrides.clear()
    details = captured[-1]["details"]
    assert details["target_org"] == "520100"
    assert details["target_machine_code"] == "MC-API-123"
    assert details["account_count"] == 1
    assert details["page_count"] == 1
    assert details["edit_page_count"] == 1
    assert details["module_count"] == 1
    assert len(details["digest"]) == 64


def test_can_issue_reports_disabled_and_missing_key(client, api_env, monkeypatch):
    db = _db()
    root = _org(db)
    admin = SimpleNamespace(id=1, username="root", role="super_admin", is_superuser=True, organization_id=root.id)
    _use_db(db, admin)
    try:
        monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_ENABLED", False)
        disabled = client.get("/api/v1/account-packages/can-issue").json()["data"]
        assert disabled["can_issue"] is False
        assert disabled["reason_code"] == "AP_DISABLED"

        monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_ENABLED", True)
        monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_SIGNING_KEY", "")
        auto = client.get("/api/v1/account-packages/can-issue").json()["data"]
        assert auto["can_issue"] is True
        assert auto["reason_code"] is None
        assert auto["signing_key_configured"] is True
        assert auto["signing_fingerprint"]
    finally:
        app.dependency_overrides.clear()

def test_signing_key_management_endpoints(client, api_env, monkeypatch):
    monkeypatch.setenv("RUNTIME_SECRETS_FILE", str(api_env / "runtime_secrets.json"))
    db = _db()
    root = _org(db)
    superuser = SimpleNamespace(id=1, username="root", role="super_admin", is_superuser=True, organization_id=root.id)
    _use_db(db, superuser)
    try:
        status = client.get("/api/v1/account-packages/signing-keys")
        assert status.status_code == 200, status.text
        info = status.json()["data"]
        assert info["ready"] is True
        assert info["public_key"]
        assert info["fingerprint"]
        assert info["trusted_keys"] == []

        _other_priv, other_pub = generate_keypair()
        added = client.post("/api/v1/account-packages/signing-keys/trusted", json={"public_key": other_pub})
        assert added.status_code == 200, added.text
        fingerprint = added.json()["data"]["fingerprint"]
        assert added.json()["data"]["trusted_keys"][0]["fingerprint"] == fingerprint

        removed = client.delete(f"/api/v1/account-packages/signing-keys/trusted/{fingerprint}")
        assert removed.status_code == 200, removed.text
        assert removed.json()["data"]["trusted_keys"] == []

        invalid = client.post(
            "/api/v1/account-packages/signing-keys/trusted", json={"public_key": "z" * 64}
        )
        assert invalid.status_code == 400, invalid.text
        assert invalid.json()["detail"]["code"] == "AP_INVALID_PUBLIC_KEY"
        missing = client.delete("/api/v1/account-packages/signing-keys/trusted/0000-1111")
        assert missing.status_code == 404, missing.text
        assert missing.json()["detail"]["code"] == "AP_NOT_FOUND"

        # 普通管理员可以查看密钥信息，但改信任列表仅超管。
        normal = SimpleNamespace(id=2, username="normal", role="admin", is_superuser=False, organization_id=root.id)
        app.dependency_overrides[get_current_user] = lambda: normal
        assert client.get("/api/v1/account-packages/signing-keys").status_code == 200
        assert client.post(
            "/api/v1/account-packages/signing-keys/trusted", json={"public_key": other_pub}
        ).status_code == 403
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
            id=3, username="viewer", role="user", is_superuser=False, organization_id=root.id
        )
        assert client.get("/api/v1/account-packages/signing-keys").status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_can_issue_reports_signing_key_error(client, api_env, monkeypatch):
    from app.core import account_package_keys

    db = _db()
    root = _org(db)
    admin = SimpleNamespace(id=1, username="root", role="super_admin", is_superuser=True, organization_id=root.id)
    _use_db(db, admin)

    def _boom(**kwargs):
        raise account_package_keys.AccountPackageKeyError("secrets dir unwritable")

    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_ENABLED", True)
    monkeypatch.setattr(account_package_keys, "signing_key_info", _boom)
    try:
        data = client.get("/api/v1/account-packages/can-issue").json()["data"]
        assert data["can_issue"] is False
        assert data["reason_code"] == "AP_SIGNING_MISSING"
        assert "写入权限" in data["reason"]
    finally:
        app.dependency_overrides.clear()


def test_confirm_ignores_legacy_factory_password_field(client, api_env):
    """旧客户端仍可能提交 factory_admin_password；服务端必须忽略且不动本机超管。

    2026-11-29 规则调整：导入只建包内账号，不再要求/接受本机超管新密码，
    也不会让出厂口令失效（升级兼容：旧前端提交该字段仍返回成功）。
    """
    from app.core.constants import FACTORY_ADMIN_PASSWORD, FACTORY_ADMIN_USERNAME
    from app.core.security import get_password_hash, verify_password
    from app.models.user import User

    source = _db()
    root = _org(source)
    _org(source, "520100", "市局", root, "2")
    admin = SimpleNamespace(id=1, username="root", role="super_admin", is_superuser=True, organization_id=root.id)
    _use_db(source, admin)
    exported = client.post("/api/v1/account-packages/export", json={
        "organization_code": "520100", "organization_name": "市局", "parent_code": "520000",
        "admin_username": "legacy_admin", "admin_full_name": "管理员",
        "target_machine_code": "MC-API-123", "package_password": "passw0rd-pass",
        "grants": {"projects": "view"},
    })
    assert exported.status_code == 200, exported.text
    pid = exported.json()["data"]["package_id"]

    target = _db()
    _org(target, "520000")
    factory_admin = User(
        username=FACTORY_ADMIN_USERNAME,
        hashed_password=get_password_hash(FACTORY_ADMIN_PASSWORD),
        role="super_admin",
        is_superuser=True,
        is_active=True,
        must_change_password=True,
    )
    target.add(factory_admin)
    target.commit()

    app.dependency_overrides[get_db] = lambda: target
    app.dependency_overrides.pop(get_current_user, None)
    try:
        raw = (api_env / f"account-package-{pid}.apkg").read_bytes()
        files = {"file": ("pkg.apkg", raw, "application/octet-stream")}
        confirmed = client.post(
            "/api/v1/account-packages/confirm",
            files=files,
            data={
                "password": "passw0rd-pass",
                # 旧前端字段：服务端已无此参数，FastAPI 会忽略未声明的表单字段
                "factory_admin_password": "Legacy#Pass2026",
            },
        )
        assert confirmed.status_code == 200, confirmed.text
        body = confirmed.json()["data"]
        assert "factory_admin_rotated" not in body
        assert "factory_admin_password" not in confirmed.text
        assert FACTORY_ADMIN_PASSWORD not in confirmed.text
    finally:
        app.dependency_overrides.clear()

    target.refresh(factory_admin)
    assert verify_password(FACTORY_ADMIN_PASSWORD, factory_admin.hashed_password) is True
    assert verify_password("Legacy#Pass2026", factory_admin.hashed_password) is False
    assert factory_admin.must_change_password is True


def test_export_authorization_error_maps_to_400(client, api_env):
    source = _db()
    root = _org(source)
    _org(source, "520100", "市局", root, "2")
    admin = SimpleNamespace(id=1, username="root", role="super_admin", is_superuser=True, organization_id=root.id)
    _use_db(source, admin)
    try:
        r = client.post("/api/v1/account-packages/export", json={
            "organization_code": "520100", "organization_name": "市局", "parent_code": "520000",
            "admin_username": "api_admin", "admin_full_name": "管理员",
            "target_machine_code": "MC-API-123", "package_password": "passw0rd-pass",
            "grants": {"not-a-page": "view"},
        })
        assert r.status_code == 400, r.text
        assert r.json()["detail"]["code"] == "AP_GRANT_INVALID"
    finally:
        app.dependency_overrides.clear()


def test_receipts_are_scoped_to_non_super_admin_org(client, api_env):
    from app.models.account_package import AccountPackageReceipt

    db = _db()
    root = _org(db)
    org_a = _org(db, "520100", "甲局", root, "2")
    _org(db, "520200", "乙局", root, "2")
    for package_id, target_org_code in (
        ("pkg-a1", "520100"),
        ("pkg-a2", "520100"),
        ("pkg-b1", "520200"),
    ):
        db.add(AccountPackageReceipt(
            package_id=package_id,
            machine_code="MC-API-123",
            target_org_code=target_org_code,
            state="used",
        ))
    db.commit()
    admin_a = SimpleNamespace(
        id=2, username="admin_a", role="admin", is_superuser=False, organization_id=org_a.id
    )
    superuser = SimpleNamespace(
        id=1, username="root", role="super_admin", is_superuser=True, organization_id=root.id
    )
    _use_db(db, admin_a)
    try:
        scoped = client.get("/api/v1/account-packages/receipts?limit=1&offset=1")
        assert scoped.status_code == 200, scoped.text
        payload = scoped.json()["data"]
        assert payload["total"] == 2
        assert payload["limit"] == 1
        assert payload["offset"] == 1
        assert [item["package_id"] for item in payload["items"]] == ["pkg-a1"]
        assert all(item["target_org_code"] == "520100" for item in payload["items"])

        # 超管不受组织过滤：全量 3 条。
        app.dependency_overrides[get_current_user] = lambda: superuser
        all_rows = client.get("/api/v1/account-packages/receipts?limit=10&offset=0")
        assert all_rows.status_code == 200, all_rows.text
        all_payload = all_rows.json()["data"]
        assert all_payload["total"] == 3
        assert {item["package_id"] for item in all_payload["items"]} == {"pkg-a1", "pkg-a2", "pkg-b1"}

        # 普通管理员无组织时不得回退为全量。
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
            id=3, username="orphan_admin", role="admin", is_superuser=False, organization_id=None
        )
        orphan = client.get("/api/v1/account-packages/receipts")
        assert orphan.status_code == 200, orphan.text
        assert orphan.json()["data"]["total"] == 0
        assert orphan.json()["data"]["items"] == []
    finally:
        app.dependency_overrides.clear()


def test_export_commit_failure_cleans_file_and_records_attempt(client, api_env, monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError

    from app.models.account_package import AccountPackageAttempt, AccountPackageExport

    source = _db()
    root = _org(source)
    _org(source, "520100", "市局", root, "2")
    admin = SimpleNamespace(id=1, username="root", role="super_admin", is_superuser=True, organization_id=root.id)
    _use_db(source, admin)
    original_commit = source.commit
    calls = {"n": 0}

    def _commit_once_fails():
        calls["n"] += 1
        if calls["n"] == 1:
            raise SQLAlchemyError("disk full")
        return original_commit()

    monkeypatch.setattr(source, "commit", _commit_once_fails)
    try:
        r = client.post("/api/v1/account-packages/export", json={
            "organization_code": "520100", "organization_name": "市局", "parent_code": "520000",
            "admin_username": "commit_admin", "admin_full_name": "落库失败",
            "target_machine_code": "MC-API-123", "package_password": "passw0rd-pass",
            "grants": {"projects": "view"},
        })
        assert r.status_code == 500, r.text
        assert r.json()["detail"]["code"] == "AP_DB_ERROR"
        assert list(api_env.glob("account-package-*.apkg")) == []
        assert source.query(AccountPackageExport).count() == 0
        attempt = source.query(AccountPackageAttempt).filter(
            AccountPackageAttempt.subject_key == "export:1"
        ).first()
        assert attempt is not None and attempt.fail_count == 1
    finally:
        app.dependency_overrides.clear()
