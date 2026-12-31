# -*- coding: utf-8 -*-
"""P1 per-admin 离线恢复密钥：服务、管理端点与本机重置端点测试。"""
from __future__ import annotations

import importlib
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.orm import sessionmaker

from app.api.v1.machine_code import AdminRecoveryResetRequest, reset_admin_with_recovery_key
from app.api.v1.system import admin as admin_api
from app.core.security import get_password_hash, verify_password
from app.models import _MODULE_MAP
from app.models.admin_recovery_key import AdminRecoveryKey
from app.models.user import User
from app.services import admin_recovery_service as svc
from app.services.admin_recovery_service import RecoveryKeyError


@pytest.fixture()
def session(tmp_path):
    for mod_path in set(_MODULE_MAP.values()):
        importlib.import_module(f"app.models{mod_path}")
    engine = sa.create_engine(f"sqlite:///{(tmp_path / 'rk.db').as_posix()}")
    User.__table__.create(engine)
    AdminRecoveryKey.__table__.create(engine)
    db = sessionmaker(bind=engine)()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _user(session, username="admin", *, role="admin", active=True, must_change=True):
    row = User(
        username=username,
        hashed_password=get_password_hash("OldPass123!"),
        role=role,
        is_active=active,
        must_change_password=must_change,
        failed_login_count=3,
        token_version=1,
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


class TestRecoveryService:
    def test_generate_key_format_and_reissue_revokes_old(self, session):
        user = _user(session)
        raw1, row1 = svc.generate_key(session, user)
        assert re.fullmatch(r"MRRS(?:-[A-Z2-9]{4}){8}", raw1)
        assert row1.key_hint == raw1[-4:]
        assert row1.status == "active" and row1.user_id == user.id and row1.username == "admin"
        assert raw1 not in (row1.key_hash or "")
        assert row1.to_dict()["key_hint"] == raw1[-4:]
        assert "key_hash" not in row1.to_dict()
        assert svc.get_active_key(session, user.id).id == row1.id

        raw2, row2 = svc.generate_key(session, user)
        session.refresh(row1)
        assert row1.status == "revoked" and row1.revoked_at is not None
        assert row2.id != row1.id and raw2 != raw1
        assert svc.get_active_key(session, user.id).id == row2.id

    def test_normalize_and_validate_password(self):
        assert svc.normalize_recovery_key("mrrs-abcd-efgh") == "ABCDEFGH"
        assert svc.normalize_recovery_key("ab cd-ef") == "ABCDEF"
        assert svc.normalize_recovery_key("") == ""
        for bad in ("short", "x" * 129):
            with pytest.raises(RecoveryKeyError) as ei:
                svc._validate_new_password(bad)
            assert ei.value.code == svc.CODE_PASSWORD
        svc._validate_new_password("x" * 8)
        svc._validate_new_password("x" * 128)

    def test_revoke_active_key(self, session):
        user = _user(session)
        with pytest.raises(RecoveryKeyError) as ei:
            svc.revoke_active_key(session, user.id)
        assert ei.value.code == svc.CODE_NOT_FOUND
        _raw, row = svc.generate_key(session, user)
        revoked = svc.revoke_active_key(session, user.id)
        assert revoked.id == row.id and revoked.status == "revoked"
        assert revoked.revoked_at is not None
        assert svc.get_active_key(session, user.id) is None

    def test_use_key_rejects_bad_inputs_before_consuming(self, session):
        user = _user(session)
        raw, row = svc.generate_key(session, user)
        # 新密码长度不合规：不消耗密钥、不计失败次数
        with pytest.raises(RecoveryKeyError) as ei:
            svc.use_key(session, username="admin", recovery_key="wrong", new_password="short")
        assert ei.value.code == svc.CODE_PASSWORD
        session.refresh(row)
        assert row.status == "active" and row.failed_attempts == 0

        # 用户不存在 / 停用 / 非管理员 → 统一提示
        for kwargs in (
            {"username": "nobody"},
            {"username": "inactive"},
            {"username": "normal"},
        ):
            if kwargs["username"] == "inactive":
                _user(session, "inactive", active=False)
            if kwargs["username"] == "normal":
                _user(session, "normal", role="user")
            with pytest.raises(RecoveryKeyError) as e2:
                svc.use_key(session, recovery_key=raw, new_password="NewPass123!", **kwargs)
            assert str(e2.value) == svc.GENERIC_INVALID_MESSAGE

    def test_use_key_without_active_or_wrong_key_and_lockout(self, session):
        user = _user(session)
        with pytest.raises(RecoveryKeyError) as ei:
            svc.use_key(session, username="admin", recovery_key="x", new_password="NewPass123!")
        assert str(ei.value) == svc.GENERIC_INVALID_MESSAGE

        raw, row = svc.generate_key(session, user)
        for _ in range(svc.MAX_FAILED_ATTEMPTS - 1):
            with pytest.raises(RecoveryKeyError):
                svc.use_key(session, username="admin", recovery_key="WRONG", new_password="NewPass123!")
        session.refresh(row)
        assert row.status == "active" and row.failed_attempts == svc.MAX_FAILED_ATTEMPTS - 1
        # 第 5 次失败 → 自动吊销
        with pytest.raises(RecoveryKeyError):
            svc.use_key(session, username="admin", recovery_key="WRONG", new_password="NewPass123!")
        session.refresh(row)
        assert row.status == "revoked" and row.revoked_at is not None
        # 吊销后即使原密钥正确也失效
        with pytest.raises(RecoveryKeyError) as e3:
            svc.use_key(session, username="admin", recovery_key=raw, new_password="NewPass123!")
        assert str(e3.value) == svc.GENERIC_INVALID_MESSAGE

    def test_use_key_success_one_time(self, session):
        user = _user(session)
        user.locked_until = svc.utcnow()
        session.commit()
        raw, row = svc.generate_key(session, user)
        # 归一化（小写、无前缀/分隔符）也能匹配
        plain_compact = raw.replace("MRRS-", "").replace("-", "").lower()
        updated = svc.use_key(
            session, username="admin", recovery_key=plain_compact, new_password="NewPass123!"
        )
        session.refresh(row)
        assert row.status == "used" and row.used_at is not None
        assert updated.must_change_password is False
        assert updated.failed_login_count == 0 and updated.locked_until is None
        assert updated.token_version == 2
        assert verify_password("NewPass123!", updated.hashed_password)
        assert not verify_password("OldPass123!", updated.hashed_password)
        # 一次性：再次使用同一密钥失败
        with pytest.raises(RecoveryKeyError):
            svc.use_key(session, username="admin", recovery_key=raw, new_password="Another123!")


class TestAdminRecoveryApi:
    async def test_admin_endpoints(self, session, monkeypatch):
        admin = _user(session, "root", role="super_admin")
        normal = _user(session, "bob", role="user")
        audit = MagicMock()
        monkeypatch.setattr(admin_api, "log_audit", audit)

        status = await admin_api.get_admin_recovery_key(db=session, current_user=admin)
        assert status["data"]["active"] is False and status["data"]["key"] is None

        created = await admin_api.create_admin_recovery_key(
            db=session, current_user=admin, _confirm=None
        )
        key = created["data"]["recovery_key"]
        assert key.startswith("MRRS-")
        assert audit.call_args.args[0].value == "admin_recovery_key_generate"

        status2 = await admin_api.get_admin_recovery_key(db=session, current_user=admin)
        assert status2["data"]["active"] is True
        assert status2["data"]["key"]["key_hint"] == key[-4:]

        revoked = await admin_api.delete_admin_recovery_key(
            db=session, current_user=admin, _confirm=None
        )
        assert revoked["data"]["status"] == "revoked"
        assert audit.call_args.args[0].value == "admin_recovery_key_revoke"
        # 再吊销 → 404
        with pytest.raises(HTTPException) as ei:
            await admin_api.delete_admin_recovery_key(db=session, current_user=admin, _confirm=None)
        assert ei.value.status_code == 404

        # 非管理员被拒
        for coro in (
            admin_api.get_admin_recovery_key(db=session, current_user=normal),
            admin_api.create_admin_recovery_key(db=session, current_user=normal, _confirm=None),
            admin_api.delete_admin_recovery_key(db=session, current_user=normal, _confirm=None),
        ):
            with pytest.raises(HTTPException) as e2:
                await coro
            assert e2.value.status_code in (403, 401)


class TestResetEndpoint:
    @pytest.fixture()
    def request_loopback(self):
        return SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))

    async def _call(self, session, req, payload, **patch_kw):
        rate = AsyncMock(return_value=patch_kw.pop("rate", True))
        audit = MagicMock()
        worklog = MagicMock()
        with (
            patch.object(svc_module(), "check_rate_limit", rate),
            patch.object(svc_module(), "get_client_ip", return_value="127.0.0.1"),
            patch.object(svc_module(), "log_audit", audit),
            patch.object(svc_module(), "write_work_log", worklog),
        ):
            result = await reset_admin_with_recovery_key(req, payload, db=session)
        return result, rate, audit, worklog

    async def test_reset_success_and_errors(self, session, request_loopback):
        user = _user(session, "admin", role="admin")
        raw, _row = svc.generate_key(session, user)
        payload = AdminRecoveryResetRequest(
            username="admin", recovery_key=raw, new_password="ResetPass123!"
        )
        result, rate, audit, worklog = await self._call(session, request_loopback, payload)
        assert result["code"] == 200 and result["data"]["password_reset"] is True
        assert "password" not in result["data"]
        rate.assert_awaited_once()
        audit.assert_called_once()
        worklog.assert_called_once()
        assert verify_password("ResetPass123!", session.get(User, user.id).hashed_password)

        # 限流失败 → 429
        with pytest.raises(HTTPException) as ei:
            await self._call(session, request_loopback, payload, rate=False)
        assert ei.value.status_code == 429
        # 非本机 → 403
        remote = SimpleNamespace(client=SimpleNamespace(host="10.0.0.8"))
        with pytest.raises(HTTPException) as e2:
            await self._call(session, remote, payload)
        assert e2.value.status_code == 403
        # 服务校验失败（密钥已使用）→ 400
        with pytest.raises(HTTPException) as e3:
            await self._call(session, request_loopback, payload)
        assert e3.value.status_code == 400
        # 新密码过短 → 400 明文提示
        with pytest.raises(HTTPException) as e4:
            await self._call(
                session, request_loopback,
                AdminRecoveryResetRequest(username="admin", recovery_key="x", new_password="123"),
            )
        assert e4.value.status_code == 400 and "8-128" in e4.value.detail


def svc_module():
    import app.api.v1.machine_code as module

    return module
