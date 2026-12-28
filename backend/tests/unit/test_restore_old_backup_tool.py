# -*- coding: utf-8 -*-
"""scripts/restore_old_backup.py 单元测试（本地临时 HTTP 服务，不触真实后端）。"""
from __future__ import annotations

import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "restore_old_backup.py"


def _load():
    spec = importlib.util.spec_from_file_location("restore_old_backup_tool", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


tool = _load()


class _StubHandler(BaseHTTPRequestHandler):
    server_version = "Stub/1.0"

    def log_message(self, *args):  # 静默
        return

    def _send(self, status, payload, extra_headers=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"status": "ok"})
            return
        if self.path == "/api/v1/auth/csrf-token":
            self._send(
                200, {"code": 200, "data": {"csrf_token": "raw-csrf-token"}},
                {"Set-Cookie": "csrftoken=signed-csrf; Path=/"},
            )
            return
        self._send(404, {"detail": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        self.server.received.append((self.path, self.headers, body))
        if self.path == "/api/v1/auth/login":
            data = json.loads(body.decode("utf-8"))
            if data.get("password") != "good-pass":
                self._send(401, {"detail": "用户名或密码错误"})
                return
            self._send(200, {"code": 200, "data": {"access_token": "tok-123"}})
            return
        if self.path in ("/api/v1/system/backup/upload-restore", "/api/v1/system/backup/restore"):
            mode = getattr(self.server, "mode", "ok")
            if mode == "key_mismatch":
                self._send(409, {"detail": "备份来自不同密钥的机器"})
                return
            if self.headers.get("X-Confirm-Password") != "good-pass":
                self._send(400, {"detail": "二次确认失败"})
                return
            self._send(200, {"success": True, "message": "系统恢复成功", "data": {"database_restored": True}})
            return
        self._send(404, {"detail": "not found"})


@pytest.fixture()
def server():
    srv = HTTPServer(("127.0.0.1", 0), _StubHandler)
    srv.received = []
    srv.mode = "ok"
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def _url(srv):
    return f"http://127.0.0.1:{srv.server_address[1]}"


class TestClient:
    def test_login_and_upload_restore(self, server, tmp_path):
        f = tmp_path / "old.zip"
        f.write_bytes(b"PK\x03\x04dummy")
        c = tool.Client(_url(server))
        c.refresh_csrf()
        c.login("admin", "good-pass")
        status, body = c.upload_restore(
            f, password=None, allow_key_mismatch=False, confirm_password="good-pass"
        )
        assert status == 200 and body["success"] is True
        upload_calls = [r for r in server.received if r[0].endswith("upload-restore")]
        assert len(upload_calls) == 1
        _path, headers, raw = upload_calls[0]
        assert headers.get("Authorization") == "Bearer tok-123"
        assert headers.get("X-CSRF-Token") == "raw-csrf-token"
        assert headers.get("X-Confirm-Password") == "good-pass"
        assert b'name="allow_key_mismatch"\r\n\r\nfalse' in raw
        assert b'filename="old.zip"' in raw and b"PK\x03\x04dummy" in raw

    def test_login_bad_password(self, server):
        c = tool.Client(_url(server))
        with pytest.raises(tool.RestoreToolError):
            c.login("admin", "bad")

    def test_detect_server_explicit(self, server):
        assert tool.detect_server(_url(server)) == _url(server)


class TestMain:
    def test_main_upload_success(self, server, tmp_path, capsys):
        f = tmp_path / "backup.zip"
        f.write_bytes(b"zip-bytes")
        rc = tool.main(["--file", str(f), "--server", _url(server), "--password", "good-pass", "--yes"])
        out = capsys.readouterr().out
        assert rc == 0 and "恢复成功" in out

    def test_main_key_mismatch_returns_1(self, server, tmp_path, capsys):
        server.mode = "key_mismatch"
        f = tmp_path / "backup.zip"
        f.write_bytes(b"zip-bytes")
        rc = tool.main(["--file", str(f), "--server", _url(server), "--password", "good-pass", "--yes"])
        err = capsys.readouterr().err
        assert rc == 1 and "备份来自不同密钥的机器" in err

    def test_main_missing_file_returns_1(self, server, tmp_path):
        rc = tool.main([
            "--file", str(tmp_path / "nope.zip"), "--server", _url(server),
            "--password", "good-pass", "--yes",
        ])
        assert rc == 1

    def test_main_cancel_when_not_confirmed(self, server, tmp_path, monkeypatch):
        f = tmp_path / "backup.zip"
        f.write_bytes(b"zip-bytes")
        monkeypatch.setattr("builtins.input", lambda *_: "no")
        rc = tool.main(["--file", str(f), "--server", _url(server), "--password", "good-pass"])
        assert rc == 2
