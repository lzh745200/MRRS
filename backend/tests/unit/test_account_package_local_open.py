"""单机版「本机直接开通」与账号开通页 500 兜底回归（2026-12-15）。

覆盖：
1. 页面 → 写模块别名的授权推导（有写接口的页面不再只能“只读/不开放”）；
2. `POST /account-packages/local-open`：单机版直接建号 + 写入单位授权矩阵（org_grants）；
3. 开通页读取接口（授权目录 / 签发记录 / 回执 / 账号包目录）的异常收敛：
   不再冒泡裸 500“服务器内部错误”，改为降级响应或可读的 AP_* 业务错误。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.models.account_package import AccountPackageAttempt, AccountPackageExport, AccountPackageReceipt  # noqa: F401
from app.models.base import Base
from app.models.organization import Organization
from app.models.org_grant import OrgGrant
from app.models.user import User
from app.services import account_package_service as svc_mod
from app.services.account_package_service import AccountPackageBusinessError, AccountPackageService


def _db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)()


def _org(db, code="520100", name="市局", grant_version=0):
    org = Organization(
        code=code, name=name, level="1", is_active=True, grant_version=grant_version
    )
    db.add(org)
    db.commit()
    db.refresh(org)
    return org


def _enable(monkeypatch):
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_CREDENTIAL_VALID_DAYS", 30, raising=False)


def _account(username="alice", role="admin", scope="org"):
    return {
        "username": username,
        "full_name": "甲",
        "role": role,
        "data_scope": scope,
    }


# ───────────────────────── 1. 服务层：参数/前置校验 ─────────────────────────


def test_local_open_disabled_returns_403(monkeypatch):
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_ENABLED", False, raising=False)
    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(_db()).local_open(
            organization_id=1, grants={"villages": "view"}, accounts=[_account()]
        )
    assert exc.value.code == "AP_DISABLED" and exc.value.status == 403


def test_local_open_org_not_found(monkeypatch):
    _enable(monkeypatch)
    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(_db()).local_open(
            organization_id=999, grants={"villages": "view"}, accounts=[_account()]
        )
    assert exc.value.code == "AP_ORG_NOT_FOUND" and exc.value.status == 404


def test_local_open_requires_grants_and_accounts(monkeypatch):
    _enable(monkeypatch)
    db = _db()
    org = _org(db)
    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(db).local_open(
            organization_id=org.id, grants={}, accounts=[_account()]
        )
    assert exc.value.code == "AP_GRANT_EMPTY"

    with pytest.raises(AccountPackageBusinessError) as exc2:
        AccountPackageService(db).local_open(
            organization_id=org.id, grants={"villages": "view"}, accounts=[]
        )
    assert exc2.value.code == "AP_ACCOUNTS_EMPTY"


# ───────────────────────── 2. 服务层：成功路径与落库 ─────────────────────────


def test_local_open_creates_accounts_and_replaces_matrix(monkeypatch):
    _enable(monkeypatch)
    db = _db()
    org = _org(db, grant_version=2)
    # 已有旧矩阵：本机开通是替换语义
    db.add(OrgGrant(organization_id=org.id, module_key="projects", level="view"))
    db.commit()

    result = AccountPackageService(db).local_open(
        organization_id=org.id,
        grants={"funds-admin": "edit", "villages": "view"},
        accounts=[_account("alice", "admin", "org"), _account("bob", "user", "self")],
    )

    assert result["is_local"] is True
    assert result["organization_code"] == "520100"
    assert result["grant_version"] == 3  # 替换矩阵即递增，缓存随之失效
    assert [a["username"] for a in result["accounts"]] == ["alice", "bob"]
    assert all(len(a["one_time_password"]) >= 8 for a in result["accounts"])
    assert result["authorization"]["page_count"] == 2

    db.expire_all()
    alice = db.query(User).filter(User.username == "alice").first()
    assert alice is not None and alice.organization_id == org.id
    assert alice.role == "admin" and alice.data_scope == "org"
    assert alice.must_change_password is True
    assert alice.credential_expires_at is not None

    rows = {
        row.module_key: row.level
        for row in db.query(OrgGrant).filter(OrgGrant.organization_id == org.id).all()
    }
    assert rows == {
        "funds-admin": "edit",
        "funds": "edit",  # 页面“可操作”自动推导出写模块
        "villages": "view",
    }
    assert db.query(OrgGrant).filter(OrgGrant.module_key == "projects").count() == 0


def test_local_open_create_user_value_error_maps_to_409(monkeypatch):
    _enable(monkeypatch)
    db = _db()
    org = _org(db)

    def _boom(*a, **k):
        raise ValueError("用户名已存在: alice")

    monkeypatch.setattr(svc_mod.UserService, "create_user_with_password_hash", _boom)
    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(db).local_open(
            organization_id=org.id, grants={"villages": "view"}, accounts=[_account()]
        )
    assert exc.value.code == "AP_USERNAME_TAKEN" and exc.value.status == 409


def test_local_open_commit_failure_maps_to_500(monkeypatch):
    _enable(monkeypatch)
    inner = _db()
    org = _org(inner)

    class _CommitFailProxy:
        def __init__(self, wrapped):
            self._wrapped = wrapped

        def commit(self):
            raise OperationalError("INSERT", {}, Exception("database is locked"))

        def __getattr__(self, name):
            return getattr(self._wrapped, name)

    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService(_CommitFailProxy(inner)).local_open(
            organization_id=org.id, grants={"villages": "view"}, accounts=[_account()]
        )
    assert exc.value.code == "AP_DB_ERROR" and exc.value.status == 500
    # 回滚后账号不得残留
    assert inner.query(User).filter(User.username == "alice").count() == 0


# ───────────────────────── 3. API 层：local-open 端点 ─────────────────────────


def _superuser():
    return SimpleNamespace(id=1, username="admin", role="super_admin", is_superuser=True)


def test_local_open_endpoint_success_and_audit_failure(monkeypatch):
    from app.api.v1 import account_package as api_mod

    db = _db()
    org = _org(db)
    _enable(monkeypatch)
    body = api_mod.LocalOpenRequest(
        organization_id=org.id, grants={"villages": "view"}, accounts=[_account()]
    )
    result = api_mod.local_open_accounts(body, _superuser(), db)
    assert result["data"]["is_local"] is True

    # 审计写入失败不得让"已成功开通"变 500（账号已落库）
    _enable(monkeypatch)
    body2 = api_mod.LocalOpenRequest(
        organization_id=org.id, grants={"villages": "view"}, accounts=[_account("carol")]
    )
    monkeypatch.setattr(
        api_mod.AuditLogger, "log", lambda **kw: (_ for _ in ()).throw(RuntimeError("audit down"))
    )
    result2 = api_mod.local_open_accounts(body2, _superuser(), db)
    assert result2["data"]["accounts"][0]["username"] == "carol"


def test_local_open_endpoint_maps_business_error(monkeypatch):
    from app.api.v1 import account_package as api_mod

    _enable(monkeypatch)
    body = api_mod.LocalOpenRequest(
        organization_id=1, grants={"villages": "view"}, accounts=[_account()]
    )
    with pytest.raises(HTTPException) as exc:
        api_mod.local_open_accounts(body, _superuser(), _db())
    assert exc.value.status_code == 404
    assert exc.value.detail["code"] == "AP_ORG_NOT_FOUND"


def test_local_open_endpoint_requires_superuser():
    from app.api.v1 import account_package as api_mod

    normal = SimpleNamespace(id=2, username="dept", role="admin", is_superuser=False)
    with pytest.raises(HTTPException) as exc:
        api_mod._require_superuser(normal)
    assert exc.value.status_code == 403


# ───────────────────────── 4. 读取接口的 500 兜底 ─────────────────────────


def test_catalog_endpoint_degrades_when_build_fails(monkeypatch):
    from app.api.v1 import account_package as api_mod

    monkeypatch.setattr(
        api_mod,
        "get_authorization_catalog",
        lambda: (_ for _ in ()).throw(RuntimeError("catalog broken")),
    )
    payload = api_mod.account_package_authorization_catalog(_current_user=None)["data"]
    assert payload == {"catalog_version": "", "sections": [], "pages": [], "modules": []}


def test_list_endpoints_map_db_error_to_readable_code(monkeypatch):
    from app.api.v1 import account_package as api_mod

    def _boom(*a, **k):
        raise RuntimeError("no such table: account_package_exports")

    monkeypatch.setattr(AccountPackageService, "list_exports", _boom)
    monkeypatch.setattr(AccountPackageService, "list_receipts", _boom)
    with pytest.raises(HTTPException) as exc:
        api_mod.list_account_packages(limit=10, current_user=_superuser(), db=_db())
    assert exc.value.status_code == 503
    assert exc.value.detail["code"] == "AP_DB_ERROR"
    assert "服务器内部错误" not in str(exc.value.detail)

    with pytest.raises(HTTPException) as exc2:
        api_mod.list_account_package_receipts(
            limit=10, offset=0, _current_user=_superuser(), db=_db()
        )
    assert exc2.value.status_code == 503
    assert exc2.value.detail["code"] == "AP_DB_ERROR"


def test_package_dir_oserror_maps_to_io_error(monkeypatch):
    def _boom(_sub=""):
        raise OSError("read-only file system")

    monkeypatch.setattr(svc_mod, "get_runtime_uploads_path", _boom)
    with pytest.raises(AccountPackageBusinessError) as exc:
        AccountPackageService.package_dir()
    assert exc.value.code == "AP_IO_ERROR" and exc.value.status == 500
    assert "写入权限" in str(exc.value)
