"""v1.19.12 多数据空间：请求空间上下文中间件（app.middleware.space_context）与
app.core.space_context 剩余分支补测。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.core.space_context import (
    DEFAULT_SPACE_ID,
    InvalidSpaceId,
    current_space,
    get_current_space_id,
    reset_space_context,
    run_in_space,
    token_space_id,
    validate_space_id,
)
from app.middleware.space_context import SpaceContextMiddleware


def _token(space_id=None, sub="1", extra=None):
    from datetime import datetime, timedelta, timezone

    import jwt

    from app.core.security import ALGORITHM, SECRET_KEY

    payload = {"sub": str(sub), "exp": datetime.now(timezone.utc) + timedelta(minutes=5)}
    if space_id is not None:
        payload["space_id"] = space_id
    if extra:
        payload.update(extra)
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


class _Capture:
    def __init__(self):
        self.seen: list[str] = []

    async def __call__(self, scope, receive, send):
        self.seen.append(get_current_space_id())


def _run(mw, scope):
    async def go():
        await mw(scope, None, None)

    asyncio.run(go())


def _http_scope(headers=None):
    return {"type": "http", "headers": headers or []}


def test_non_http_scope_passes_through():
    inner = _Capture()
    mw = SpaceContextMiddleware(inner)
    _run(mw, {"type": "lifespan"})
    _run(mw, {"type": "websocket"})
    # 非 http 直接转发（不解析头），下游看到默认上下文
    assert inner.seen == ["default", "default"]


def test_no_auth_header_defaults_to_default_space():
    inner = _Capture()
    _run(SpaceContextMiddleware(inner), _http_scope())
    assert inner.seen == ["default"]


def test_non_bearer_and_empty_bearer_default():
    inner = _Capture()
    mw = SpaceContextMiddleware(inner)
    _run(mw, _http_scope([(b"authorization", b"Basic abc")]))
    _run(mw, _http_scope([(b"authorization", b"Bearer    ")]))
    _run(mw, _http_scope([(b"authorization", b"Bearer")]))
    assert inner.seen == ["default", "default", "default"]


def test_invalid_token_falls_back_to_default():
    inner = _Capture()
    mw = SpaceContextMiddleware(inner)
    _run(mw, _http_scope([(b"authorization", b"Bearer not.a.jwt")]))
    assert inner.seen == ["default"]


def test_token_without_claim_default_space():
    inner = _Capture()
    mw = SpaceContextMiddleware(inner)
    token = _token()
    _run(mw, _http_scope([(b"authorization", f"Bearer {token}".encode("latin-1"))]))
    assert inner.seen == ["default"]


def test_token_with_default_claim_skips_registry_lookup(monkeypatch):
    inner = _Capture()
    mw = SpaceContextMiddleware(inner)
    token = _token(space_id="default")
    called = {"get_space": 0}
    import app.core.space_registry as reg

    orig = reg.get_space

    def spy(space_id):
        called["get_space"] += 1
        return orig(space_id)

    monkeypatch.setattr(reg, "get_space", spy)
    _run(mw, _http_scope([(b"authorization", f"Bearer {token}".encode("latin-1"))]))
    assert inner.seen == ["default"] and called["get_space"] == 0


def test_token_with_active_space_claim_sets_context(monkeypatch):
    inner = _Capture()
    mw = SpaceContextMiddleware(inner)
    sid = "sp_0123456789abcdef"
    import app.core.space_registry as reg

    monkeypatch.setattr(reg, "get_space", lambda s: SimpleNamespace(id=sid, status="active"))
    token = _token(space_id=sid)
    _run(mw, _http_scope([(b"authorization", f"Bearer {token}".encode("latin-1"))]))
    assert inner.seen == [sid]
    # 请求结束后上下文恢复默认
    assert get_current_space_id() == "default"


def test_token_with_inactive_or_missing_space_falls_back(monkeypatch):
    sid = "sp_0123456789abcdef"
    import app.core.space_registry as reg

    token = _token(space_id=sid)
    header = [(b"authorization", f"Bearer {token}".encode("latin-1"))]

    inner = _Capture()
    monkeypatch.setattr(reg, "get_space", lambda s: SimpleNamespace(id=sid, status="quarantined"))
    _run(SpaceContextMiddleware(inner), _http_scope(header))
    assert inner.seen == ["default"]

    inner2 = _Capture()
    monkeypatch.setattr(reg, "get_space", lambda s: None)
    _run(SpaceContextMiddleware(inner2), _http_scope(header))
    assert inner2.seen == ["default"]


def test_token_with_malformed_space_claim_falls_back(monkeypatch):
    inner = _Capture()
    import app.core.space_registry as reg

    called = {"get_space": 0}

    def spy(s):
        called["get_space"] += 1
        return SimpleNamespace(status="active")

    monkeypatch.setattr(reg, "get_space", spy)
    token = _token(space_id="bad space")
    _run(
        SpaceContextMiddleware(inner),
        _http_scope([(b"authorization", f"Bearer {token}".encode("latin-1"))]),
    )
    assert inner.seen == ["default"] and called["get_space"] == 0


def test_token_space_id_not_string_raises_invalid():
    with pytest.raises(InvalidSpaceId):
        token_space_id({"space_id": 123})
    with pytest.raises(InvalidSpaceId):
        token_space_id({"space_id": "bad"})


def test_get_current_space_id_handles_corrupted_contextvar(monkeypatch):
    import app.core.space_context as sc

    token = sc._current_space.set("not-a-valid-space")
    try:
        assert get_current_space_id() == DEFAULT_SPACE_ID
    finally:
        sc._current_space.reset(token)
    token2 = sc._current_space.set(123)  # 非 str
    try:
        assert get_current_space_id() == DEFAULT_SPACE_ID
    finally:
        sc._current_space.reset(token2)


def test_run_in_space_and_reset():
    assert run_in_space("sp_0123456789abcdef", get_current_space_id) == "sp_0123456789abcdef"
    assert get_current_space_id() == "default"
    token = __import__("app.core.space_context", fromlist=["_current_space"])._current_space.set(
        "sp_0123456789abcdef"
    )
    assert get_current_space_id() == "sp_0123456789abcdef"
    reset_space_context()
    assert get_current_space_id() == "default"
    # 清理手工 token 以免污染其他测试
    __import__("app.core.space_context", fromlist=["_current_space"])._current_space.reset(token)


def test_validate_space_id_variants():
    assert validate_space_id("default") == "default"
    assert validate_space_id("sp_0123456789abcdef") == "sp_0123456789abcdef"
    for bad in ("", "DEFAULT", "sp_0123456789ABCDEF", "sp_0123456789abcde", "sp_0123456789abcdefg", None, 1):
        with pytest.raises(InvalidSpaceId):
            validate_space_id(bad)  # type: ignore[arg-type]


def test_current_space_invalid_raises_and_restores():
    with pytest.raises(InvalidSpaceId):
        with current_space("bogus"):
            pass  # pragma: no cover
    assert get_current_space_id() == "default"
