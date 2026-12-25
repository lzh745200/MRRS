# -*- coding: utf-8 -*-
"""v1.19.14 试点单位写守卫真实链路（#15 / #16）：正反例 + 单位切换 + 只读 POST。

复用 `test_grant_guard_enforce_chain` 的真实账号包导入矩阵与真实令牌链路：
- 只读模块写 403（反例）/ 可操作模块写放行（正例）；
- 批量接口、导出接口按模块解析（非未映射）；
- 超管停用矩阵（仅超管）→ 写守卫对该单位回落 legacy（绕过）；恢复后重新拦截；
- 只读 POST（预检）在 enforce 下不被写守卫拦截；
- 影子模式记录 would_block 指标。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.core import grant_guard as gg
from app.core import guard_metrics as gm
from app.core.config import settings
from app.services import effective_grant_service as egs
from tests.unit.test_grant_guard_enforce_chain import (  # noqa: F401 - 复用真实链路夹具
    EDITABLE,
    EDITABLE_PATH,
    READ_ONLY,
    READ_ONLY_PATH,
    guard,
    imported,
)


def _run(coro):
    import asyncio

    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _reset_guard_metrics():
    gm.reset()
    yield
    gm.reset()


class TestPilotPositiveNegative:
    def test_editable_module_write_allowed(self, guard):
        request, _ = guard("enforce", "POST", EDITABLE_PATH)
        assert _run(gg.enforce_write_grant(request)) is None
        # 放行也留影子记录（对账覆盖：decisions+1 且 would_block=0）
        snap = gm.snapshot()["write"]
        assert snap["decisions"] == 1 and snap["would_block"] == 0

    def test_readonly_module_write_denied(self, guard):
        request, _ = guard("enforce", "POST", f"{READ_ONLY_PATH}/1")
        with pytest.raises(HTTPException) as exc:
            _run(gg.enforce_write_grant(request))
        assert exc.value.status_code == 403

    def test_batch_and_export_routes_are_mapped_modules(self, guard):
        """批量接口 / 导出接口不是未映射：按模块级别仲裁（默认 none → 403，不是『映射缺失』文案）。"""
        for path in ("/api/v1/batch/execute", "/api/v1/export/execute"):
            request, _ = guard("enforce", "POST", path)
            with pytest.raises(HTTPException) as exc:
                _run(gg.enforce_write_grant(request))
            assert exc.value.status_code == 403
            assert "映射" not in exc.value.detail  # 已映射 → 走模块级别拒绝

    def test_readonly_post_precheck_not_blocked(self, guard):
        request, _ = guard("enforce", "POST", "/api/v1/system/spaces/restore/precheck")
        assert _run(gg.enforce_write_grant(request)) is None

    def test_shadow_records_would_block_metric(self, guard):
        request, _ = guard("shadow", "POST", f"{READ_ONLY_PATH}/1")
        _run(gg.enforce_write_grant(request))
        snap = gm.snapshot()["write"]
        assert snap["would_block"] == 1 and snap["blocked"] == 0
        assert snap["by_module"][READ_ONLY]["would_block"] == 1


class TestPilotOrgMatrixToggle:
    def test_superadmin_suspend_bypasses_guard_and_resume_restores(self, imported, guard):
        """矩阵停用 = 写守卫回落 legacy（绕过）；仅超管可停用，恢复后重新拦截。"""
        from app.api.v1 import org_grants as org_grants_api

        staff = imported.query(__import__("app.models.user", fromlist=["User"]).User).filter_by(
            username="staff"
        ).first()
        org_id = staff.organization_id
        super_admin = SimpleNamespace(id=1, username="root", role="super_admin", is_superuser=True)
        assert egs.get_grant_matrix(imported, staff).active is True

        request, _ = guard("enforce", "POST", f"{READ_ONLY_PATH}/1")
        with pytest.raises(HTTPException):
            _run(gg.enforce_write_grant(request))

        # 超管停用矩阵 → matrix.active=False → 守卫放行（绕过）
        org_grants_api.set_org_grant_active(
            org_id,
            org_grants_api.GrantActiveRequest(active=False),
            db=imported,
            current_user=super_admin,
            _confirm=None,
        )
        egs.clear_cache()
        assert egs.get_grant_matrix(imported, staff).active is False
        _run(gg.enforce_write_grant(request))

        try:
            # 恢复矩阵 → 重新拦截
            org_grants_api.set_org_grant_active(
                org_id,
                org_grants_api.GrantActiveRequest(active=True),
                db=imported,
                current_user=super_admin,
                _confirm=None,
            )
            egs.clear_cache()
            assert egs.get_grant_matrix(imported, staff).active is True
            with pytest.raises(HTTPException):
                _run(gg.enforce_write_grant(request))
        finally:
            # 夹具是模块级：无论断言如何都确保恢复启用状态
            if egs.is_org_grant_suspended(imported, staff.organization_id):
                org_grants_api.set_org_grant_active(
                    org_id,
                    org_grants_api.GrantActiveRequest(active=True),
                    db=imported,
                    current_user=super_admin,
                    _confirm=None,
                )
                egs.clear_cache()

    def test_ordinary_admin_cannot_suspend(self, imported):
        from app.api.v1 import org_grants as org_grants_api
        from app.models.user import User

        staff = imported.query(User).filter_by(username="staff").first()
        ordinary_admin = SimpleNamespace(id=2, username="admin", role="admin", is_superuser=False)
        with pytest.raises(HTTPException) as exc:
            org_grants_api.set_org_grant_active(
                staff.organization_id,
                org_grants_api.GrantActiveRequest(active=False),
                db=imported,
                current_user=ordinary_admin,
                _confirm=None,
            )
        assert exc.value.status_code == 403
        assert egs.is_org_grant_suspended(imported, staff.organization_id) is False


def test_emergency_switch_disables_write_guard(imported, guard, monkeypatch):
    """环境级紧急回退开关：打开后即使 GRANT_GUARD_MODE=enforce 也不拦截。"""
    monkeypatch.setattr(settings, "GUARD_EMERGENCY_DISABLED", True)
    monkeypatch.setattr(settings, "GRANT_GUARD_MODE", "enforce")
    request, _ = guard("enforce", "POST", f"{READ_ONLY_PATH}/1")
    assert gg.current_mode() == gg.MODE_OFF
    assert _run(gg.enforce_write_grant(request)) is None


def test_real_http_pilot_positive_negative_and_read_only_post(client, monkeypatch):
    """试点单位真实 HTTP 链路（评审 #15/#16）：经 FastAPI 依赖与路由表裁决。

    正例：edit 模块写请求进入端点（非 403）；
    反例：view 模块写请求被 403 拦下；
    只读 POST（新增分类的查询接口）在 enforce 下不被写守卫拦截。
    """
    from app.core.database import get_db
    from app.core.security import create_access_token
    from app.models.org_grant import OrgGrant
    from app.models.organization import Organization
    from app.models.user import User
    from app.services import effective_grant_service as grants

    gen = client.app.dependency_overrides[get_db]()
    db = next(gen)
    db.add_all(
        [
            Organization(id=1, name="试点单位", code="C900"),
            User(
                id=11, username="staff", hashed_password="x", role="user",
                organization_id=1, is_active=True,
            ),
            OrgGrant(organization_id=1, module_key="projects", level="view"),
            OrgGrant(organization_id=1, module_key="villages", level="edit"),
        ]
    )
    db.commit()
    grants.clear_cache()
    monkeypatch.setattr(settings, "GRANT_GUARD_MODE", "enforce")

    headers = {"Authorization": f"Bearer {create_access_token({'sub': 'staff'})}"}

    denied = client.post("/api/v1/projects", json={"name": "x"}, headers=headers)
    assert denied.status_code == 403, denied.text[:200]
    assert "录入权限" in denied.text

    allowed = client.post("/api/v1/supported-villages", json={}, headers=headers)
    assert allowed.status_code != 403, allowed.text[:200]

    query_post = client.post(
        "/api/v1/reports/analytics/filter", json={"filters": {}}, headers=headers
    )
    assert query_post.status_code != 403, query_post.text[:200]
