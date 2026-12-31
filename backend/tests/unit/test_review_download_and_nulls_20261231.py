# -*- coding: utf-8 -*-
"""2026-12-31 全面复核补充回归：null 写入防护、包路径脱敏与原包下载闭环。

与 test_comprehensive_review_fixes_20261230.py（并行会话在改）相互独立，避免并发覆盖。
"""
from __future__ import annotations

import asyncio
import importlib
import pkgutil
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from starlette.responses import FileResponse

import app.models as _models_pkg
from app.core.database import get_db
from app.core.security import get_current_user
from app.models.base import Base

for _m in pkgutil.iter_modules(_models_pkg.__path__):
    importlib.import_module("app.models." + _m.name)


@pytest.fixture()
def db() -> Session:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _seed_org_user_budget(db: Session):
    from app.models.fund_budget import FundBudget
    from app.models.organization import Organization
    from app.models.user import User

    org = Organization(id=1, name="甲单位", code="520101", level="1", is_active=True)
    user = User(
        id=1, username="admin", hashed_password="x", role="admin",
        organization_id=1, is_active=True, is_superuser=False,
    )
    budget = FundBudget(
        year=2025, category="infrastructure", budget_amount=100,
        executed_amount=10, organization_id=1, created_by=1,
    )
    db.add_all([org, user, budget])
    db.commit()
    return user, budget


# ── 1. update_budget：显式 null 忽略，非 null 正常更新 ──────────────────────


def test_budget_update_ignores_explicit_nulls_and_updates_valid_fields(db):
    from app.api.v1.fund_budgets import BudgetUpdate, update_budget

    user, budget = _seed_org_user_budget(db)
    unchanged = asyncio.run(
        update_budget(
            budget.id,
            BudgetUpdate(
                year=None, category=None, budget_amount=None,
                executed_amount=None, used_amount=None,
            ),
            current_user=user,
            db=db,
        )
    )
    assert unchanged["year"] == 2025 and unchanged["category"] == "infrastructure"
    assert unchanged["budget_amount"] == 100.0 and unchanged["used_amount"] == 10.0

    updated = asyncio.run(
        update_budget(
            budget.id,
            BudgetUpdate(year=2026, category="education", budget_amount=250, used_amount=60),
            current_user=user,
            db=db,
        )
    )
    assert updated["year"] == 2026 and updated["category"] == "education"
    assert updated["budget_amount"] == 250.0 and updated["used_amount"] == 60.0


# ── 2. update_subscription：null 忽略后详情仍可读 ──────────────────────────


def test_subscription_update_ignores_null_name_report_type_format(db):
    from fastapi.testclient import TestClient

    from app.api.v1.data.data import reports as rmod
    from app.models.user import User

    admin = User(
        id=1, username="admin", hashed_password="x", role="admin",
        organization_id=1, is_active=True,
    )
    app = FastAPI()
    app.include_router(rmod.router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: admin
    client = TestClient(app, raise_server_exceptions=False)
    base = "/reports/subscriptions"

    created = client.post(base, json={
        "name": "月报", "report_type": "comprehensive", "format": "pdf", "frequency": "monthly",
    })
    assert created.status_code == 200, created.text
    sid = created.json()["id"]

    res = client.put(f"{base}/{sid}", json={
        "name": None, "report_type": None, "format": None, "output_format": None,
        "frequency": None, "year": None, "output_dir": None,
    })
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["name"] == "月报" and body["report_type"] == "comprehensive"
    assert body["format"] == "pdf" and body["year"] is None
    assert body["frequency"] == "monthly" and body["output_dir"] is None

    res2 = client.put(f"{base}/{sid}", json={"output_format": "excel"})
    assert res2.status_code == 200, res2.text
    assert res2.json()["format"] == "xlsx" and res2.json()["output_format"] == "xlsx"

    detail = client.get(f"{base}/{sid}")
    assert detail.status_code == 200 and detail.json()["format"] == "xlsx"


# ── 3. ReportPackage.to_dict：不泄露绝对路径 ───────────────────────────────


def test_report_package_to_dict_hides_absolute_file_path():
    from app.models.report_package import ReportPackage

    pkg = ReportPackage(file_path="/srv/exports/report_packages/abc.mrpack")
    d = pkg.to_dict()
    assert "file_path" not in d and d["file_name"] == "abc.mrpack"
    pkg.file_path = ""
    assert pkg.to_dict()["file_name"] is None


# ── 4. 原包下载：服务校验 + 中心/基层端点 ──────────────────────────────────


def _download_fixtures(session, units, tmp_path, monkeypatch):
    from tests.unit.test_report_package_api import _key, _raw

    _key(session, units.g1.id)
    raw = _raw(session, units.g1.id)
    pkg, _ = rps_import(session, raw)
    return pkg, raw


def rps_import(session, raw):
    from app.services import report_package_service as rps

    return rps.import_package(session, raw)


@pytest.fixture()
def pkg_env(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import sqlalchemy as sa
    from app.models.report_package import ReportPackage as RP, ReportReceipt
    from app.models.unit import Unit, UnitGrant
    from app.models.unit_package_key import UnitPackageKey
    from app.services import report_package_service as rps
    from app.services import unit_key_service

    engine = sa.create_engine(f"sqlite:///{(tmp_path / 'dl.db').as_posix()}")
    for tbl in (Unit.__table__, UnitGrant.__table__, UnitPackageKey.__table__,
                RP.__table__, ReportReceipt.__table__):
        tbl.create(engine)
    session = sessionmaker(bind=engine)()

    store: dict[str, str] = {}
    monkeypatch.setattr(unit_key_service.runtime_secrets, "set_secret",
                        lambda k, v: store.__setitem__(k, v))
    monkeypatch.setattr(unit_key_service.runtime_secrets, "get_secret",
                        lambda k: store.get(k, ""))
    root = tmp_path / "exports"
    monkeypatch.setattr(rps, "get_runtime_exports_path", lambda sub="": root / sub)

    center_row = Unit(unit_code="000000", name="汇总中心", unit_type="center")
    session.add(center_row)
    session.flush()
    g1 = Unit(unit_code="100001", name="甲乡", unit_type="grassroots", parent_id=center_row.id)
    g2 = Unit(unit_code="100002", name="乙乡", unit_type="grassroots", parent_id=center_row.id)
    session.add_all([g1, g2])
    session.commit()
    session.add_all([
        UnitGrant(unit_id=g1.id, form_code="form_a", grant_level="edit"),
        UnitGrant(unit_id=g2.id, form_code="form_a", grant_level="edit"),
    ])
    session.commit()
    try:
        yield session, SimpleNamespace(center=center_row, g1=g1, g2=g2), root, tmp_path
    finally:
        session.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_download_service_and_endpoints(pkg_env):
    from app.api.v1.center import download_center_report_package
    from app.api.v1.unit import download_my_unit_package
    from app.services import report_package_service as rps

    session, units, _root, tmp_path = pkg_env
    pkg, raw = _download_fixtures(session, units, tmp_path, None)
    pid = pkg.package_id

    # 服务层：unit_id=None 与匹配均成功
    path, filename = rps.get_package_file_for_download(session, pid)
    assert path.is_file() and filename.endswith(".mrpack")
    _, fn2 = rps.get_package_file_for_download(session, pid, unit_id=units.g1.id)
    assert fn2 == filename

    # 跨单位：按不存在处理
    with pytest.raises(rps.ReportPackageError) as ei:
        rps.get_package_file_for_download(session, pid, unit_id=units.g2.id)
    assert ei.value.code == rps.CODE_NOT_FOUND

    # 未知包
    with pytest.raises(rps.ReportPackageError) as ei_unknown:
        rps.get_package_file_for_download(session, str("0" * 32))
    assert ei_unknown.value.code == rps.CODE_NOT_FOUND

    # 基层端点：正常下载、跨单位 404、越权主体 403
    resp = await download_my_unit_package(
        pid, current_user=SimpleNamespace(id=2, unit_id=units.g1.id, principal_type="unit_admin"),
        db=session,
    )
    assert isinstance(resp, FileResponse) and Path(resp.path).is_file()
    with pytest.raises(HTTPException) as e_cross:
        await download_my_unit_package(
            pid, current_user=SimpleNamespace(id=3, unit_id=units.g2.id, principal_type="unit_admin"),
            db=session,
        )
    assert e_cross.value.status_code == 404
    with pytest.raises(HTTPException) as e_role:
        await download_my_unit_package(
            pid, current_user=SimpleNamespace(id=1, unit_id=units.g1.id, principal_type="center_admin"),
            db=session,
        )
    assert e_role.value.status_code == 403

    # 中心端点：正常下载、不存在 404、旧角色 403
    cresp = await download_center_report_package(
        pid, current_user=SimpleNamespace(id=1, principal_type="center_admin"), db=session
    )
    assert isinstance(cresp, FileResponse) and Path(cresp.path).is_file()
    with pytest.raises(HTTPException) as e_nf:
        await download_center_report_package(
            "11111111-1111-4111-8111-111111111111",
            current_user=SimpleNamespace(id=1, principal_type="center_admin"), db=session,
        )
    assert e_nf.value.status_code == 404
    with pytest.raises(HTTPException) as e_old:
        await download_center_report_package(
            pid, current_user=SimpleNamespace(id=9, role="super_admin", is_superuser=True),
            db=session,
        )
    assert e_old.value.status_code == 403

    # 边界分支：空路径 / 目录外路径 / 文件不存在 / 非法路径错误映射
    original = pkg.file_path
    pkg.file_path = ""
    session.flush()
    with pytest.raises(rps.ReportPackageError) as e_empty:
        rps.get_package_file_for_download(session, pid)
    assert e_empty.value.code == rps.CODE_NOT_FOUND

    pkg.file_path = str(tmp_path / "outside.mrpack")
    session.flush()
    with pytest.raises(rps.ReportPackageError) as e_out:
        rps.get_package_file_for_download(session, pid)
    assert e_out.value.code == rps.CODE_STATE
    with pytest.raises(HTTPException) as e_state_http:
        await download_my_unit_package(
            pid, current_user=SimpleNamespace(id=2, unit_id=units.g1.id, principal_type="unit_admin"),
            db=session,
        )
    assert e_state_http.value.status_code == 409

    pkg.file_path = original
    pkg.file_path = str(Path(original).parent / "missing.mrpack")
    session.flush()
    with pytest.raises(rps.ReportPackageError) as e_missing:
        rps.get_package_file_for_download(session, pid)
    assert e_missing.value.code == rps.CODE_NOT_FOUND
    session.rollback()
