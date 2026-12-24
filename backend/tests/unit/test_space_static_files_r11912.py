"""v1.19.12 多数据空间：空间感知 /uploads 静态路由（app.core.space_static_files）补测。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.core import space_static_files as ssf
from app.core.space_cookie import SPACE_COOKIE_NAME, sign_space_cookie


def _cookie_header(space_id: str) -> list[tuple[bytes, bytes]]:
    value = f"{SPACE_COOKIE_NAME}={sign_space_cookie(space_id)}".encode("latin-1")
    return [(b"cookie", value)]


class _Recorder:
    def __init__(self):
        self.calls: list[tuple[dict, any, any]] = []

    async def __call__(self, scope, receive, send):
        self.calls.append((scope, receive, send))


def _run(app, scope, receive=None, send=None):
    async def go():
        await app(scope, receive or (lambda: None), send or (lambda m: None))

    asyncio.run(go())


def _http_scope(headers=None):
    return {
        "type": "http",
        "method": "GET",
        "path": "/a.txt",
        "headers": headers or [],
        "query_string": b"",
        "scheme": "http",
        "server": ("test", 80),
        "client": ("1.2.3.4", 1234),
        "root_path": "",
    }


def test_non_http_scope_is_ignored():
    app = ssf.SpaceStaticFiles(directory="/tmp/unused")
    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    _run(app, {"type": "lifespan"}, send=send)
    # 非 http 直接 return：不发任何响应，也不构建 StaticFiles 子应用
    assert sent == []
    assert app._apps == {}


def test_static_for_caches_by_resolved_path(tmp_path):
    app = ssf.SpaceStaticFiles(directory=tmp_path)
    d1 = tmp_path / "u"
    d1.mkdir()
    a = app._static_for(d1)
    b = app._static_for(d1)
    assert a is b
    d2 = tmp_path / "u2"
    d2.mkdir()
    assert app._static_for(d2) is not a
    # html=False / follow_symlink=False；check_dir=False 使不存在的目录也不报错
    assert a.html is False
    assert a.follow_symlink is False
    ssf.SpaceStaticFiles(directory=tmp_path / "never-existed")._static_for(tmp_path / "x")


def test_space_upload_directory_paths(monkeypatch, tmp_path):
    app = ssf.SpaceStaticFiles(directory=tmp_path)

    from app.core.space_context import InvalidSpaceId

    monkeypatch.setattr(ssf, "get_space", lambda sid: (_ for _ in ()).throw(InvalidSpaceId("x")))
    assert app._space_upload_directory("sp_0123456789abcdef") is None

    monkeypatch.setattr(ssf, "get_space", lambda sid: (_ for _ in ()).throw(ValueError("x")))
    assert app._space_upload_directory("sp_0123456789abcdef") is None

    monkeypatch.setattr(ssf, "get_space", lambda sid: None)
    assert app._space_upload_directory("sp_0123456789abcdef") is None

    monkeypatch.setattr(ssf, "get_space", lambda sid: SimpleNamespace(status="quarantined"))
    assert app._space_upload_directory("sp_0123456789abcdef") is None

    monkeypatch.setattr(ssf, "get_space", lambda sid: SimpleNamespace(status="active"))
    monkeypatch.setattr(ssf, "get_space_paths", lambda sid: (_ for _ in ()).throw(OSError("io")))
    assert app._space_upload_directory("sp_0123456789abcdef") is None

    monkeypatch.setattr(ssf, "get_space_paths", lambda sid: (_ for _ in ()).throw(ValueError("bad")))
    assert app._space_upload_directory("sp_0123456789abcdef") is None

    # uploads 不是目录 → None
    missing = tmp_path / "not-dir"
    monkeypatch.setattr(ssf, "get_space_paths", lambda sid: SimpleNamespace(uploads=missing))
    assert app._space_upload_directory("sp_0123456789abcdef") is None

    uploads = tmp_path / "sp_0123456789abcdef" / "uploads"
    uploads.mkdir(parents=True)
    (uploads / "a.txt").write_text("hello", encoding="utf-8")
    monkeypatch.setattr(ssf, "get_space_paths", lambda sid: SimpleNamespace(uploads=uploads))
    assert app._space_upload_directory("sp_0123456789abcdef") == uploads


def test_call_without_cookie_uses_default_directory(tmp_path):
    default_dir = tmp_path / "uploads"
    default_dir.mkdir()
    (default_dir / "a.txt").write_text("default-content", encoding="utf-8")
    app = ssf.SpaceStaticFiles(directory=default_dir)
    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    _run(app, _http_scope(), send=send)
    start = sent[0]
    assert start["type"] == "http.response.start" and start["status"] == 200
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    assert body == b"default-content"


def test_call_with_default_cookie_uses_default_directory(tmp_path):
    default_dir = tmp_path / "uploads"
    default_dir.mkdir()
    (default_dir / "a.txt").write_text("d", encoding="utf-8")
    app = ssf.SpaceStaticFiles(directory=default_dir)
    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    _run(app, _http_scope(_cookie_header("default")), send=send)
    assert sent[0]["status"] == 200


def test_call_with_invalid_cookie_returns_404(tmp_path):
    default_dir = tmp_path / "uploads"
    default_dir.mkdir()
    app = ssf.SpaceStaticFiles(directory=default_dir)
    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    _run(app, _http_scope([(b"cookie", b"space_id=garbage")]), send=send)
    assert sent[0]["status"] == 404


def test_call_with_valid_space_cookie_routes_to_space_uploads(tmp_path, monkeypatch):
    default_dir = tmp_path / "uploads"
    default_dir.mkdir()
    (default_dir / "a.txt").write_text("default", encoding="utf-8")
    sid = "sp_0123456789abcdef"
    space_uploads = tmp_path / "spaces" / sid / "uploads"
    space_uploads.mkdir(parents=True)
    (space_uploads / "a.txt").write_text("space-content", encoding="utf-8")

    monkeypatch.setattr(ssf, "get_space", lambda s: SimpleNamespace(status="active"))
    monkeypatch.setattr(ssf, "get_space_paths", lambda s: SimpleNamespace(uploads=space_uploads))
    app = ssf.SpaceStaticFiles(directory=default_dir)
    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    _run(app, _http_scope(_cookie_header(sid)), send=send)
    assert sent[0]["status"] == 200
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    assert body == b"space-content"


def test_call_with_unknown_or_inactive_space_returns_404(tmp_path, monkeypatch):
    default_dir = tmp_path / "uploads"
    default_dir.mkdir()
    (default_dir / "a.txt").write_text("default", encoding="utf-8")
    sid = "sp_0123456789abcdef"

    app = ssf.SpaceStaticFiles(directory=default_dir)
    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    monkeypatch.setattr(ssf, "get_space", lambda s: None)
    _run(app, _http_scope(_cookie_header(sid)), send=send)
    assert sent[0]["status"] == 404
    # 绝不回落到默认目录
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    assert b"default" not in body

    sent.clear()
    monkeypatch.setattr(ssf, "get_space", lambda s: SimpleNamespace(status="quarantined"))
    _run(app, _http_scope(_cookie_header(sid)), send=send)
    assert sent[0]["status"] == 404


def test_call_path_traversal_inside_space_is_404(tmp_path, monkeypatch):
    sid = "sp_0123456789abcdef"
    space_uploads = tmp_path / "spaces" / sid / "uploads"
    space_uploads.mkdir(parents=True)
    (space_uploads / "a.txt").write_text("ok", encoding="utf-8")
    monkeypatch.setattr(ssf, "get_space", lambda s: SimpleNamespace(status="active"))
    monkeypatch.setattr(ssf, "get_space_paths", lambda s: SimpleNamespace(uploads=space_uploads))
    app = ssf.SpaceStaticFiles(directory=tmp_path / "unused")
    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    import starlette.exceptions

    scope = _http_scope(_cookie_header(sid))
    scope["path"] = "/../a.txt"
    with pytest.raises(starlette.exceptions.HTTPException) as ei:
        _run(app, scope, send=send)
    assert ei.value.status_code == 404

    scope2 = _http_scope(_cookie_header(sid))
    scope2["path"] = "/missing.txt"
    with pytest.raises(starlette.exceptions.HTTPException) as ei:
        _run(app, scope2, send=send)
    assert ei.value.status_code == 404
