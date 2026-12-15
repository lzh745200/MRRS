# -*- coding: utf-8 -*-
"""动作守卫薄包装（deps.require_action）单测：off/shadow/enforce/超管/灰度。"""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.v1 import deps


@pytest.fixture
def patched(monkeypatch):
    state = SimpleNamespace(allowed=True, calls=[])
    def fake_check(user, resource, action):
        state.calls.append((resource, action))
        return state.allowed
    monkeypatch.setattr(deps, "check_permission", fake_check)
    monkeypatch.setattr("app.core.config.settings",
                        SimpleNamespace(ACTION_GUARD_MODE="shadow", PERM_ENFORCE_MODULES=""))
    return state


class TestMetadata:
    def test_exposes_permission_and_module(self):
        dep = deps.require_action("villages:write", module="villages")
        assert dep.__action_permission__ == "villages:write"
        assert dep.__action_module__ == "villages"

    def test_module_defaults_to_permission_prefix(self):
        dep = deps.require_action("villages:write")
        assert dep.__action_module__ == "villages"


@pytest.mark.asyncio
async def test_off_short_circuits_without_check(patched, monkeypatch):
    monkeypatch.setattr("app.core.config.settings",
                        SimpleNamespace(ACTION_GUARD_MODE="off", PERM_ENFORCE_MODULES=""))
    user = SimpleNamespace(role="user", username="u")
    dep = deps.require_action("villages:write", module="villages")
    result = await dep(current_user=user)
    assert result is user
    assert patched.calls == []


@pytest.mark.asyncio
async def test_superuser_exempt(patched, monkeypatch):
    monkeypatch.setattr(deps, "is_superuser", lambda _u: True)
    user = SimpleNamespace(role="super_admin", username="admin")
    dep = deps.require_action("villages:write", module="villages")
    result = await dep(current_user=user)
    assert result is user
    assert patched.calls == []


@pytest.mark.asyncio
async def test_shadow_denied_logs_but_returns_user(patched, caplog):
    patched.allowed = False
    user = SimpleNamespace(role="user", username="alice")
    dep = deps.require_action("villages:write", module="villages")
    result = await dep(current_user=user)
    assert result is user
    assert "动作守卫[shadow]" in caplog.text
    assert patched.calls == [("villages", "write")]


@pytest.mark.asyncio
async def test_enforce_denied_raises_403(patched, monkeypatch):
    monkeypatch.setattr("app.core.config.settings",
                        SimpleNamespace(ACTION_GUARD_MODE="enforce", PERM_ENFORCE_MODULES=""))
    patched.allowed = False
    user = SimpleNamespace(role="user", username="alice")
    dep = deps.require_action("villages:write", module="villages")
    with pytest.raises(HTTPException) as exc:
        await dep(current_user=user)
    assert exc.value.status_code == 403
    assert "villages:write" in exc.value.detail


@pytest.mark.asyncio
async def test_allowed_returns_user_without_warning(patched, caplog):
    user = SimpleNamespace(role="user", username="alice")
    dep = deps.require_action("villages:write", module="villages")
    result = await dep(current_user=user)
    assert result is user
    assert patched.calls == [("villages", "write")]
    assert "动作守卫" not in caplog.text


@pytest.mark.asyncio
async def test_gray_module_enforces_in_shadow_base(patched, monkeypatch):
    monkeypatch.setattr("app.core.config.settings",
                        SimpleNamespace(ACTION_GUARD_MODE="shadow",
                                        PERM_ENFORCE_MODULES="villages"))
    patched.allowed = False
    user = SimpleNamespace(role="user", username="alice")
    dep = deps.require_action("villages:write", module="villages")
    with pytest.raises(HTTPException) as exc:
        await dep(current_user=user)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_check_permission_error_treated_as_denied(monkeypatch, caplog):
    def boom(_u, _r, _a):
        raise TypeError("Mock permissions")

    monkeypatch.setattr(deps, "check_permission", boom)
    monkeypatch.setattr("app.core.config.settings",
                        SimpleNamespace(ACTION_GUARD_MODE="shadow", PERM_ENFORCE_MODULES=""))
    user = SimpleNamespace(role="user", username="alice")
    dep = deps.require_action("villages:write", module="villages")
    assert await dep(current_user=user) is user
    assert "动作守卫[shadow]" in caplog.text


@pytest.mark.asyncio
async def test_permission_without_colon_is_denied_not_crash(patched):
    patched.allowed = False
    user = SimpleNamespace(role="user", username="alice")
    dep = deps.require_action("plain", module="villages")
    result = await dep(current_user=user)
    assert result is user
    assert patched.calls == [("plain", "")]


def test_village_write_routes_are_wrapped():
    """生产路由上确实挂上了动作守卫依赖（不是只写了个工具函数）。"""
    from app.main import app

    found = []

    def walk(dependant):
        for sub in getattr(dependant, "dependencies", []) or []:
            call = getattr(sub, "call", None)
            perm = getattr(call, "__action_permission__", None)
            if perm:
                found.append((perm, getattr(call, "__action_module__", None)))
            walk(sub)

    for route in app.routes:
        dependant = getattr(route, "dependant", None)
        if dependant is not None:
            walk(dependant)
    assert ("villages:write", "villages") in found
