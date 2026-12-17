"""账号包导入与本机超级管理员密码的关系（2026-11-29 规则调整）。

历史规则（v1.18.66-v1.18.68）：登录前导入必须同时为本机出厂超管设置新密码，
导入成功后出厂密码立即失效。该规则带来两个现场问题：

1. 执行导入的往往是普通管理员或现场操作员，却被迫设置并因此知晓本机超管口令；
2. 升级后的老机器重新导入账号包时超管口令被无预期改掉，与"账号密码在新旧机器
   通用"的交付方式冲突。

现行规则：导入只创建包内账号，**任何情况下都不读写本机超级管理员密码**。
超管口令仍由出厂种子/部署方掌握，首登强制改密（``must_change_password``）不变，
因此不会出现"导入把超管锁死"或"导入把超管口令交给现场操作员"两种情况。
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import app.models as models
from app.core.account_package import KDF_MIN_ITERATIONS, build_manifest, seal_package
from app.core.config import settings
from app.core.constants import FACTORY_ADMIN_PASSWORD, FACTORY_ADMIN_USERNAME
from app.core.grant_signing import generate_keypair
from app.core.security import get_password_hash, verify_password
from app.models import Base
from app.models.organization import Organization
from app.models.org_grant import OrgGrant
from app.models.user import User
from app.services.account_package_service import (
    AccountPackageBusinessError,
    AccountPackageService,
)
from app.services.effective_grant_service import clear_cache

PASSWORD = "Package#Pass2026"
MACHINE_CODE = "MC-TAKEOVER-0001"
ORG_CODE = "522701"


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch, tmp_path):
    private_key, public_key = generate_keypair()
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_ENABLED", True)
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_SIGNING_KEY", private_key)
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_PUBKEY", public_key)
    monkeypatch.setattr(settings, "ACCOUNT_PACKAGE_KDF_ITERATIONS", KDF_MIN_ITERATIONS)
    monkeypatch.setattr(
        AccountPackageService, "package_dir", classmethod(lambda cls: tmp_path)
    )
    clear_cache()
    yield
    clear_cache()


def _fresh_db(path, with_factory_admin: bool):
    """全新库；模型是懒加载的，建表前先导入全部模型。"""
    for name in list(models._MODULE_MAP.keys()):
        getattr(models, name)
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(autocommit=False, autoflush=False, bind=engine)()
    if with_factory_admin:
        db.add(
            User(
                username=FACTORY_ADMIN_USERNAME,
                hashed_password=get_password_hash(FACTORY_ADMIN_PASSWORD),
                role="super_admin",
                is_superuser=True,
                is_active=True,
                must_change_password=True,
                token_version=3,
            )
        )
        db.commit()
    return db


def _sealed_package() -> bytes:
    manifest = build_manifest(
        package_id=str(uuid.uuid4()),
        organization_code=ORG_CODE,
        organization_name="目标单位",
        target_machine_code=MACHINE_CODE,
        grants={"projects": "edit"},
        items=[
            {
                "username": "unit_admin",
                "full_name": "单位管理员",
                "credential_hash": get_password_hash("Initial#Pass2026"),
                "role": "admin",
                "data_scope": "org",
            }
        ],
    )
    return seal_package(
        manifest,
        password=PASSWORD,
        private_key_hex=settings.ACCOUNT_PACKAGE_SIGNING_KEY,
        iterations=KDF_MIN_ITERATIONS,
    )


def _factory_admin(db) -> User:
    return db.query(User).filter(User.username == FACTORY_ADMIN_USERNAME).first()


def test_pristine_import_keeps_factory_admin_untouched(tmp_path):
    """登录前导入不再强制改超管密码：出厂口令、首登改密标记、会话版本全部原样。"""
    db = _fresh_db(tmp_path / "target.db", with_factory_admin=True)
    raw = _sealed_package()
    service = AccountPackageService(db)

    preview = service.preview(raw, password=PASSWORD, machine_code=MACHINE_CODE)
    assert "factory_admin_rotation_required" not in preview

    result = service.confirm(raw, password=PASSWORD, machine_code=MACHINE_CODE)

    admin = _factory_admin(db)
    assert "factory_admin_rotated" not in result
    assert verify_password(FACTORY_ADMIN_PASSWORD, admin.hashed_password) is True
    assert admin.must_change_password is True, "首登仍须强制改密"
    assert admin.token_version == 3, "不得踢掉超管已有会话"
    assert admin.is_superuser is True
    # 包内账号正常创建
    created = db.query(User).filter(User.username == "unit_admin").one()
    assert created.organization_id == result["organization_id"]
    assert created.must_change_password is True
    assert verify_password("Initial#Pass2026", created.hashed_password) is True
    db.close()


def test_import_does_not_create_or_promote_super_admin(tmp_path):
    """没有任何超管时，导入也不会凭空造出超管（包内角色不含 super_admin）。"""
    db = _fresh_db(tmp_path / "empty.db", with_factory_admin=False)
    raw = _sealed_package()
    result = AccountPackageService(db).confirm(raw, password=PASSWORD, machine_code=MACHINE_CODE)

    assert db.query(User).filter(User.is_superuser.is_(True)).count() == 0
    assert result["users"][0]["username"] == "unit_admin"
    db.close()


def test_import_keeps_activated_super_admin_password(tmp_path):
    """已激活的超管（自定义密码 + 无需改密）同样不受导入影响。"""
    db = _fresh_db(tmp_path / "activated.db", with_factory_admin=True)
    admin = _factory_admin(db)
    admin.hashed_password = get_password_hash("Custom#Pass2026")
    admin.must_change_password = False
    admin.token_version = 9
    db.commit()

    AccountPackageService(db).confirm(_sealed_package(), password=PASSWORD, machine_code=MACHINE_CODE)

    db.refresh(admin)
    assert verify_password("Custom#Pass2026", admin.hashed_password) is True
    assert verify_password(FACTORY_ADMIN_PASSWORD, admin.hashed_password) is False
    assert admin.must_change_password is False
    assert admin.token_version == 9
    db.close()


def test_preview_and_confirm_never_return_password_material(tmp_path):
    """响应里不得出现任何口令字段（含历史 factory_admin_* 字段）。"""
    db = _fresh_db(tmp_path / "fields.db", with_factory_admin=True)
    raw = _sealed_package()
    service = AccountPackageService(db)
    preview = service.preview(raw, password=PASSWORD, machine_code=MACHINE_CODE)
    result = service.confirm(raw, password=PASSWORD, machine_code=MACHINE_CODE)

    for payload in (preview, result):
        text = repr(payload)
        assert FACTORY_ADMIN_PASSWORD not in text
        for forbidden in (
            "factory_admin_password",
            "factory_admin_rotated",
            "one_time_password",
            "initial_password",
            "new_password",
        ):
            assert forbidden not in text
    db.close()


def test_existing_org_import_appends_accounts_and_keeps_factory_admin(tmp_path):
    """目标组织已存在（同机导出后再导入）不再冲突：追加账号并合并授权，不动超管。"""
    db = _fresh_db(tmp_path / "merge.db", with_factory_admin=True)
    existing = Organization(code=ORG_CODE, name="已存在", level="1", is_active=True)
    db.add(existing)
    db.commit()
    admin = _factory_admin(db)

    result = AccountPackageService(db).confirm(
        _sealed_package(), password=PASSWORD, machine_code=MACHINE_CODE
    )
    assert result["organization_created"] is False
    assert result["organization_id"] == existing.id
    assert db.query(Organization).filter(Organization.code == ORG_CODE).count() == 1
    org = db.query(Organization).filter(Organization.code == ORG_CODE).first()
    assert org.name == "已存在"
    assert org.grant_version == 1
    assert [
        (grant.module_key, grant.level)
        for grant in db.query(OrgGrant).filter(OrgGrant.organization_id == existing.id)
    ] == [("projects", "edit")]
    imported = db.query(User).filter(User.username == "unit_admin").first()
    assert imported is not None and imported.organization_id == existing.id
    assert imported.must_change_password is True

    db.refresh(admin)
    assert verify_password(FACTORY_ADMIN_PASSWORD, admin.hashed_password) is True
    assert admin.token_version == 3
    db.close()
