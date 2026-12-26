"""B4：兼容期访问边界（require_compat_boundary 语义）测试。

覆盖：principal_type 识别、路由分类、新主体访问 legacy/center/unit 的放行与 403、
is_admin/is_superuser 不构成旁路、审计失败不改变拒绝结论、单位归属校验。
"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core import compat_boundary as cb
from app.core import security as sec


def _user(principal_type=None, **kwargs):
    data = {"username": "u1", "role": "user", "is_superuser": False}
    if principal_type is not None:
        data["principal_type"] = principal_type
    data.update(kwargs)
    return SimpleNamespace(**data)


def _req(path):
    return SimpleNamespace(url=SimpleNamespace(path=path))


@pytest.fixture(autouse=True)
def _stub_audit_v2():
    """B3：拒绝时还会写 audit_logs_v2；单测不连库，统一打桩。"""
    with patch("app.core.audit_v2.append_audit_v2_safe") as mock_v2:
        yield mock_v2


class TestPrincipalType:
    def test_legacy_none_or_invalid(self):
        assert cb.get_principal_type(_user()) is None
        assert cb.get_principal_type(SimpleNamespace(principal_type=123)) is None
        assert cb.get_principal_type(SimpleNamespace(principal_type="super_admin")) is None

    def test_valid_types(self):
        for pt in ("center_admin", "unit_admin", "filler"):
            assert cb.get_principal_type(_user(pt)) == pt


class TestClassifyRoute:
    def test_classes(self):
        assert cb.classify_route("/api/v1/center/units") == "center"
        assert cb.classify_route("/api/v1/unit/forms") == "unit"
        assert cb.classify_route("/api/v1/auth/login") == "public"
        assert cb.classify_route("/api/v1/public-config") == "public"
        assert cb.classify_route("/health") == "public"
        assert cb.classify_route("/api/v1/supported-villages") == "legacy"
        assert cb.classify_route("") == "legacy"


class TestEnforceCompatBoundary:
    def test_legacy_account_unaffected(self):
        assert cb.enforce_compat_boundary(_user(), "/api/v1/supported-villages") is None

    def test_public_route_allowed_for_new_principal(self):
        assert cb.enforce_compat_boundary(_user("filler"), "/api/v1/auth/me") is None

    def test_center_admin_on_center_route_allowed(self):
        assert cb.enforce_compat_boundary(_user("center_admin"), "/api/v1/center/units") is None

    def test_unit_principal_on_center_route_denied(self):
        with patch("app.utils.audit_logger.log_audit") as audit:
            with pytest.raises(HTTPException) as exc:
                cb.enforce_compat_boundary(_user("unit_admin"), "/api/v1/center/units")
        assert exc.value.status_code == 403
        assert "兼容期访问边界" in exc.value.detail
        audit.assert_called_once()
        assert audit.call_args[0][0] == "compat_denied"

    def test_center_admin_on_unit_route_denied(self):
        with patch("app.utils.audit_logger.log_audit"):
            with pytest.raises(HTTPException) as exc:
                cb.enforce_compat_boundary(_user("center_admin"), "/api/v1/unit/forms")
        assert exc.value.status_code == 403

    def test_unit_principals_on_unit_route_allowed(self):
        assert cb.enforce_compat_boundary(_user("unit_admin"), "/api/v1/unit/forms") is None
        assert cb.enforce_compat_boundary(_user("filler"), "/api/v1/unit/forms") is None

    def test_new_principal_on_legacy_route_denied(self):
        for pt in ("center_admin", "unit_admin", "filler"):
            with patch("app.utils.audit_logger.log_audit"):
                with pytest.raises(HTTPException) as exc:
                    cb.enforce_compat_boundary(_user(pt), "/api/v1/supported-villages")
            assert exc.value.status_code == 403

    def test_is_admin_does_not_bypass(self):
        admin_like = _user("unit_admin", role="super_admin", is_superuser=True)
        with patch("app.utils.audit_logger.log_audit"):
            with pytest.raises(HTTPException) as exc:
                cb.enforce_compat_boundary(admin_like, "/api/v1/system/users")
        assert exc.value.status_code == 403

    def test_audit_failure_still_denies(self):
        with patch("app.utils.audit_logger.log_audit", side_effect=RuntimeError("audit down")):
            with pytest.raises(HTTPException) as exc:
                cb.enforce_compat_boundary(_user("filler"), "/api/v1/supported-villages")
        assert exc.value.status_code == 403


class TestEnforceForRequest:
    def test_request_path_checked(self):
        with patch("app.utils.audit_logger.log_audit"):
            with pytest.raises(HTTPException):
                cb.enforce_compat_boundary_for_request(_user("filler"), _req("/api/v1/supported-villages"))

    def test_missing_request_or_path_is_noop(self):
        assert cb.enforce_compat_boundary_for_request(_user("filler"), None) is None
        assert cb.enforce_compat_boundary_for_request(_user("filler"), SimpleNamespace(url=None)) is None
        assert cb.enforce_compat_boundary_for_request(
            _user("filler"), SimpleNamespace(url=SimpleNamespace(path=None))
        ) is None


class TestUnitScope:
    def test_legacy_account_unaffected(self):
        assert cb.require_unit_scope(_user(), 999) is None

    def test_center_admin_cannot_touch_unit_detail(self):
        with pytest.raises(HTTPException) as exc:
            cb.require_unit_scope(_user("center_admin", unit_id=1), 1)
        assert exc.value.status_code == 403
        assert "汇总中心" in exc.value.detail

    def test_unit_principal_own_unit_allowed(self):
        assert cb.require_unit_scope(_user("unit_admin", unit_id=10), 10) is None
        assert cb.require_unit_scope(_user("filler", unit_id=10), "10") is None

    def test_unit_principal_cross_unit_denied(self):
        with pytest.raises(HTTPException) as exc:
            cb.require_unit_scope(_user("filler", unit_id=10), 11)
        assert exc.value.status_code == 403
        assert "其他单位" in exc.value.detail

    def test_unit_principal_missing_own_unit_denied(self):
        with pytest.raises(HTTPException):
            cb.require_unit_scope(_user("filler"), 10)


class TestGetCurrentUserIntegration:
    """路由依赖层集成：get_current_user 实际调用兼容边界（is_admin 不旁路）。"""

    def _db_with(self, user):
        db = MagicMock(spec=Session)
        db.query.return_value.filter.return_value.first.return_value = user
        return db

    async def _call(self, user, path):
        db = self._db_with(user)
        req = SimpleNamespace(url=SimpleNamespace(path=path))
        with patch.object(
            sec, "decode_token", return_value={"sub": user.username, "type": "access"}
        ):
            return await sec.get_current_user(
                credentials=SimpleNamespace(credentials="tok"), db=db, request=req
            )

    @pytest.mark.asyncio
    async def test_new_principal_on_legacy_route_403_and_audited(self):
        user = SimpleNamespace(
            id=1, username="u1", role="super_admin", is_superuser=True, is_active=True,
            must_change_password=False, token_version_safe=0, principal_type="filler",
        )
        with patch("app.core.audit_v2.append_audit_v2_safe") as audit_v2, \
                patch("app.utils.audit_logger.log_audit") as audit_old:
            with pytest.raises(HTTPException) as exc:
                await self._call(user, "/api/v1/supported-villages")
        assert exc.value.status_code == 403
        assert audit_v2.call_args.kwargs["action"] == "compat_denied"
        assert audit_old.call_args[0][0] == "compat_denied"

    @pytest.mark.asyncio
    async def test_new_principal_on_own_namespace_allowed(self):
        user = SimpleNamespace(
            id=2, username="u2", role="user", is_superuser=False, is_active=True,
            must_change_password=False, token_version_safe=0, principal_type="center_admin",
        )
        result = await self._call(user, "/api/v1/center/units")
        assert result is user

    @pytest.mark.asyncio
    async def test_legacy_account_unaffected(self):
        user = SimpleNamespace(
            id=3, username="legacy", role="admin", is_superuser=False, is_active=True,
            must_change_password=False, token_version_safe=0,
        )
        result = await self._call(user, "/api/v1/supported-villages")
        assert result is user


class TestPrincipalGuards:
    def test_require_center_principal(self):
        cb.require_center_principal(_user("center_admin"))
        for user in (_user(), _user("unit_admin"), _user("filler")):
            with pytest.raises(HTTPException) as exc:
                cb.require_center_principal(user)
            assert exc.value.status_code == 403

    def test_require_unit_principal(self):
        assert cb.require_unit_principal(_user("unit_admin", unit_id=10)) == "unit_admin"
        assert cb.require_unit_principal(_user("filler", unit_id=10)) == "filler"
        for user in (_user("center_admin", unit_id=10), _user()):
            with pytest.raises(HTTPException) as exc:
                cb.require_unit_principal(user)
            assert exc.value.status_code == 403
        with pytest.raises(HTTPException) as exc:
            cb.require_unit_principal(_user("unit_admin", unit_id=None))
        assert exc.value.status_code == 403
