# -*- coding: utf-8 -*-
"""读接口守卫（enforce_read_grant）与模式集中读取的接线/分支覆盖。"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app.core import grant_guard as gg


def _req(method="GET", path="/api/v1/projects"):
    return SimpleNamespace(method=method, url=SimpleNamespace(path=path), headers={})


class TestWiring:
    def test_read_guard_is_registered_on_app(self):
        from app.main import app

        deps = {getattr(d, "dependency", None) for d in app.router.dependencies}
        assert gg.enforce_read_grant in deps

    def test_default_read_mode_is_off(self):
        from app.core.config import settings

        assert settings.READ_GUARD_MODE == "off"


class FakeMatrix:
    """与 GrantMatrix 同口径的替身（can_view / level 是方法）。"""

    def __init__(self, active=True, visible=True, level="view"):
        self.active = active
        self._visible = visible
        self._level = level

    def can_view(self, _module):
        return self._visible

    def level(self, _module):
        return self._level


@pytest.fixture
def env(monkeypatch):
    """准备可观察的 db/user/matrix 替身。"""
    state = SimpleNamespace(
        db=MagicMock(), user=SimpleNamespace(id=1, role="user", username="u"),
        matrix=FakeMatrix(),
        sessions=0, matrix_calls=0,
    )
    state.db.close = MagicMock()

    def session_factory():
        state.sessions += 1
        return state.db

    def fake_matrix(_db, _user):
        state.matrix_calls += 1
        return state.matrix

    monkeypatch.setattr("app.core.database.SessionLocal", session_factory)
    monkeypatch.setattr(gg, "resolve_user", lambda _req, _db: state.user)
    monkeypatch.setattr("app.services.effective_grant_service.get_grant_matrix", fake_matrix)
    monkeypatch.setattr("app.core.config.settings",
                        SimpleNamespace(READ_GUARD_MODE="shadow", PERM_ENFORCE_MODULES=""))
    return state


@pytest.mark.asyncio
async def test_off_is_noop(monkeypatch, env):
    monkeypatch.setattr("app.core.config.settings",
                        SimpleNamespace(READ_GUARD_MODE="off", PERM_ENFORCE_MODULES=""))
    await gg.enforce_read_grant(_req())
    assert env.sessions == 0


@pytest.mark.asyncio
async def test_write_method_not_handled_by_read_guard(env):
    await gg.enforce_read_grant(_req(method="POST"))
    assert env.sessions == 0


@pytest.mark.asyncio
async def test_exempt_path_skipped(env):
    await gg.enforce_read_grant(_req(path="/api/v1/auth/login"))
    assert env.sessions == 0


@pytest.mark.asyncio
async def test_unmapped_path_logs_and_allows(env, caplog):
    await gg.enforce_read_grant(_req(path="/api/v1/not-a-module/xyz"))
    assert env.sessions == 0
    assert "读守卫" in caplog.text


@pytest.mark.asyncio
async def test_unauthenticated_returns_without_deny(env, monkeypatch):
    monkeypatch.setattr(gg, "resolve_user", lambda _req, _db: None)
    await gg.enforce_read_grant(_req())
    assert env.sessions == 1
    env.db.close.assert_called_once()


@pytest.mark.asyncio
async def test_inactive_matrix_returns(env):
    env.matrix.active = False
    await gg.enforce_read_grant(_req())
    env.db.close.assert_called_once()


@pytest.mark.asyncio
async def test_visible_module_passes(env):
    await gg.enforce_read_grant(_req(path="/api/v1/projects"))
    assert env.matrix_calls == 1
    env.db.close.assert_called_once()


@pytest.mark.asyncio
async def test_shadow_logs_but_does_not_block(env, caplog):
    env.matrix = FakeMatrix(visible=False, level="none")
    await gg.enforce_read_grant(_req(path="/api/v1/projects"))
    assert "模块无权访问" not in caplog.text
    assert "reason=level=none" in caplog.text
    env.db.close.assert_called_once()


@pytest.mark.asyncio
async def test_enforce_denies_invisible_module(env, monkeypatch):
    env.matrix = FakeMatrix(visible=False, level="none")
    monkeypatch.setattr("app.core.config.settings",
                        SimpleNamespace(READ_GUARD_MODE="enforce", PERM_ENFORCE_MODULES=""))
    with pytest.raises(HTTPException) as exc:
        await gg.enforce_read_grant(_req(path="/api/v1/projects"))
    assert exc.value.status_code == 403
    env.db.close.assert_called_once()


@pytest.mark.asyncio
async def test_shadow_with_gray_module_enforces(env, monkeypatch):
    env.matrix = FakeMatrix(visible=False, level="none")
    monkeypatch.setattr("app.core.config.settings",
                        SimpleNamespace(READ_GUARD_MODE="shadow",
                                        PERM_ENFORCE_MODULES="projects"))
    with pytest.raises(HTTPException) as exc:
        await gg.enforce_read_grant(_req(method="HEAD", path="/api/v1/projects"))
    assert exc.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["HEAD", "OPTIONS"])
async def test_head_and_options_are_read_methods(env, method):
    await gg.enforce_read_grant(_req(method=method, path="/api/v1/projects"))
    assert env.matrix_calls == 1
