# -*- coding: utf-8 -*-
"""check_crud_smoke 门禁自测：纯函数/客户端构造/运行器聚合，不需要起真实实例。

门禁本身（--slow）已在本地真实跑通；这里钉住那些「改动会让门禁变瞎」的细节：
信封解包、状态断言文案、CSRF 双提交头、失败不中断后续场景、隔离库落点。
"""

import importlib.util
import io
import sys
import urllib.error
from pathlib import Path

import pytest

GATE_PATH = Path(__file__).resolve().parents[2] / "scripts" / "check_crud_smoke.py"


def _load_gate():
    spec = importlib.util.spec_from_file_location("check_crud_smoke_gate_mod", GATE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclass 需要能按 __module__ 反查模块（模块未注册时 exec 阶段报 NoneType.__dict__）
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gate = _load_gate()


class _FakeHttpResponse:
    def __init__(self, status, body, headers=None):
        self.status = status
        self._body = body
        self.headers = headers or {"Content-Type": "application/json"}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def _capture_urlopen(monkeypatch, response=None, error=None):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["request"] = request
        captured["timeout"] = timeout
        if error is not None:
            raise error
        return response

    monkeypatch.setattr(gate.urllib.request, "urlopen", fake_urlopen)
    return captured


def _header(request, name):
    for key, value in list(request.headers.items()) + list(request.unredirected_hdrs.items()):
        if key.lower() == name.lower():
            return value
    return None


def test_expect_raises_smoke_failure():
    gate.expect(True, "不该抛")
    with pytest.raises(gate.SmokeFailure) as excinfo:
        gate.expect(0, "值为假")
    assert "值为假" in str(excinfo.value)


def test_expect_status_accepts_allowed_and_reports_mismatch():
    resp = gate.Response(200, b'{"ok":true}', {})
    assert gate.expect_status(resp, (200, 204), "创建") is resp
    with pytest.raises(gate.SmokeFailure) as excinfo:
        gate.expect_status(gate.Response(500, b'{"detail":"boom"}', {}), (200,), "创建")
    message = str(excinfo.value)
    assert "500" in message
    assert "boom" in message


def test_envelope_helpers_cover_three_shapes():
    assert gate.data_of(gate.Response(200, b'{"data":{"id":1}}', {})) == {"id": 1}
    assert gate.items_of(gate.Response(200, b'{"data":[{"id":1}]}', {})) == [{"id": 1}]
    assert gate.items_of(gate.Response(200, b'{"data":{"items":[{"id":2}]}}', {})) == [{"id": 2}]
    assert gate.items_of(gate.Response(200, b'{"items":[{"id":3}]}', {})) == [{"id": 3}]
    assert gate.items_of(gate.Response(200, b'{"data":{"total":0}}', {})) == []


def test_ids_of_ignores_items_without_id():
    assert gate.ids_of([{"id": 1}, {"id": None}, {}, "x"]) == [1]


def test_response_json_on_non_json_is_smoke_failure():
    with pytest.raises(gate.SmokeFailure) as excinfo:
        gate.Response(200, b"<html>oops</html>", {}).json()
    assert "不是 JSON" in str(excinfo.value)


def test_created_id_requires_id():
    assert gate.created_id(gate.Response(200, b'{"data":{"id":7}}', {}), "帮扶村") == 7
    with pytest.raises(gate.SmokeFailure) as excinfo:
        gate.created_id(gate.Response(200, b'{"data":{}}', {}), "帮扶村")
    assert "缺少 id" in str(excinfo.value)


def test_get_builds_authorized_request(monkeypatch):
    captured = _capture_urlopen(monkeypatch, _FakeHttpResponse(200, b'{"data":{}}'))
    client = gate.HttpClient("http://127.0.0.1:1", token="tok")
    resp = client.get("/api/v1/auth/me")
    request = captured["request"]
    assert resp.status == 200
    assert request.full_url == "http://127.0.0.1:1/api/v1/auth/me"
    assert request.get_method() == "GET"
    assert _header(request, "Authorization") == "Bearer tok"
    assert request.data is None
    assert _header(request, "X-CSRF-Token") is None


def test_post_sends_json_body(monkeypatch):
    captured = _capture_urlopen(monkeypatch, _FakeHttpResponse(200, b'{"data":{}}'))
    client = gate.HttpClient("http://127.0.0.1:1")
    client.post("/api/v1/x", {"a": 1}, headers={"X-Confirm-Password": "pwd"})
    request = captured["request"]
    assert request.get_method() == "POST"
    assert request.data == b'{"a": 1}'
    assert _header(request, "Content-Type") == "application/json"
    assert _header(request, "X-Confirm-Password") == "pwd"


def test_http_error_is_returned_as_response(monkeypatch):
    error = urllib.error.HTTPError(
        "http://x/api/v1/y",
        403,
        "Forbidden",
        {"Content-Type": "application/json"},
        io.BytesIO(b'{"detail":"nope"}'),
    )
    _capture_urlopen(monkeypatch, error=error)
    response = gate.HttpClient("http://x").get("/api/v1/y")
    assert response.status == 403
    assert response.json()["detail"] == "nope"


def test_connection_error_is_smoke_failure(monkeypatch):
    _capture_urlopen(monkeypatch, error=urllib.error.URLError("connection refused"))
    with pytest.raises(gate.SmokeFailure) as excinfo:
        gate.HttpClient("http://x").get("/api/v1/y")
    assert "连接失败" in str(excinfo.value)


def test_csrf_token_is_fetched_and_attached_to_writes(monkeypatch):
    responses = [
        _FakeHttpResponse(
            200,
            b'{"data":{"csrf_token":"1700000000.abc","csrf_signed_token":"sig"}}',
            {"Content-Type": "application/json", "Set-Cookie": "csrftoken=sig; Path=/; HttpOnly"},
        ),
        _FakeHttpResponse(200, b'{"data":{}}'),
    ]
    captured = []

    def fake_urlopen(request, timeout=None):
        captured.append(request)
        return responses[len(captured) - 1]

    monkeypatch.setattr(gate.urllib.request, "urlopen", fake_urlopen)
    client = gate.HttpClient("http://x")
    assert client.fetch_csrf() == "1700000000.abc"
    client.delete("/api/v1/system/config/crud_smoke_probe")
    write = captured[1]
    assert _header(write, "X-CSRF-Token") == "1700000000.abc"
    assert _header(write, "Cookie") == "csrftoken=sig"


def test_fetch_csrf_without_token_in_body_is_smoke_failure(monkeypatch):
    _capture_urlopen(monkeypatch, _FakeHttpResponse(200, b'{"data":{}}'))
    with pytest.raises(gate.SmokeFailure) as excinfo:
        gate.HttpClient("http://x").fetch_csrf()
    assert "csrf_token" in str(excinfo.value)


def test_upload_builds_multipart_body(monkeypatch):
    captured = _capture_urlopen(
        monkeypatch, _FakeHttpResponse(200, b'{"data":{"url":"/uploads/a.png"}}')
    )
    client = gate.HttpClient("http://x")
    response = client.upload(
        "/api/v1/files/upload", "a.png", gate.PNG_1X1, form={"category": "image"}
    )
    assert response.status == 200
    request = captured["request"]
    assert request.get_method() == "POST"
    assert _header(request, "Content-Type").startswith("multipart/form-data; boundary=")
    assert b'name="file"; filename="a.png"' in request.data
    assert b'name="category"' in request.data
    assert gate.PNG_1X1 in request.data


def test_run_scenarios_continues_after_failure():
    steps = []

    def broken(client, collected):
        raise gate.SmokeFailure("断言失败")

    def good(client, collected):
        collected.append(gate.Step("好场景", True))

    gate.run_scenarios(object(), steps, [("坏场景", broken), ("好场景", good)])
    assert [step.name for step in steps] == ["坏场景", "好场景"]
    assert steps[0].ok is False
    assert "断言失败" in steps[0].detail
    assert steps[1].ok is True


def test_isolated_env_points_at_absolute_isolated_db(tmp_path):
    env = gate.isolated_env(tmp_path / "scratch")
    assert env["DATABASE_URL"].startswith("sqlite:///")
    db_path = gate.database_file(env)
    assert db_path.is_absolute()
    assert db_path.name == "rural_revitalization.db"
    assert db_path.parent.name == "data"
    assert env["DATA_DIR"] == str(db_path.parent)
    assert Path(env["CACHE_DIR"]).is_dir()


def test_scratch_dir_creates_unique_writable_directory(monkeypatch, tmp_path):
    monkeypatch.setattr(gate, "BACKEND", tmp_path / "backend")
    first = gate.scratch_dir()
    second = gate.scratch_dir()
    assert first.is_dir() and second.is_dir()
    assert first != second
    assert first.parent.name == ".scratch"
    assert first.name.startswith("crud-smoke-")


def test_print_report_marks_ok_and_failed_steps(capsys):
    steps = [gate.Step("登录", True), gate.Step("备份", False, "期望 200，实际 500")]
    gate.print_report(steps, verbose=False)
    concise = capsys.readouterr().out
    assert "[FAIL] 备份 — 期望 200，实际 500" in concise
    assert "[ok]" not in concise

    gate.print_report(steps, verbose=True)
    verbose = capsys.readouterr().out
    assert "[ok]   登录" in verbose
    assert "[FAIL] 备份" in verbose


def test_scenarios_cover_user_visible_capabilities_and_logout_is_last():
    names = [name for name, _scenario in gate.SCENARIOS]
    for keyword in ("登录", "设置", "帮扶村", "项目", "政策", "上传", "导出", "备份", "登出"):
        assert any(keyword in name for name in names), keyword
    assert "登出" in names
    assert gate.SCENARIOS[-1][0] == "登出", "登出会让令牌失效，必须最后执行"


class _StubClient:
    """只回固定响应的客户端替身：用于测场景的前置校验与数据库绑定。"""

    def __init__(self, post_response, get_handler):
        self._post_response = post_response
        self._get_handler = get_handler
        self.org_id = None
        self.parent_org_id = None
        self.package_id = None
        self.db_path = None

    def post(self, path, payload=None, timeout=None, headers=None):
        if isinstance(self._post_response, list):
            return self._post_response.pop(0)
        return self._post_response

    def get(self, path, timeout=None):
        return self._get_handler(path)


def _json_response(status, payload):
    import json

    return gate.Response(status, json.dumps(payload).encode("utf-8"), {})


def test_http_client_declares_org_and_db_binding_fields():
    client = gate.HttpClient("http://127.0.0.1:1")
    assert client.org_id is None
    assert client.parent_org_id is None
    assert client.package_id is None
    assert client.db_path is None


def test_scenarios_cover_org_and_data_package_roundtrip():
    names = [name for name, _scenario in gate.SCENARIOS]
    assert any("组织" in name for name in names)
    assert any("数据包" in name for name in names)
    # 数据包导出依赖「管理员已绑定组织」；备份与登出必须排在它之后
    assert names.index("组织与管理员绑定") < names.index("数据包导入导出")
    assert names.index("数据包导入导出") < names.index("上报接收")
    assert names.index("上报接收") < names.index("备份")
    assert gate.SCENARIOS[-1][0] == "登出"


def test_organization_scenario_requires_isolated_db_path():
    client = _StubClient(
        [
            _json_response(200, {"code": 200, "data": {"id": 1}, "message": "ok"}),
            _json_response(200, {"code": 200, "data": {"id": 7}, "message": "ok"}),
        ],
        lambda path: _json_response(
            200, {"code": 200, "data": {"id": 7, "code": "522700", "parent_id": 1}}
        ),
    )
    with pytest.raises(gate.SmokeFailure) as excinfo:
        gate.scenario_organization(client, [])
    assert "一次性库路径" in str(excinfo.value)


def test_organization_scenario_binds_seeded_admin(tmp_path):
    import sqlite3

    db_path = tmp_path / "smoke.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE users (username TEXT, organization_id INTEGER)")
        conn.execute(
            "INSERT INTO users (username, organization_id) VALUES (?, NULL)",
            (gate.ep.FACTORY_ADMIN_USERNAME,),
        )
        conn.commit()
    finally:
        conn.close()

    client = _StubClient(
        [
            _json_response(200, {"code": 200, "data": {"id": 1}, "message": "ok"}),
            _json_response(200, {"code": 200, "data": {"id": 7}, "message": "ok"}),
        ],
        lambda path: _json_response(
            200,
            (
                {"code": 200, "data": {"id": 7, "code": "522700", "parent_id": 1}}
                if "/organizations/" in path
                else {"code": 200, "data": {"username": gate.ep.FACTORY_ADMIN_USERNAME, "organization_id": 7}}
            ),
        ),
    )
    client.db_path = str(db_path)
    steps = []
    gate.scenario_organization(client, steps)

    assert client.org_id == 7
    assert client.parent_org_id == 1
    assert [step.name for step in steps] == [
        "上级组织创建（省级根组织）",
        "组织创建（行政区划编码校验）",
        "管理员绑定组织（数据包与上报按组织隔离的前提）",
    ]
    conn = sqlite3.connect(str(db_path))
    try:
        bound = conn.execute(
            "SELECT organization_id FROM users WHERE username = ?",
            (gate.ep.FACTORY_ADMIN_USERNAME,),
        ).fetchone()
    finally:
        conn.close()
    assert bound == (7,)


def test_data_package_scenario_requires_bound_organization():
    with pytest.raises(gate.SmokeFailure) as excinfo:
        gate.scenario_data_package(gate.HttpClient("http://127.0.0.1:1"), [])
    assert "尚未绑定组织" in str(excinfo.value)


def test_bind_admin_organization_requires_isolated_db_path():
    client = gate.HttpClient("http://127.0.0.1:1")
    with pytest.raises(gate.SmokeFailure) as excinfo:
        gate.bind_admin_organization(client, 7)
    assert "一次性库路径" in str(excinfo.value)


def test_bind_admin_organization_updates_seeded_admin(tmp_path):
    import sqlite3

    db_path = tmp_path / "bind.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE users (username TEXT, organization_id INTEGER)")
        conn.execute(
            "INSERT INTO users (username, organization_id) VALUES (?, NULL)",
            (gate.ep.FACTORY_ADMIN_USERNAME,),
        )
        conn.commit()
    finally:
        conn.close()

    client = gate.HttpClient("http://127.0.0.1:1")
    client.db_path = str(db_path)
    gate.bind_admin_organization(client, 9)

    conn = sqlite3.connect(str(db_path))
    try:
        bound = conn.execute(
            "SELECT organization_id FROM users WHERE username = ?",
            (gate.ep.FACTORY_ADMIN_USERNAME,),
        ).fetchone()
    finally:
        conn.close()
    assert bound == (9,)


def test_report_scenario_requires_bound_organization():
    with pytest.raises(gate.SmokeFailure) as excinfo:
        gate.scenario_report(gate.HttpClient("http://127.0.0.1:1"), [])
    assert "上报场景前置" in str(excinfo.value)


def test_report_scenario_requires_parent_and_package():
    client = gate.HttpClient("http://127.0.0.1:1")
    client.org_id = 7
    client.parent_org_id = None
    client.package_id = 3
    with pytest.raises(gate.SmokeFailure) as excinfo:
        gate.scenario_report(client, [])
    assert "缺少上级组织 ID" in str(excinfo.value)

    client.parent_org_id = 1
    client.package_id = None
    with pytest.raises(gate.SmokeFailure) as excinfo:
        gate.scenario_report(client, [])
    assert "缺少数据包 ID" in str(excinfo.value)


class _RestoreStub:
    """scenario_restore 的替身：按调用语义返回固定响应，不起真实实例。"""

    def __init__(self, restored_name=None):
        self.restored_name = restored_name
        self.original = ""
        self.renamed = ""
        self.village_reads = 0
        self.deleted = []

    def post(self, path, payload=None, timeout=None, headers=None):
        if path == "/api/v1/supported-villages":
            self.original = payload["village_name"]
            return _json_response(200, {"code": 200, "data": {"id": 42}, "message": "ok"})
        if path == "/api/v1/system/backup":
            return _json_response(200, {"code": 200, "data": {"file_name": "backup_x.zip", "file_size": 10}})
        if path == "/api/v1/system/backup/restore":
            assert payload == {"filename": "backup_x.zip"}
            # 高风险恢复必须携带当前账号密码请求头，否则后端返回 428 REAUTH_REQUIRED
            assert headers == {"X-Confirm-Password": gate.ep.FACTORY_ADMIN_PASSWORD}
            self.restore_headers = headers
            return _json_response(200, {"success": True, "message": "系统恢复成功", "data": {"success": True}})
        raise AssertionError("unexpected POST " + path)

    def put(self, path, payload=None, timeout=None):
        assert path == "/api/v1/supported-villages/42"
        self.renamed = payload["village_name"]
        return _json_response(200, {"code": 200, "data": {"id": 42}, "message": "ok"})

    def get(self, path, timeout=None):
        if path == "/api/v1/supported-villages/42":
            self.village_reads += 1
            if self.village_reads == 1:
                name = self.renamed
            else:
                name = self.restored_name or self.original
            return _json_response(200, {"code": 200, "data": {"id": 42, "village_name": name}, "message": "ok"})
        if path == "/api/v1/auth/me":
            return _json_response(
                200,
                {"code": 200, "data": {"username": gate.ep.FACTORY_ADMIN_USERNAME}, "message": "ok"},
            )
        raise AssertionError("unexpected GET " + path)

    def delete(self, path, timeout=None):
        self.deleted.append(path)
        if path.startswith("/api/v1/system/backup/"):
            return _json_response(404, {"detail": "备份文件不存在"})
        return _json_response(200, {"code": 200, "data": None, "message": "ok"})


def test_scenarios_place_backup_restore_between_backup_and_logout():
    names = [name for name, _scenario in gate.SCENARIOS]
    assert "备份恢复" in names
    # 恢复会把整库回滚到备份时点，必须排在所有写场景之后；登录令牌属于库内数据，所以登出仍在最后。
    assert names.index("备份") < names.index("备份恢复")
    assert names.index("备份恢复") < names.index("登出")
    assert gate.SCENARIOS[-1][0] == "登出"


def test_restore_scenario_records_rollback_proof():
    client = _RestoreStub()
    steps = []
    gate.scenario_restore(client, steps)

    assert [step.name for step in steps] == [
        "恢复标记创建",
        "恢复用备份创建",
        "恢复前改名 + 回读",
        "从备份恢复（维护窗口 + 连接池重建）",
        "恢复后数据回滚到备份时点",
        "恢复后会话仍可用（GET /auth/me）",
        "恢复用备份记录随库回滚（DELETE 404 属预期）",
        "恢复场景清理",
    ]
    rollback = [step for step in steps if step.name.startswith("恢复后数据回滚")][0]
    assert rollback.detail == client.original
    # 回滚后这个备份的 DB 记录也随库消失 → DELETE 404 是恢复生效的证据，不能判失败
    assert any(path.startswith("/api/v1/system/backup/") for path in client.deleted)
    assert client.deleted[-1] == "/api/v1/supported-villages/42"
    assert client.restore_headers == {"X-Confirm-Password": gate.ep.FACTORY_ADMIN_PASSWORD}


def test_restore_scenario_flags_missing_rollback():
    client = _RestoreStub(restored_name="恢复失败后的名字")
    with pytest.raises(gate.SmokeFailure) as excinfo:
        gate.scenario_restore(client, [])
    assert "未回滚" in str(excinfo.value)


def test_isolated_env_pins_control_plane_and_runtime_dirs(tmp_path):
    """v1.19.12：控制面/空间/备份/上传/导出必须全部落进一次性 scratch。"""
    scratch = tmp_path / "scratch"
    env = gate.isolated_env(scratch)
    assert env["CONTROL_DATABASE_URL"] == "sqlite:///" + (scratch / "control" / "control.db").as_posix()
    assert env["SPACES_DIR"] == str(scratch / "spaces")
    assert env["BACKUP_DIR"] == str(scratch / "backups")
    assert env["UPLOAD_DIR"] == str(scratch / "uploads")
    assert env["EXPORT_DIR"] == str(scratch / "exports")
    assert env["PII_IMPORT_TMP_DIR"] == str(scratch / "control" / "import-tmp")
