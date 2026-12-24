"""v1.19.12 多数据空间：``auth.py`` 与 ``security.py`` 空间分支补测。"""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.core import security
from app.core.space_context import current_space, token_space_id

SPACE_ID = "sp_0123456789abcdef"


def _request():
    return SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))


@pytest.fixture
def registry_stub(monkeypatch):
    """隔离空间注册表（内存映射，不碰控制面 SQLite）。"""
    from app.core import space_registry as reg

    spaces = {}

    def get_space(sid):
        return spaces.get(sid)

    @contextmanager
    def fake_space_session(sid=None):
        yield MagicMock()

    monkeypatch.setattr(reg, "get_space", get_space)
    monkeypatch.setattr(reg, "space_session", fake_space_session)
    return spaces


class TestLoginSpaceSelector:
    @pytest.mark.asyncio
    async def test_invalid_space_id_returns_400(self, registry_stub):
        from app.api.v1.auth import auth as auth_mod
        from app.schemas.auth import LoginRequest

        req = LoginRequest(username="admin", password="password123", space_id="../evil")
        with pytest.raises(HTTPException) as ei:
            await auth_mod.login(req, _request(), db=MagicMock())
        assert ei.value.status_code == 400

    @pytest.mark.asyncio
    async def test_nonexistent_space_returns_404(self, registry_stub):
        from app.api.v1.auth import auth as auth_mod
        from app.schemas.auth import LoginRequest

        req = LoginRequest(username="admin", password="password123", space_id=SPACE_ID)
        with pytest.raises(HTTPException) as ei:
            await auth_mod.login(req, _request(), db=MagicMock())
        assert ei.value.status_code == 404

    @pytest.mark.asyncio
    async def test_inactive_space_returns_403(self, registry_stub):
        from app.api.v1.auth import auth as auth_mod
        from app.schemas.auth import LoginRequest

        registry_stub[SPACE_ID] = SimpleNamespace(id=SPACE_ID, status="quarantined")
        req = LoginRequest(username="admin", password="password123", space_id=SPACE_ID)
        with pytest.raises(HTTPException) as ei:
            await auth_mod.login(req, _request(), db=MagicMock())
        assert ei.value.status_code == 403

    @pytest.mark.asyncio
    async def test_active_non_default_space_login_uses_space_session(
        self, registry_stub, monkeypatch
    ):
        from app.api.v1.auth import auth as auth_mod
        from app.schemas.auth import LoginRequest

        registry_stub[SPACE_ID] = SimpleNamespace(id=SPACE_ID, status="active")
        sentinel = object()
        inner = AsyncMock(return_value=sentinel)
        monkeypatch.setattr(auth_mod, "_login_in_space", inner)

        req = LoginRequest(username="admin", password="password123", space_id=SPACE_ID)
        result = await auth_mod.login(req, _request(), db=MagicMock())
        assert result is sentinel
        # 会话来自 space_session（非默认 db），且在 current_space 上下文中
        assert inner.await_count == 1

    @pytest.mark.asyncio
    async def test_default_space_login_still_uses_default_db(self, monkeypatch):
        from app.api.v1.auth import auth as auth_mod
        from app.schemas.auth import LoginRequest

        sentinel = object()
        inner = AsyncMock(return_value=sentinel)
        monkeypatch.setattr(auth_mod, "_login_in_space", inner)
        req = LoginRequest(username="admin", password="password123", space_id=None)
        db = MagicMock()
        assert await auth_mod.login(req, _request(), db=db) is sentinel
        assert inner.await_args.args[2] is db

    def test_token_space_invalid_claim_falls_back_to_default(self):
        from app.api.v1.auth import auth as auth_mod

        assert auth_mod._token_space({"space_id": "not-a-space"}) == "default"


class TestTwoFactorVerifySpaceRouting:
    @pytest.mark.asyncio
    async def test_inactive_or_missing_space_rejected_401(
        self, registry_stub, monkeypatch
    ):
        from app.api.v1.auth import auth as auth_mod
        from app.schemas.auth import TwoFactorLoginVerifyRequest

        monkeypatch.setattr(
            auth_mod.token_manager, "decode_token", lambda _t: {"space_id": SPACE_ID}
        )
        req = TwoFactorLoginVerifyRequest(temp_token="tmp", code="123456")
        with pytest.raises(HTTPException) as ei:
            await auth_mod.two_factor_verify_login(req, _request(), db=MagicMock())
        assert ei.value.status_code == 401

        registry_stub[SPACE_ID] = SimpleNamespace(id=SPACE_ID, status="disabled")
        with pytest.raises(HTTPException) as ei2:
            await auth_mod.two_factor_verify_login(req, _request(), db=MagicMock())
        assert ei2.value.status_code == 401

    @pytest.mark.asyncio
    async def test_active_space_routed_to_space_session(
        self, registry_stub, monkeypatch
    ):
        from app.api.v1.auth import auth as auth_mod
        from app.schemas.auth import TwoFactorLoginVerifyRequest

        registry_stub[SPACE_ID] = SimpleNamespace(id=SPACE_ID, status="active")
        monkeypatch.setattr(
            auth_mod.token_manager, "decode_token", lambda _t: {"space_id": SPACE_ID}
        )
        sentinel = object()
        inner = AsyncMock(return_value=sentinel)
        monkeypatch.setattr(auth_mod, "_two_factor_verify_login_in_space", inner)

        req = TwoFactorLoginVerifyRequest(temp_token="tmp", code="123456")
        assert await auth_mod.two_factor_verify_login(req, _request(), db=MagicMock()) is sentinel
        assert inner.await_count == 1

    @pytest.mark.asyncio
    async def test_decode_failure_routes_to_default(self, monkeypatch):
        from app.api.v1.auth import auth as auth_mod
        from app.schemas.auth import TwoFactorLoginVerifyRequest

        monkeypatch.setattr(
            auth_mod.token_manager,
            "decode_token",
            MagicMock(side_effect=ValueError("bad token")),
        )
        sentinel = object()
        inner = AsyncMock(return_value=sentinel)
        monkeypatch.setattr(auth_mod, "_two_factor_verify_login_in_space", inner)
        req = TwoFactorLoginVerifyRequest(temp_token="bad", code="123456")
        assert await auth_mod.two_factor_verify_login(req, _request(), db=MagicMock()) is sentinel


class TestPublicConfigSpaces:
    @pytest.mark.asyncio
    async def test_public_config_empty_active_spaces_keeps_default(self, monkeypatch):
        from app.api.v1.auth import auth as auth_mod
        from app.core import space_registry as reg

        monkeypatch.setattr(reg, "list_spaces", lambda active_only=False: [])
        resp = await auth_mod.public_config()
        spaces = resp["data"]["spaces"]
        assert spaces == [
            {"id": "default", "display_name": "默认数据空间", "is_default": True}
        ]


class TestSecurityTokenSpaceResolution:
    def test_invalid_space_claim_rejected_401(self):
        with pytest.raises(HTTPException) as ei:
            security._resolve_token_space_id({"space_id": "bad-space"})
        assert ei.value.status_code == 401

    def test_token_space_mismatch_rejected_401(self):
        with current_space("default"):
            with pytest.raises(HTTPException) as ei:
                security._resolve_token_space_id({"space_id": SPACE_ID})
        assert ei.value.status_code == 401

    def test_non_default_space_inactive_rejected_401(self, registry_stub):
        with current_space(SPACE_ID):
            # get_space 返回 None
            with pytest.raises(HTTPException) as ei:
                security._resolve_token_space_id({"space_id": SPACE_ID})
            assert ei.value.status_code == 401

            registry_stub[SPACE_ID] = SimpleNamespace(id=SPACE_ID, status="archived")
            with pytest.raises(HTTPException) as ei2:
                security._resolve_token_space_id({"space_id": SPACE_ID})
            assert ei2.value.status_code == 401

    def test_non_default_space_active_returns_token_space(self, registry_stub):
        registry_stub[SPACE_ID] = SimpleNamespace(id=SPACE_ID, status="active")
        with current_space(SPACE_ID):
            assert security._resolve_token_space_id({"space_id": SPACE_ID}) == SPACE_ID


class TestSecurityTokenState:
    def test_non_default_space_blacklist_check_scoped(self, monkeypatch):
        from app.core import token_blacklist

        calls = []

        def fake_is_blacklisted(jti, *, space_id="default"):
            calls.append((jti, space_id))
            return False

        monkeypatch.setattr(token_blacklist, "is_blacklisted", fake_is_blacklisted)
        security._reject_invalid_token_state(
            {"jti": "jti-123", "type": "access"}, SPACE_ID
        )
        assert calls == [("jti-123", SPACE_ID)]

    def test_token_space_id_helper_consistency(self):
        assert token_space_id({"space_id": SPACE_ID}) == SPACE_ID
