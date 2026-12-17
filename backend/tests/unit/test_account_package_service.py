"""账号开通包 P1-b 服务闭环：导出 → 预览 → 确认 → 回执唯一。"""
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.account_package import AccountPackageError
from app.core.config import settings
from app.core.grant_signing import generate_keypair
from app.models.account_package import AccountPackageExport
from app.models.base import Base
from app.models.organization import Organization
from app.models.org_grant import OrgGrant
from app.models.user import User
from app.services.account_package_service import (
    AccountPackageBusinessError,
    AccountPackageService,
    _normalize_menu_selection,
    _validated_accounts,
)


def _db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)()


def _org(db, code="520000", name="黔南", parent=None, level="1"):
    org = Organization(code=code, name=name, parent_id=getattr(parent, "id", None), level=level, is_active=True)
    db.add(org)
    db.commit()
    db.refresh(org)
    return org


@pytest.fixture
def env(tmp_path, monkeypatch):
    priv, pub = generate_keypair()
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_ENABLED", True)
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_SIGNING_KEY", priv)
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_PUBKEY", pub)
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_KDF_ITERATIONS", 310_000)
    monkeypatch.setattr(AccountPackageService, "package_dir", classmethod(lambda cls: tmp_path))
    return priv, pub


def test_export_preview_confirm_and_receipt_unique(env, tmp_path):
    source = _db()
    issuer_org = _org(source, "520000")
    _org(source, "520100", "贵阳", issuer_org, "2")
    issuer = SimpleNamespace(id=1, username="root", organization_id=issuer_org.id)
    service = AccountPackageService(source)
    out = service.export_package(
        package_id="11111111-1111-1111-1111-111111111111",
        organization_code="520100",
        organization_name="贵阳市局",
        parent_code="520000",
        admin_username="gy_admin",
        admin_full_name="贵阳管理员",
        target_machine_code="mc-1",
        grants={"projects": "edit"},
        password="passw0rd-pass",
        issued_by=issuer,
    )
    assert out["one_time_password"]
    assert out["authorization"]["page_count"] == 1
    assert out["authorization"]["edit_page_count"] == 1
    raw = (tmp_path / out["file_name"]).read_bytes()

    target = _db()
    _org(target, "520000")
    target_service = AccountPackageService(target)
    preview = target_service.preview(raw, password="passw0rd-pass", machine_code="MC-1")
    assert preview["organization_exists"] is False
    assert "credential_hash" not in preview["admin"]
    assert preview["authorization"]["page_count"] == 1
    assert preview["authorization"]["edit_page_count"] == 1
    assert preview["authorization"]["module_count"] == 1

    result = target_service.confirm(raw, password="passw0rd-pass", machine_code="mc-1")
    assert result["authorization"]["page_count"] == 1
    assert result["users"][0]["username"] == "gy_admin"
    created = target.query(User).filter(User.username == "gy_admin").first()
    assert created.must_change_password is True
    assert created.credential_expires_at is not None
    assert created.organization_id == result["organization_id"]
    assert created.allowed_permissions_list == []
    org = target.query(Organization).filter(Organization.code == "520100").first()
    assert org is not None
    assert org.grant_version == 1
    grants = target.query(OrgGrant).filter(OrgGrant.organization_id == org.id).all()
    assert {(grant.module_key, grant.level) for grant in grants} == {("projects", "edit")}

    with pytest.raises(AccountPackageBusinessError) as exc:
        target_service.confirm(raw, password="passw0rd-pass", machine_code="mc-1")
    assert exc.value.code == "AP_ALREADY_IMPORTED"


def test_export_long_term_has_no_expiry(env, tmp_path):
    """valid_days=0：导出记录与预览都返回 expires_at=None，表示长期有效。"""
    source = _db()
    root = _org(source)
    _org(source, "520100", "贵阳", root, "2")
    service = AccountPackageService(source)
    out = service.export_package(
        package_id="44444444-4444-4444-4444-444444444444",
        organization_code="520100",
        organization_name="贵阳市局",
        parent_code="520000",
        admin_username="gy_long",
        admin_full_name="长期管理员",
        target_machine_code="MC-LONG",
        grants={"projects": "view"},
        password="passw0rd-pass",
        issued_by=SimpleNamespace(id=1, organization_id=root.id),
        valid_days=0,
    )
    assert out["expires_at"] is None
    record = (
        source.query(AccountPackageExport)
        .filter(AccountPackageExport.package_id == out["package_id"])
        .first()
    )
    assert record is not None
    assert record.expires_at is None

    raw = (tmp_path / out["file_name"]).read_bytes()
    preview = AccountPackageService(_db()).preview(
        raw, password="passw0rd-pass", machine_code="MC-LONG"
    )
    assert preview["expires_at"] is None


def test_preview_rejects_wrong_machine(env, tmp_path):
    source = _db()
    root = _org(source)
    _org(source, "520100", "贵阳", root, "2")
    service = AccountPackageService(source)
    out = service.export_package(
        package_id="22222222-2222-2222-2222-222222222222",
        organization_code="520100",
        organization_name="贵阳市局",
        parent_code="520000",
        admin_username="gy_admin2",
        admin_full_name="贵阳管理员",
        target_machine_code="MC-2",
        grants={"projects": "view"},
        password="passw0rd-pass",
        issued_by=SimpleNamespace(id=1, organization_id=root.id),
    )
    raw = (tmp_path / out["file_name"]).read_bytes()
    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(_db()).preview(raw, password="passw0rd-pass", machine_code="OTHER")
    assert exc.value.code == "AP_MACHINE_MISMATCH"


def test_export_closed_switch_and_weak_password(env):
    service = AccountPackageService(_db())
    issuer = SimpleNamespace(id=1, organization_id=None)
    with pytest.raises(AccountPackageBusinessError):
        service.export_package(
            package_id="33333333-3333-3333-3333-333333333333",
            organization_code="520100", organization_name="x", parent_code="",
            admin_username="u", admin_full_name="u", target_machine_code="m",
            grants={}, password="short", issued_by=issuer,
        )


def test_multi_account_package_creates_all_users(env, tmp_path):
    source = _db()
    root = _org(source)
    _org(source, "520100", "贵阳", root, "2")
    out = AccountPackageService(source).export_package(
        package_id="44444444-4444-4444-4444-444444444444",
        organization_code="520100", organization_name="贵阳市局", parent_code="520000",
        admin_username="", admin_full_name="", target_machine_code="MC-3",
        grants={"projects": "view"}, password="passw0rd-pass",
        issued_by=SimpleNamespace(id=1, organization_id=root.id),
        accounts=[
            {"username": "gy_admin", "full_name": "管理员", "role": "admin", "data_scope": "org"},
            {"username": "gy_user", "full_name": "用户", "role": "user", "data_scope": "self"},
        ],
    )
    assert len(out["accounts"]) == 2
    assert len({a["one_time_password"] for a in out["accounts"]}) == 2
    raw = (tmp_path / out["file_name"]).read_bytes()
    target = _db()
    _org(target, "520000")
    result = AccountPackageService(target).confirm(raw, password="passw0rd-pass", machine_code="mc-3")
    assert [u["username"] for u in result["users"]] == ["gy_admin", "gy_user"]
    assert target.query(User).filter(User.username == "gy_user").first().data_scope == "self"


def test_export_validation_branches(env):
    service = AccountPackageService(_db())
    issuer = SimpleNamespace(id=1, organization_id=None)
    base = dict(
        package_id="66666666-6666-6666-6666-666666666666",
        organization_code="520100", organization_name="x", parent_code="",
        admin_username="u", admin_full_name="u", target_machine_code="MC-API-123",
        grants={}, password="passw0rd-pass", issued_by=issuer,
    )
    settings.ACCOUNT_PACKAGE_SIGNING_KEY = ""
    with pytest.raises(AccountPackageBusinessError):
        service.export_package(**base)
    settings.ACCOUNT_PACKAGE_SIGNING_KEY = env[0]
    with pytest.raises(AccountPackageBusinessError):
        service.export_package(**{**base, "password": "letters-only-pass"})
    with pytest.raises(AccountPackageBusinessError):
        service.export_package(**{**base, "password": "123456789012"})
    db = _db(); root = _org(db)
    _org(db, "520100", "市局", root, "2")
    db.add(User(username="exists", hashed_password="x")); db.commit()
    with pytest.raises(AccountPackageBusinessError):
        AccountPackageService(db).export_package(**{**base, "accounts": [{"username": "exists"}]})
    with pytest.raises(AccountPackageBusinessError):
        AccountPackageService(db).export_package(**{**base, "accounts": [{"username": "u", "role": "god"}]})
    with pytest.raises(AccountPackageBusinessError):
        AccountPackageService(db).export_package(**{**base, "accounts": [{"username": ""}]})
    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(db).export_package(**{**base, "grants": {"x": "bad"}})
    assert exc.value.code == "AP_GRANT_INVALID"

    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(db).export_package(**{**base, "grants": {"unknown-page": "view"}})
    assert exc.value.code == "AP_GRANT_INVALID"

    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(db).export_package(**{**base, "grants": {}})
    assert exc.value.code == "AP_GRANT_EMPTY"

    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(db).export_package(**{**base, "grants": {"dashboard": "edit"}})
    assert exc.value.code == "AP_GRANT_INVALID"


def test_confirm_conflicts_and_api_helpers(env, monkeypatch):
    from app.api.v1 import account_package as api

    assert api._fail(AccountPackageBusinessError("x", code="AP_X", status=400)).code == "AP_X"
    assert api._fail(AccountPackageError("bad", code="ACCOUNT_PACKAGE_BAD_SIGNATURE")).status == 403
    assert api._fail(RuntimeError("boom")).code == "AP_ROLLBACK"
    with pytest.raises(Exception):
        api._raise_http_error(AccountPackageBusinessError("x", code="AP_X", status=400))

    # 管理员已认证分支 + 二次确认分支
    user = SimpleNamespace(id=1, role="admin", is_superuser=False)
    monkeypatch.setattr(api, "require_admin", lambda u: None)
    monkeypatch.setattr("app.api.v1.deps.verify_confirm_password_value", lambda *a, **k: None)
    api._assert_import_principal(SimpleNamespace(), user, _db(), "pw", require_confirm=True)
    api._assert_import_principal(SimpleNamespace(), user, _db(), "", require_confirm=False)
    # 初始化机器匿名分支
    db = _db(); db.add(User(username="a", hashed_password="x")); db.commit()
    monkeypatch.setattr(api, "_client_is_loopback", lambda r: True)
    monkeypatch.setattr(api, "is_pristine_first_run", lambda d: False)
    # 已初始化机器的登录页匿名导入：允许继续走 preview/confirm，但服务层会强制受信任签发机。
    assert api._assert_import_principal(SimpleNamespace(), None, db, "", require_confirm=False) is True
    # 非本机匿名始终拒绝。
    monkeypatch.setattr(api, "_client_is_loopback", lambda r: False)
    with pytest.raises(Exception):
        api._assert_import_principal(SimpleNamespace(), None, db, "", require_confirm=False)


_UNSET_HASH = object()


def _raw_package(
    env,
    package_id,
    *,
    parent_code="520000",
    org_name="市局",
    credential_hash=_UNSET_HASH,
    org_code="520100",
    grants=None,
    username="xuser",
):
    from app.core.account_package import build_manifest, seal_package

    priv = env[0]
    if credential_hash is _UNSET_HASH:
        credential_hash = "$2b$12$" + "a" * 53
    manifest = build_manifest(
        package_id=package_id, organization_code=org_code, organization_name=org_name,
        parent_code=parent_code, target_machine_code="MC-API-123",
        grants=grants,
        items=[{"username": username, "full_name": "X", "credential_hash": credential_hash,
                "role": "admin", "data_scope": "org"}],
    )
    return seal_package(manifest, password="passw0rd-pass", private_key_hex=priv, iterations=310_000)


def test_package_dir_real(monkeypatch, tmp_path):
    from pathlib import Path
    monkeypatch.setattr(
        "app.services.account_package_service.get_runtime_uploads_path",
        lambda sub: Path(tmp_path) / sub,
    )
    assert AccountPackageService.package_dir().name == "account_packages"


def test_more_confirm_conflicts(env):
    pid = "77777777-7777-7777-7777-777777777777"
    target = _db()
    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(target).confirm(_raw_package(env, pid), password="passw0rd-pass", machine_code="OTHER")
    assert exc.value.code == "AP_MACHINE_MISMATCH"

    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(target).confirm(_raw_package(env, pid, parent_code="999999"), password="passw0rd-pass", machine_code="MC-API-123")
    assert exc.value.code == "AP_ORG_NOT_FOUND"

    parent = _org(target)
    _org(target, "520100", "市局", parent, "2")
    # 目标组织已存在：同机导出→再导入不再拒绝，而是向已有单位追加账号。
    merged = AccountPackageService(target).confirm(
        _raw_package(env, pid), password="passw0rd-pass", machine_code="MC-API-123"
    )
    assert merged["organization_created"] is False
    assert target.query(Organization).filter(Organization.code == "520100").count() == 1
    assert target.query(User).filter(User.username == "xuser").first() is not None

    # 旧版空授权包不得激活矩阵：不写 OrgGrant，grant_version 保持 0。
    legacy_target = _db()
    _org(legacy_target, "520000")
    legacy = AccountPackageService(legacy_target).confirm(
        _raw_package(env, "12121212-1212-1212-1212-121212121212"),
        password="passw0rd-pass",
        machine_code="MC-API-123",
    )
    legacy_org = legacy_target.query(Organization).filter(Organization.code == "520100").first()
    assert legacy["users"][0]["username"] == "xuser"
    assert legacy_org is not None
    assert legacy_org.grant_version == 0
    assert legacy_target.query(OrgGrant).count() == 0

    fresh = _db(); _org(fresh, "520000")
    raw = _raw_package(env, "88888888-8888-8888-8888-888888888888", parent_code="", org_name="")
    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(fresh).preview(raw, password="passw0rd-pass", machine_code="MC-API-123")
    assert exc.value.code == "AP_ORG_NOT_FOUND"


def test_confirm_existing_org_merges_grants_and_appends_accounts(env):
    """已存在单位再次导入：授权只增不减（不降级、不清空），只有实际变化才 bump 版本。"""
    target = _db()
    root = _org(target)
    existing = _org(target, "520100", "贵阳市局", root, "2")
    existing.grant_version = 3
    target.add_all(
        [
            OrgGrant(organization_id=existing.id, module_key="projects", level="view"),
            OrgGrant(organization_id=existing.id, module_key="funds", level="edit"),
        ]
    )
    target.commit()

    raw = _raw_package(
        env,
        "abababab-abab-abab-abab-abababababab",
        grants={"projects": "edit"},
    )
    svc = AccountPackageService(target)
    assert svc.preview(raw, password="passw0rd-pass", machine_code="MC-API-123")["organization_exists"] is True
    result = svc.confirm(raw, password="passw0rd-pass", machine_code="MC-API-123")
    assert result["organization_created"] is False
    assert result["organization_id"] == existing.id

    org = target.query(Organization).filter(Organization.code == "520100").first()
    assert target.query(Organization).filter(Organization.code == "520100").count() == 1
    assert org.name == "贵阳市局"
    assert org.grant_version == 4
    levels = {
        row.module_key: row.level
        for row in target.query(OrgGrant).filter(OrgGrant.organization_id == existing.id)
    }
    # projects 由 view 升级为 edit；funds 原有 edit 不得被清空或降级。
    assert levels == {"projects": "edit", "funds": "edit"}
    added = target.query(User).filter(User.username == "xuser").first()
    assert added is not None and added.organization_id == existing.id

    # 再导一份级别更低、且不带 funds 的包：不得降级已有授权，也不得无变化却 bump 版本。
    raw2 = _raw_package(
        env,
        "cdcdcdcd-cdcd-cdcd-cdcd-cdcdcdcdcdcd",
        grants={"projects": "view", "funds": "view"},
        username="xuser2",
    )
    svc.confirm(raw2, password="passw0rd-pass", machine_code="MC-API-123")
    target.expire_all()
    org = target.query(Organization).filter(Organization.code == "520100").first()
    assert org.grant_version == 4
    levels = {
        row.module_key: row.level
        for row in target.query(OrgGrant).filter(OrgGrant.organization_id == existing.id)
    }
    assert levels == {"projects": "edit", "funds": "edit"}


def test_confirm_alias_normalized_code_reuses_existing_org(env):
    """区划别名归一后落到本机已有单位（520222→520281）：复用而不是新建重复组织。"""
    target = _db()
    existing = _org(target, "520281", "盘州市局", None, "3")
    raw = _raw_package(
        env,
        "efefefef-efef-efef-efef-efefefefefef",
        org_code="520222",
        parent_code="",
        org_name="盘州市局",
        grants={"projects": "view"},
    )
    result = AccountPackageService(target).confirm(
        raw, password="passw0rd-pass", machine_code="MC-API-123"
    )
    assert result["organization_created"] is False
    assert result["organization_id"] == existing.id
    assert target.query(Organization).filter(Organization.code == "520222").count() == 0
    assert target.query(Organization).filter(Organization.code == "520281").count() == 1
    merged = target.query(OrgGrant).filter(OrgGrant.organization_id == existing.id).all()
    assert {(row.module_key, row.level) for row in merged} == {("projects", "view")}


def test_initialized_login_anonymous_import_requires_trusted_signer(tmp_path, monkeypatch):
    """已初始化机器登录页匿名导入：本机签发可导入，外来未受信签发机不得现场 TOFU。"""
    from app.core import account_package_keys

    monkeypatch.setenv("RUNTIME_SECRETS_FILE", str(tmp_path / "target-runtime-secrets.json"))
    local_priv, _local_pub = generate_keypair()
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_ENABLED", True)
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_SIGNING_KEY", local_priv)
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_PUBKEY", "")
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_KDF_ITERATIONS", 310_000)
    monkeypatch.setattr(AccountPackageService, "package_dir", classmethod(lambda cls: tmp_path))

    def _source_and_export(username: str, package_id: str, machine_code: str = "MC-ANON"):
        source = _db()
        root = _org(source)
        _org(source, "520100", "贵阳", root, "2")
        out = AccountPackageService(source).export_package(
            package_id=package_id,
            organization_code="520100",
            organization_name="贵阳市局",
            parent_code="520000",
            admin_username=username,
            admin_full_name="匿名导入管理员",
            target_machine_code=machine_code,
            grants={"projects": "edit"},
            password="passw0rd-pass",
            issued_by=SimpleNamespace(id=1, organization_id=root.id),
        )
        return out, (tmp_path / out["file_name"]).read_bytes()

    # 1) 本机签发（目标机同私钥）→ 匿名登录页导入放行；组织已存在 → 追加合并。
    same_machine, raw = _source_and_export("same_machine_user", "12121212-3434-5656-7878-909090909090")
    target = _db()
    _org(target, "520000")
    _org(target, "520100", "旧市局", None, "2")
    svc = AccountPackageService(target)
    preview = svc.preview(raw, password="passw0rd-pass", machine_code="MC-ANON", require_trusted_signer=True)
    assert preview["signer_trusted"] is True
    assert preview["organization_exists"] is True
    result = svc.confirm(raw, password="passw0rd-pass", machine_code="MC-ANON", require_trusted_signer=True)
    assert result["organization_created"] is False
    assert result["users"][0]["username"] == "same_machine_user"
    assert target.query(Organization).filter(Organization.code == "520100").count() == 1

    # 2) 外来签发机（未在本机信任列表）→ 匿名登录页路径即使带正确指纹也拒绝，且不落信任。
    other_priv, _other_pub = generate_keypair()
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_SIGNING_KEY", other_priv)
    foreign, raw_foreign = _source_and_export("foreign_user", "34343434-5656-7878-9090-121212121212")
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_SIGNING_KEY", local_priv)
    target2 = _db()
    _org(target2, "520000")
    svc2 = AccountPackageService(target2)
    with pytest.raises(AccountPackageBusinessError) as exc:
        svc2.preview(
            raw_foreign, password="passw0rd-pass", machine_code="MC-ANON", require_trusted_signer=True
        )
    assert exc.value.code == "AP_PREREQUISITE"
    assert exc.value.status == 403
    with pytest.raises(AccountPackageBusinessError) as exc:
        svc2.confirm(
            raw_foreign,
            password="passw0rd-pass",
            machine_code="MC-ANON",
            confirmed_fingerprint=foreign["signer_fingerprint"],
            require_trusted_signer=True,
        )
    assert exc.value.code == "AP_PREREQUISITE"
    assert exc.value.status == 403
    assert account_package_keys.trusted_key_info() == []
    assert target2.query(User).filter(User.username == "foreign_user").first() is None

    # 3) 管理员登录后导入同一外来包：仍可走指纹确认（TOFU）并成功。
    target2_admin = SimpleNamespace(id=1, username="admin", role="admin", is_superuser=False)
    admin_svc = AccountPackageService(target2)
    # 直接调用 service：管理员路径由 API 层鉴权，服务层只按 confirmed_fingerprint 放行。
    admin_result = admin_svc.confirm(
        raw_foreign,
        password="passw0rd-pass",
        machine_code="MC-ANON",
        confirmed_fingerprint=foreign["signer_fingerprint"],
    )
    assert admin_result["users"][0]["username"] == "foreign_user"
    assert account_package_keys.trusted_key_info()[0]["fingerprint"] == foreign["signer_fingerprint"]
    assert target2_admin.username == "admin"


def test_invalid_hash_and_commit_rollback(env, monkeypatch):
    target = _db(); _org(target, "520000")
    raw = _raw_package(env, "99999999-9999-9999-9999-999999999999", credential_hash="plaintext")
    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(target).confirm(raw, password="passw0rd-pass", machine_code="MC-API-123")
    assert exc.value.code == "AP_BAD_PACKAGE"
    assert exc.value.status == 400
    assert target.query(Organization).filter(Organization.code == "520100").first() is None

    # 空凭据哈希必须在建组织之前被拦下，不能落到“用户名已存在”的错误码上。
    empty = _db(); _org(empty, "520000")
    raw_empty = _raw_package(env, "77777777-7777-7777-7777-777777777777", credential_hash="")
    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(empty).confirm(raw_empty, password="passw0rd-pass", machine_code="MC-API-123")
    assert exc.value.code == "AP_BAD_PACKAGE"
    assert empty.query(Organization).filter(Organization.code == "520100").first() is None

    target2 = _db(); _org(target2, "520000")
    raw2 = _raw_package(env, "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
    svc = AccountPackageService(target2)
    def boom():
        from sqlalchemy.exc import IntegrityError
        raise IntegrityError("unique", None, None)
    monkeypatch.setattr(target2, "commit", boom)
    with pytest.raises(AccountPackageBusinessError) as exc:
        svc.confirm(raw2, password="passw0rd-pass", machine_code="MC-API-123")
    assert exc.value.code == "AP_ALREADY_IMPORTED"

    # 非唯一约束故障（磁盘满/DB 锁/NOT NULL）不能被伪装成“已导入”。
    target3 = _db(); _org(target3, "520000")
    raw3 = _raw_package(env, "cccccccc-cccc-cccc-cccc-cccccccccccc")
    svc3 = AccountPackageService(target3)
    def boom_db():
        from sqlalchemy.exc import SQLAlchemyError
        raise SQLAlchemyError("disk full")
    monkeypatch.setattr(target3, "commit", boom_db)
    with pytest.raises(AccountPackageBusinessError) as exc:
        svc3.confirm(raw3, password="passw0rd-pass", machine_code="MC-API-123")
    assert exc.value.code == "AP_DB_ERROR"
    assert exc.value.status == 500


def test_validated_accounts_accepts_bcrypt_prefixes():
    for prefix in ("$2a$", "$2b$", "$2y$"):
        accounts = _validated_accounts(
            {"items": [{"username": "u", "credential_hash": prefix + "12$" + "a" * 53}]},
            {"projects": "view"},
        )
        assert accounts[0]["credential_hash"].startswith(prefix)


def test_confirm_rejects_existing_local_username_before_creating_org(env):
    target = _db(); _org(target, "520000")
    target.add(User(username="xuser", hashed_password="x", role="user", data_scope="org"))
    target.commit()
    raw = _raw_package(env, "abababab-abab-abab-abab-abababababab")
    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(target).confirm(raw, password="passw0rd-pass", machine_code="MC-API-123")
    assert exc.value.code == "AP_USERNAME_TAKEN"
    assert exc.value.status == 409
    assert "xuser" in str(exc.value)
    # 预检发生在建组织之前：冲突时不得留下任何组织/账号半成品。
    assert target.query(Organization).filter(Organization.code == "520100").first() is None


def test_confirm_create_user_value_error_rolls_back_partial_state(env, monkeypatch):
    from app.services.user_service import UserService

    target = _db(); _org(target, "520000")

    def _race(_self, *_args, **_kwargs):
        raise ValueError("用户名已存在: xuser")

    monkeypatch.setattr(UserService, "create_user_with_password_hash", _race)
    svc = AccountPackageService(target)
    raw = _raw_package(env, "cdcdcdcd-cdcd-cdcd-cdcd-cdcdcdcdcdcd")
    with pytest.raises(AccountPackageBusinessError) as exc:
        svc.confirm(raw, password="passw0rd-pass", machine_code="MC-API-123")
    assert exc.value.code == "AP_USERNAME_TAKEN"
    # 失败台账随后 safe_commit 不得把已 flush 的组织/前序账号一并提交。
    svc.record_attempt_failure("confirm-test", "AP_USERNAME_TAKEN")
    assert target.query(Organization).filter(Organization.code == "520100").first() is None
    assert target.query(User).filter(User.username == "xuser").first() is None


def _raw_package_with_policy(env, package_id, mutate):
    """构造后直接改内层清单，模拟旧版/异常导出机写出的非法 policy。"""
    from app.core.account_package import build_manifest, seal_package

    manifest = build_manifest(
        package_id=package_id, organization_code="520100", organization_name="市局",
        parent_code="520000", target_machine_code="MC-API-123",
        items=[{"username": "xuser", "full_name": "X", "credential_hash": "$2b$12$" + "a" * 53,
                "role": "admin", "data_scope": "org"}],
    )
    mutate(manifest)
    return seal_package(manifest, password="passw0rd-pass", private_key_hex=env[0], iterations=310_000)


@pytest.mark.parametrize("days", [True, "abc", 0, 3651, [-1]])
def test_credential_valid_days_rejects_invalid(env, days):
    target = _db(); _org(target, "520000")
    raw = _raw_package_with_policy(
        env, "dddddddd-dddd-dddd-dddd-dddddddddddd",
        lambda manifest: manifest["policy"].__setitem__("credential_valid_days", days),
    )
    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(target).confirm(raw, password="passw0rd-pass", machine_code="MC-API-123")
    assert exc.value.code == "AP_BAD_PACKAGE"
    assert exc.value.status == 400
    assert target.query(Organization).filter(Organization.code == "520100").first() is None


def test_credential_valid_days_accepts_numeric_string_and_missing_policy(env):
    """字符串天数按整数解析；缺 policy 时回落 30 天。两者都必须能成功导入。"""
    for pid, mutate in (
        ("eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee", lambda m: m["policy"].__setitem__("credential_valid_days", "30")),
        ("ffffffff-ffff-ffff-ffff-ffffffffffff", lambda m: m.pop("policy")),
        ("abababab-abab-abab-abab-abababababab", lambda m: m["policy"].__setitem__("credential_valid_days", "")),
    ):
        target = _db(); _org(target, "520000")
        raw = _raw_package_with_policy(env, pid, mutate)
        result = AccountPackageService(target).confirm(
            raw, password="passw0rd-pass", machine_code="MC-API-123"
        )
        assert result["users"][0]["username"] == "xuser"


def test_confirm_rejects_invalid_admin_code_and_level_overflow(env):
    """账号包必须走组织编码落库校验，不能成为绕过区划/层级的后门。"""
    # 贵州为全量校验省份："529999" 不在权威区划表中 → 拒绝且不落库。
    target = _db(); _org(target, "520000")
    raw = _raw_package(env, "12121212-3434-5656-7878-909090909090", org_code="529999")
    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(target).confirm(raw, password="passw0rd-pass", machine_code="MC-API-123")
    assert exc.value.code == "AP_BAD_ORG_CODE"
    assert target.query(Organization).filter(Organization.code == "529999").first() is None

    # 县级（level_3）下不得再建单位。
    deep = _db(); _org(deep, "520000")
    county = _org(deep, "520100", "某县", None, "3")
    raw2 = _raw_package(
        env, "23232323-4545-6767-8989-010101010101",
        parent_code=county.code, org_code="520101",
    )
    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(deep).confirm(raw2, password="passw0rd-pass", machine_code="MC-API-123")
    assert exc.value.code == "AP_BAD_ORG_CODE"
    assert deep.query(Organization).filter(Organization.code == "520101").first() is None


def test_revoke_is_one_shot(env):
    """重复撤销不得覆盖首次撤销时间/原因（审计链只能被写一次）。"""
    source = _db()
    root = _org(source)
    _org(source, "520100", "市局", root, "2")
    out = AccountPackageService(source).export_package(
        package_id="31313131-4141-5151-6161-717171717171",
        organization_code="520100", organization_name="市局", parent_code="520000",
        admin_username="revoker", admin_full_name="R",
        target_machine_code="MC-API-123", grants={"projects": "view"}, password="passw0rd-pass",
        issued_by=SimpleNamespace(id=1, organization_id=root.id),
    )
    svc = AccountPackageService(source)
    svc.revoke(out["package_id"], "首次撤销")
    with pytest.raises(AccountPackageBusinessError) as exc:
        svc.revoke(out["package_id"], "再次撤销")
    assert exc.value.code == "AP_ALREADY_REVOKED"
    assert exc.value.status == 409


def test_export_without_issuer_org_and_confirm_without_parent(env):
    source = _db(); root = _org(source)
    _org(source, "520100", "市局", root, "2")
    out = AccountPackageService(source).export_package(
        package_id="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
        organization_code="520100", organization_name="市局", parent_code="",
        admin_username="no_org", admin_full_name="无组织签发人",
        target_machine_code="MC-API-123", grants={"projects": "view"}, password="passw0rd-pass",
        issued_by=SimpleNamespace(id=1, organization_id=None),
    )
    raw = (__import__("pathlib").Path(AccountPackageService.package_dir()) / out["file_name"]).read_bytes()
    target = _db()
    result = AccountPackageService(target).confirm(raw, password="passw0rd-pass", machine_code="MC-API-123")
    assert result["users"][0]["username"] == "no_org"
    org = target.query(Organization).filter(Organization.code == "520100").first()
    assert org is not None and org.level == "1"


def test_offline_accounts_carry_password_menus_permissions(env):
    source = _db(); root = _org(source)
    _org(source, "520100", "市局", root, "2")
    out = AccountPackageService(source).export_package(
        package_id="cccccccc-cccc-cccc-cccc-cccccccccccc",
        organization_code="520100", organization_name="市局", parent_code="520000",
        admin_username="", admin_full_name="", target_machine_code="MC-API-123",
        grants={"projects": "view"}, password="passw0rd-pass",
        issued_by=SimpleNamespace(id=1, organization_id=root.id),
        accounts=[{
            "username": "restricted", "full_name": "受限用户", "role": "user",
            "data_scope": "self", "initial_password": "CustomPass123",
            "allowed_menus": ["projects"],
            "allowed_permissions": ["project:view", "fund:view"],
        }],
    )
    assert out["accounts"][0]["generated_password"] is False
    raw = (__import__("pathlib").Path(AccountPackageService.package_dir()) / out["file_name"]).read_bytes()
    target = _db(); _org(target, "520000")
    AccountPackageService(target).confirm(raw, password="passw0rd-pass", machine_code="MC-API-123")
    user = target.query(User).filter(User.username == "restricted").first()
    assert user.allowed_menus_list == ["projects"]
    # 设计约束：包内不再携带逐账号权限码，允许矩阵是唯一权限上限。
    assert not user.allowed_permissions_list

    with pytest.raises(AccountPackageBusinessError):
        AccountPackageService(source).export_package(
            package_id="dddddddd-dddd-dddd-dddd-dddddddddddd",
            organization_code="520100", organization_name="市局", parent_code="520000",
            admin_username="", admin_full_name="", target_machine_code="MC-API-123",
            grants={"projects": "view"}, password="passw0rd-pass",
            issued_by=SimpleNamespace(id=1, organization_id=root.id),
            accounts=[{"username": "weak", "initial_password": "short"}],
        )


def test_offline_initial_password_requires_letters_and_digits(env):
    source = _db(); root = _org(source)
    _org(source, "520100", "市局", root, "2")
    with pytest.raises(AccountPackageBusinessError):
        AccountPackageService(source).export_package(
            package_id="eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee",
            organization_code="520100", organization_name="市局", parent_code="520000",
            admin_username="", admin_full_name="", target_machine_code="MC-API-123",
            grants={"projects": "view"}, password="passw0rd-pass",
            issued_by=SimpleNamespace(id=1, organization_id=root.id),
            accounts=[{"username": "digits", "initial_password": "123456789012"}],
        )

def test_export_account_validation_errors(env):
    source = _db(); root = _org(source)
    _org(source, "520100", "市局", root, "2")
    source.add(User(username="existing_user", hashed_password="x", role="user", data_scope="org"))
    source.commit()
    svc = AccountPackageService(source)
    issuer = SimpleNamespace(id=1, organization_id=root.id)

    def _export(accounts):
        return svc.export_package(
            package_id="ffffffff-ffff-ffff-ffff-ffffffffffff",
            organization_code="520100", organization_name="市局", parent_code="520000",
            admin_username="", admin_full_name="", target_machine_code="MC-API-123",
            grants={"projects": "view"}, password="passw0rd-pass", issued_by=issuer,
            accounts=accounts,
        )

    for accounts in (
        [{"username": ""}],
        [{"username": "dup"}, {"username": "dup"}],
        [{"username": "existing_user"}],
        [{"username": "bad_role", "role": "super_admin"}],
        [{"username": "bad_scope", "data_scope": "all"}],
        [{"username": "weak_short", "initial_password": "short"}],
        [{"username": "weak_digits", "initial_password": "123456789012"}],
        [{"username": "bad_menu", "allowed_menus": ["not-a-menu"]}],
    ):
        with pytest.raises(AccountPackageBusinessError):
            _export(accounts)


def test_normalize_menu_selection_and_validated_accounts_errors():
    with pytest.raises(AccountPackageBusinessError) as exc:
        _normalize_menu_selection(["not-a-menu"], {"projects": "view"})
    assert exc.value.code == "AP_MENU_NOT_ALLOWED"

    for manifest in (
        {"items": []},
        {"items": "bad"},
        {"items": [None]},
        {"items": [{"username": ""}]},
        {"items": [{"username": "u", "role": "super_admin"}]},
        {"items": [{"username": "u", "data_scope": "all"}]},
        {"items": [{"username": "u", "allowed_menus": ["not-a-menu"]}]},
    ):
        with pytest.raises(AccountPackageBusinessError):
            _validated_accounts(manifest, {"projects": "view"})


def test_cross_machine_import_requires_and_persists_signer_trust(tmp_path, monkeypatch):
    """跨机首次导入：包内公钥只验完整性，必须人工核对指纹后才落信任。"""
    from app.core import account_package_keys

    monkeypatch.setenv("RUNTIME_SECRETS_FILE", str(tmp_path / "target-runtime-secrets.json"))
    priv, _pub = generate_keypair()
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_ENABLED", True)
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_SIGNING_KEY", priv)
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_PUBKEY", "")
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_KDF_ITERATIONS", 310_000)
    monkeypatch.setattr(AccountPackageService, "package_dir", classmethod(lambda cls: tmp_path))

    source = _db()
    root = _org(source)
    _org(source, "520100", "贵阳", root, "2")
    out = AccountPackageService(source).export_package(
        package_id="77777777-7777-7777-7777-777777777777",
        organization_code="520100", organization_name="贵阳市局", parent_code="520000",
        admin_username="gy_cross", admin_full_name="跨机管理员",
        target_machine_code="MC-CROSS", grants={"projects": "view"},
        password="passw0rd-pass", issued_by=SimpleNamespace(id=1, organization_id=root.id),
    )
    fingerprint = out["signer_fingerprint"]
    assert fingerprint
    raw = (tmp_path / out["file_name"]).read_bytes()

    # 目标机：没有预置公钥、没有本机密钥，签发包来源应显示"未信任"。
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_SIGNING_KEY", "")
    target = _db()
    _org(target, "520000")
    service = AccountPackageService(target)
    preview = service.preview(raw, password="passw0rd-pass", machine_code="MC-CROSS")
    assert preview["signer_fingerprint"] == fingerprint
    assert preview["signer_trusted"] is False
    assert preview["trust_required"] is True

    with pytest.raises(AccountPackageBusinessError) as exc:
        service.confirm(raw, password="passw0rd-pass", machine_code="MC-CROSS")
    assert exc.value.code == "AP_SIGNING_UNTRUSTED"

    with pytest.raises(AccountPackageBusinessError) as exc:
        service.confirm(
            raw, password="passw0rd-pass", machine_code="MC-CROSS",
            confirmed_fingerprint="0000-0000-0000-0000-0000-0000-0000-0000",
        )
    assert exc.value.code == "AP_SIGNING_UNTRUSTED"

    result = service.confirm(
        raw, password="passw0rd-pass", machine_code="MC-CROSS",
        confirmed_fingerprint=fingerprint,
    )
    assert result["signer_trusted"] is True
    assert [item["fingerprint"] for item in account_package_keys.trusted_key_info()] == [fingerprint]

    # 信任已持久化：再次导入同一包应直接走到回执唯一校验，而不是再次要求指纹。
    with pytest.raises(AccountPackageBusinessError) as exc:
        service.confirm(raw, password="passw0rd-pass", machine_code="MC-CROSS")
    assert exc.value.code == "AP_ALREADY_IMPORTED"


def _strip_embedded_signer(raw: bytes, private_hex: str) -> bytes:
    """构造 v1.18.66 之前的旧包：包头没有 signer_public_key，仍由同一私钥签名。"""
    import json
    import struct

    from app.core.account_package import PACKAGE_MAGIC
    from app.core.grant_signing import sign_payload

    magic_len = len(PACKAGE_MAGIC)
    header_len = struct.unpack(">I", raw[magic_len:magic_len + 4])[0]
    header = json.loads(raw[magic_len + 4:magic_len + 4 + header_len])
    header.pop("signer_public_key", None)
    header["signature"] = sign_payload(header, private_hex)
    payload = json.dumps(header, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode("utf-8")
    return PACKAGE_MAGIC + struct.pack(">I", len(payload)) + payload + raw[magic_len + 4 + header_len:]


def test_legacy_package_preview_uses_pretrusted_public_key(env, tmp_path):
    """旧包没有内嵌公钥时，只能靠本机预置公钥验签，预览应标记来源可信。"""
    priv, _pub = env
    source = _db()
    root = _org(source)
    _org(source, "520100", "贵阳", root, "2")
    out = AccountPackageService(source).export_package(
        package_id="88888888-8888-8888-8888-888888888888",
        organization_code="520100", organization_name="贵阳市局", parent_code="520000",
        admin_username="legacy_admin", admin_full_name="旧包管理员",
        target_machine_code="MC-LEGACY", grants={"projects": "view"},
        password="passw0rd-pass", issued_by=SimpleNamespace(id=1, organization_id=root.id),
    )
    raw = _strip_embedded_signer((tmp_path / out["file_name"]).read_bytes(), priv)

    target = _db()
    _org(target, "520000")
    preview = AccountPackageService(target).preview(raw, password="passw0rd-pass", machine_code="MC-LEGACY")
    assert preview["signer_fingerprint"] == ""
    assert preview["signer_trusted"] is True
    # 登录页匿名路径同样接受“由本机预置公钥验签的旧包”：无内嵌签发公钥时
    # 以 trusted_keys 判定来源可信，仍要求预置公钥可验签。
    result = AccountPackageService(target).confirm(
        raw, password="passw0rd-pass", machine_code="MC-LEGACY", require_trusted_signer=True
    )
    assert result["organization_created"] is True
    assert result["users"][0]["username"] == "legacy_admin"
    assert result["signer_trusted"] is True


def test_persist_signer_trust_failure_is_non_fatal(monkeypatch):
    from app.core import account_package_keys
    from app.services.account_package_service import _persist_signer_trust

    def _fail(_public_key):
        raise account_package_keys.AccountPackageKeyError("disk full")

    monkeypatch.setattr(account_package_keys, "add_trusted_public_key", _fail)
    assert _persist_signer_trust("ab" * 32, False) is False


@pytest.mark.parametrize("mode", ["raise", "empty"])
def test_export_reports_unavailable_signing_key(env, monkeypatch, mode):
    from app.core import account_package_keys

    def _boom(*_args, **_kwargs):
        raise account_package_keys.AccountPackageKeyError("secrets dir unwritable")

    monkeypatch.setattr(
        account_package_keys,
        "local_private_key",
        _boom if mode == "raise" else (lambda **_kwargs: ""),
    )
    db = _db()
    root = _org(db)
    _org(db, "520100", "贵阳", root, "2")
    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(db).export_package(
            package_id="99999999-9999-9999-9999-999999999999",
            organization_code="520100", organization_name="贵阳市局", parent_code="520000",
            admin_username="nokey_admin", admin_full_name="无密钥管理员",
            target_machine_code="MC-NOKEY", grants={"projects": "view"},
            password="passw0rd-pass", issued_by=SimpleNamespace(id=1, organization_id=root.id),
        )
    assert exc.value.code == "AP_SIGNING_MISSING"
    assert exc.value.status == 403


def _export_args_for_cleanup(source, package_id):
    root = _org(source)
    _org(source, "520100", "市局", root, "2")
    return {
        "package_id": package_id,
        "organization_code": "520100",
        "organization_name": "市局",
        "parent_code": "520000",
        "admin_username": "cleanup_admin",
        "admin_full_name": "清理测试",
        "target_machine_code": "MC-API-123",
        "grants": {"projects": "view"},
        "password": "passw0rd-pass",
        "issued_by": SimpleNamespace(id=1, organization_id=root.id),
    }


def test_export_write_failure_removes_partial_package(env, tmp_path, monkeypatch):
    from pathlib import Path

    source = _db()
    args = _export_args_for_cleanup(source, "10101010-1010-1010-1010-101010101010")
    orig_write = Path.write_bytes

    def _partial_write(path, data):
        orig_write(path, data[:16])
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_bytes", _partial_write)
    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(source).export_package(**args)
    assert exc.value.code == "AP_IO_ERROR"
    path = tmp_path / f"account-package-{args['package_id']}.apkg"
    assert not path.exists()
    assert source.query(AccountPackageExport).filter_by(package_id=args["package_id"]).first() is None


def test_export_commit_failure_removes_new_package(env, tmp_path, monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError

    source = _db()
    args = _export_args_for_cleanup(source, "20202020-2020-2020-2020-202020202020")

    def _boom():
        raise SQLAlchemyError("disk full")

    monkeypatch.setattr(source, "commit", _boom)
    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(source).export_package(**args)
    assert exc.value.code == "AP_DB_ERROR"
    path = tmp_path / f"account-package-{args['package_id']}.apkg"
    assert not path.exists()
    assert source.query(AccountPackageExport).filter_by(package_id=args["package_id"]).first() is None


def test_export_commit_failure_keeps_pre_existing_package(env, tmp_path, monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError

    source = _db()
    args = _export_args_for_cleanup(source, "31313131-3131-3131-3131-313131313131")
    path = tmp_path / f"account-package-{args['package_id']}.apkg"
    path.write_bytes(b"pre-existing-package")

    def _boom():
        raise SQLAlchemyError("disk full")

    monkeypatch.setattr(source, "commit", _boom)
    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(source).export_package(**args)
    assert exc.value.code == "AP_DB_ERROR"
    assert path.exists()


def test_export_cleanup_failure_does_not_mask_original_error(env, tmp_path, monkeypatch):
    from pathlib import Path
    from sqlalchemy.exc import SQLAlchemyError

    source = _db()
    args = _export_args_for_cleanup(source, "30303030-3030-3030-3030-303030303030")

    def _boom():
        raise SQLAlchemyError("disk full")

    def _deny_unlink(_self, *_args, **_kwargs):
        raise OSError("file in use")

    monkeypatch.setattr(source, "commit", _boom)
    monkeypatch.setattr(Path, "unlink", _deny_unlink)
    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(source).export_package(**args)
    assert exc.value.code == "AP_DB_ERROR"
    assert (tmp_path / f"account-package-{args['package_id']}.apkg").exists()
