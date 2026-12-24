"""v1.19.12: 管理员重置密码只允许本组织非超级管理员账号。"""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from fastapi import HTTPException

from app.api.v1.auth import users as us


def _actor(**kwargs):
    values = dict(
        id=1, username="dept_admin", role="admin", is_superuser=True,
        organization_id=10,
    )
    values.update(kwargs)
    return SimpleNamespace(**values)


def _target(**kwargs):
    values = dict(
        id=2, username="staff", role="user", is_superuser=False,
        organization_id=10, hashed_password="old_hash", must_change_password=False,
        credential_expires_at=None, is_active=True, revoke_all_tokens=Mock(),
    )
    values.update(kwargs)
    return SimpleNamespace(**values)


def _db(target):
    db = Mock()
    db.query.return_value.filter.return_value.first.return_value = target
    return db


@pytest.mark.asyncio
async def test_rejects_any_super_admin_target_even_for_super_admin_caller():
    actor = _actor(role="super_admin", is_superuser=True)
    target = _target(role="super_admin", is_superuser=True)
    body = us.AdminResetPasswordBody(new_password="Str0ng!Passw0rd")
    with patch.object(us, "require_admin"), patch("app.utils.audit_logger.AuditLogger.log") as audit:
        with pytest.raises(HTTPException) as exc:
            await us.admin_reset_password(2, body, actor, _db(target))
    assert exc.value.status_code == 403
    assert exc.value.detail == "不允许重置超级管理员密码"
    assert audit.call_args.kwargs["action"] == "admin_reset_password_denied"


@pytest.mark.asyncio
async def test_rejects_cross_organization_target():
    actor = _actor()
    target = _target(organization_id=11)
    body = us.AdminResetPasswordBody(new_password="Str0ng!Passw0rd")
    with patch.object(us, "require_admin"), patch("app.utils.audit_logger.AuditLogger.log"):
        with pytest.raises(HTTPException) as exc:
            await us.admin_reset_password(2, body, actor, _db(target))
    assert exc.value.status_code == 403
    assert exc.value.detail == "仅允许重置本组织用户的密码"


@pytest.mark.asyncio
async def test_rejects_organization_null_vs_non_null():
    actor = _actor(organization_id=None)
    target = _target(organization_id=11)
    body = us.AdminResetPasswordBody(new_password="Str0ng!Passw0rd")
    with patch.object(us, "require_admin"), patch("app.utils.audit_logger.AuditLogger.log"):
        with pytest.raises(HTTPException) as exc:
            await us.admin_reset_password(2, body, actor, _db(target))
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_success_clears_lock_and_notifies_without_exposing_password():
    actor = _actor()
    target = _target(organization_id=None)
    actor.organization_id = None
    db = _db(target)
    body = us.AdminResetPasswordBody(new_password="Str0ng!Passw0rd")
    lockout = Mock()
    with (
        patch.object(us, "require_admin"),
        patch("app.utils.audit_logger.AuditLogger.log"),
        patch("app.core.security.PasswordPolicy.validate", return_value=(True, "")),
        patch.object(us, "get_password_hash", return_value="new_hash"),
        patch.object(us, "safe_commit"),
        patch("app.services.lockout_service.get_lockout_service", return_value=lockout),
    ):
        result = await us.admin_reset_password(2, body, actor, db)
    assert result["code"] == 200
    lockout.clear.assert_called_once_with(target, db)
    assert target.hashed_password == "new_hash"
    assert target.must_change_password is True
