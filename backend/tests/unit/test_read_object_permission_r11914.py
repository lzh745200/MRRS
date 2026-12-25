# -*- coding: utf-8 -*-
"""v1.19.14 读接口对象级数据权限回归（评审 #17）。

口径：不给全部 GET 加矩阵守卫；但对**导出 / 下载 / 预览 / 异步任务结果**
以及按 ID 查询的敏感对象（用户、组织、审计、密钥、财务、PII 详情）必须做
对象级数据权限校验：跨组织 / 跨用户 / 非超管访问一律 403 或 404。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException


def _stub(user_id, org_id, role="user", is_superuser=False, username=None):
    return SimpleNamespace(
        id=user_id,
        username=username or f"u{user_id}",
        role=role,
        is_superuser=is_superuser,
        is_active=True,
        organization_id=org_id,
        data_scope=None,
        permissions_list=[],
    )


def _session(client):
    from app.core.database import get_db

    gen = client.app.dependency_overrides[get_db]()
    return next(gen)


@pytest.fixture
def as_user(client):
    """切换当前登录用户；用例结束恢复依赖覆盖。"""
    from app.core.security import get_current_user

    original = client.app.dependency_overrides.copy()

    def switch(user):
        client.app.dependency_overrides[get_current_user] = lambda: user

    yield switch
    client.app.dependency_overrides = original


@pytest.fixture
def seeded(client):
    db = _session(client)
    from app.models.audit import AuditLog
    from app.models.export_task import ExportTask
    from app.models.fund import Fund
    from app.models.household import Household
    from app.models.organization import Organization
    from app.models.project import Project
    from app.models.supported_village import SupportedVillage
    from app.models.user import User

    db.add_all(
        [
            Organization(id=1, name="甲单位", code="GZ0001"),
            Organization(id=2, name="乙单位", code="GZ0002"),
            User(
                id=11, username="u_org1", hashed_password="x", role="user",
                organization_id=1, is_active=True,
            ),
            User(
                id=12, username="admin_org2", hashed_password="x", role="admin",
                organization_id=2, is_active=True,
            ),
            SupportedVillage(id=1, village_name="甲村", organization_id=1),
            Household(
                id=1, supported_village_id=1, household_name="甲户",
                organization_id=1, is_active=True,
            ),
            Fund(id=1, organization_id=1, amount=10, created_by=11),
            Project(id=1, name="甲项目", organization_id=1, created_by=11, is_active=True),
            AuditLog(id=101, user_id=11, username="u_org1", action="login", status="success"),
            ExportTask(
                id=1, task_id="t-other", user_id=99, export_type="reports", status="completed"
            ),
        ]
    )
    db.commit()
    return db


# ── 用户 / 组织 / 住户（按 ID 查询对象） ──────────────────────────────────


def test_user_detail_cross_org_denied(client, seeded, as_user):
    as_user(_stub(12, 2, role="admin", username="admin_org2"))
    resp = client.get("/api/v1/users/11")
    assert resp.status_code in (403, 404), resp.text[:200]


def test_org_detail_cross_org_denied(client, seeded, as_user):
    as_user(_stub(11, 2, role="user", username="u_org2"))
    resp = client.get("/api/v1/organizations/1")
    assert resp.status_code in (403, 404), resp.text[:200]


def test_household_detail_cross_org_denied(client, seeded, as_user):
    as_user(_stub(21, 2, role="user", username="u_org2"))
    resp = client.get("/api/v1/households/1")
    assert resp.status_code in (403, 404), resp.text[:200]


# ── 审计（按 ID 查询，按用户所属组织收口） ────────────────────────────────


def test_audit_log_detail_cross_org_hidden(client, seeded, as_user):
    as_user(_stub(12, 2, role="admin", username="admin_org2"))
    resp = client.get("/api/v1/audit/logs/101")
    assert resp.status_code in (403, 404), resp.text[:200]


# ── 导出 / 异步任务结果（跨用户） ─────────────────────────────────────────


def test_export_task_result_owner_only(client, seeded, as_user):
    as_user(_stub(11, 1, role="user", username="u_org1"))
    status_resp = client.get("/api/v1/async-export/status/t-other")
    assert status_resp.status_code == 403, status_resp.text[:200]
    download_resp = client.get("/api/v1/async-export/download/t-other")
    assert download_resp.status_code == 403, download_resp.text[:200]


# ── 备份文件 / 密钥（仅超级管理员） ───────────────────────────────────────


def test_backup_download_and_preview_require_superuser():
    from app.api.v1.system import backup as backup_api

    org_admin = SimpleNamespace(
        id=12, username="admin_org2", role="admin", is_superuser=False
    )
    for func, args in (
        (backup_api.download_backup, ("x.zip",)),
        (backup_api.preview_backup, ("x.zip",)),
    ):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(func(*args, db=None, current_user=org_admin))
        assert exc.value.status_code == 403
        assert "超级管理员" in exc.value.detail


def test_pii_key_status_admin_only():
    from app.api.v1.system import pii_key as pii_api

    normal = SimpleNamespace(id=11, username="u_org1", role="user", is_superuser=False)
    with pytest.raises(HTTPException) as exc:
        pii_api.get_pii_key_status(current_user=normal)
    assert exc.value.status_code == 403


# ── 财务：经费 / 项目按 ID 查询跨组织 ──────────────────────────────────────


def test_fund_detail_cross_org_denied(client, seeded, as_user):
    as_user(_stub(21, 2, role="user", username="u_org2"))
    resp = client.get("/api/v1/funds/1")
    assert resp.status_code in (403, 404), resp.text[:200]


def test_project_detail_cross_org_denied(client, seeded, as_user):
    as_user(_stub(21, 2, role="user", username="u_org2"))
    resp = client.get("/api/v1/projects/1")
    assert resp.status_code in (403, 404), resp.text[:200]


def test_same_org_fund_detail_still_readable(client, seeded, as_user):
    """同组织用户仍可读取（防止「全部 403」的假通过）。"""
    as_user(_stub(11, 1, role="user", username="u_org1"))
    resp = client.get("/api/v1/funds/1")
    assert resp.status_code == 200, resp.text[:200]
