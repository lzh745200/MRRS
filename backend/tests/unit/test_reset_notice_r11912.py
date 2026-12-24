"""v1.19.12 麒麟离线重置通知消费（app.services.reset_notice）补测。"""

from __future__ import annotations

import json
import logging
import os
import stat
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import reset_notice as rn


@pytest.fixture
def meta_file(tmp_path, monkeypatch):
    from app.core.config import settings

    meta = tmp_path / "reset-password.txt"
    marker = tmp_path / "reset-password.consumed"
    monkeypatch.setattr(settings, "RESET_PASSWORD_NOTICE_META", str(meta))
    monkeypatch.setattr(settings, "RESET_PASSWORD_CONSUMED_MARKER", str(marker))
    yield SimpleNamespace(meta=meta, marker=marker, tmp=tmp_path)


def _write_meta(path: Path, payload) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


def _good_meta(**overrides):
    base = {
        "schema": 1,
        "space_id": "default",
        "user_id": 7,
        "username": "admin",
        "nonce": "n-1",
    }
    base.update(overrides)
    return base


def test_read_notice_meta_variants(tmp_path, caplog):
    assert rn._read_notice_meta(None) is None

    missing = tmp_path / "missing.json"
    with caplog.at_level(logging.WARNING, logger=rn.__name__):
        assert rn._read_notice_meta(missing) is None
    assert any("不存在或无法解析" in r.message for r in caplog.records)

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    assert rn._read_notice_meta(bad_json) is None

    not_dict = tmp_path / "list.json"
    not_dict.write_text("[1,2]", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger=rn.__name__):
        caplog.clear()
        assert rn._read_notice_meta(not_dict) is None
    assert any("schema 非预期" in r.message for r in caplog.records)

    wrong_schema = tmp_path / "schema.json"
    wrong_schema.write_text(json.dumps({"schema": 2}), encoding="utf-8")
    assert rn._read_notice_meta(wrong_schema) is None

    ok = tmp_path / "ok.json"
    _write_meta(ok, _good_meta())
    assert rn._read_notice_meta(ok) == _good_meta()


def test_read_notice_meta_type_error_path(monkeypatch):
    class BadPath:
        def read_text(self, encoding="utf-8"):
            raise TypeError("bad path")

    assert rn._read_notice_meta(BadPath()) is None


@pytest.mark.parametrize(
    "overrides,expected",
    [
        ({}, True),
        ({"space_id": "sp_0123456789abcdef"}, False),
        ({"user_id": "7"}, False),
        ({"user_id": True}, False),
        ({"user_id": 8}, False),
        ({"username": "other"}, False),
        ({"nonce": 123}, False),
        ({"nonce": ""}, False),
        ({"nonce": "   "}, False),
    ],
)
def test_matches_meta(overrides, expected):
    meta = _good_meta(**overrides)
    assert rn._matches_meta(meta, user_id=7, username="admin") is expected


def test_atomic_write_json_and_chmod_failure_paths(tmp_path, monkeypatch):
    target = tmp_path / "nested" / "out.json"
    rn._atomic_write_json(target, {"a": 1})
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 1}

    # chmod 失败不影响写入（Windows 上可能不抛，这里显式替换为抛错）
    calls = {"n": 0}
    real_chmod = os.chmod

    def flaky_chmod(path, mode):
        calls["n"] += 1
        raise OSError("not supported")

    monkeypatch.setattr(rn.os, "chmod", flaky_chmod)
    rn._atomic_write_json(target, {"a": 2})
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 2}
    assert calls["n"] >= 1
    monkeypatch.setattr(rn.os, "chmod", real_chmod)


def test_atomic_write_json_cleans_tmp_on_replace_failure(tmp_path, monkeypatch, caplog):
    target = tmp_path / "out.json"
    real_replace = os.replace

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(rn.os, "replace", boom)
    with pytest.raises(OSError):
        rn._atomic_write_json(target, {"a": 1})
    leftovers = list(tmp_path.glob(".out.json.*.tmp"))
    assert leftovers == []
    monkeypatch.setattr(rn.os, "replace", real_replace)

    # 清理 tmp 本身失败时仅告警
    monkeypatch.setattr(rn.os, "replace", boom)
    real_unlink = Path.unlink

    def bad_unlink(self, *a, **k):
        if self.name.endswith(".tmp"):
            raise OSError("locked")
        return real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", bad_unlink)
    with caplog.at_level(logging.WARNING, logger=rn.__name__):
        with pytest.raises(OSError):
            rn._atomic_write_json(target, {"a": 1})
    assert any("清理重置通知临时文件失败" in r.message for r in caplog.records)


def test_notify_password_changed_non_default_space_returns_false(meta_file):
    _write_meta(meta_file.meta, _good_meta())
    user = SimpleNamespace(id=7, username="admin")
    assert rn.notify_password_changed(user, space_id="sp_0123456789abcdef") is False
    assert not meta_file.marker.exists()


def test_notify_password_changed_uses_context_space(meta_file):
    from app.core.space_context import current_space

    _write_meta(meta_file.meta, _good_meta())
    user = SimpleNamespace(id=7, username="admin")
    with current_space("default"):
        assert rn.notify_password_changed(user, changed_at=datetime(2026, 1, 1, 0, 0, 0)) is True
    payload = json.loads(meta_file.marker.read_text(encoding="utf-8"))
    assert payload["space_id"] == "default"
    assert payload["user_id"] == 7 and payload["username"] == "admin"
    assert payload["nonce"] == "n-1"
    assert payload["changed_at"] == "2026-01-01T00:00:00Z"


def test_notify_password_changed_user_validation(meta_file):
    _write_meta(meta_file.meta, _good_meta())
    assert rn.notify_password_changed(SimpleNamespace(id="7", username="admin")) is False
    assert rn.notify_password_changed(SimpleNamespace(id=7, username="")) is False
    assert rn.notify_password_changed(SimpleNamespace(id=7, username=None)) is False
    assert rn.notify_password_changed(object()) is False
    assert not meta_file.marker.exists()


def test_notify_password_changed_settings_validation(meta_file, monkeypatch):
    from app.core.config import settings

    _write_meta(meta_file.meta, _good_meta())
    user = SimpleNamespace(id=7, username="admin")
    monkeypatch.setattr(settings, "RESET_PASSWORD_NOTICE_META", "")
    assert rn.notify_password_changed(user) is False
    monkeypatch.setattr(settings, "RESET_PASSWORD_NOTICE_META", 123)
    assert rn.notify_password_changed(user) is False
    monkeypatch.setattr(settings, "RESET_PASSWORD_NOTICE_META", str(meta_file.meta))
    monkeypatch.setattr(settings, "RESET_PASSWORD_CONSUMED_MARKER", "")
    assert rn.notify_password_changed(user) is False
    monkeypatch.setattr(settings, "RESET_PASSWORD_CONSUMED_MARKER", None)
    assert rn.notify_password_changed(user) is False
    monkeypatch.setattr(settings, "RESET_PASSWORD_CONSUMED_MARKER", meta_file.marker)
    assert rn.notify_password_changed(user) is False


def test_notify_password_changed_meta_mismatch(meta_file):
    user = SimpleNamespace(id=7, username="admin")
    # meta 文件不存在
    assert rn.notify_password_changed(user) is False
    # 其他空间标记
    _write_meta(meta_file.meta, _good_meta(space_id="sp_0123456789abcdef"))
    assert rn.notify_password_changed(user) is False
    # 其它用户
    _write_meta(meta_file.meta, _good_meta(user_id=8))
    assert rn.notify_password_changed(user) is False
    assert not meta_file.marker.exists()


def test_notify_password_changed_default_changed_at_and_naive(meta_file):
    _write_meta(meta_file.meta, _good_meta())
    user = SimpleNamespace(id=7, username="admin")
    assert rn.notify_password_changed(user) is True
    payload = json.loads(meta_file.marker.read_text(encoding="utf-8"))
    assert payload["changed_at"].endswith("Z")
    assert payload["changed_at"].startswith(datetime.now(timezone.utc).strftime("%Y-"))

    aware = datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone.utc)
    assert rn.notify_password_changed(user, changed_at=aware) is True
    payload = json.loads(meta_file.marker.read_text(encoding="utf-8"))
    assert payload["changed_at"] == "2026-03-04T05:06:07Z"

    naive = datetime(2026, 3, 4, 5, 6, 7)
    assert rn.notify_password_changed(user, changed_at=naive) is True
    payload = json.loads(meta_file.marker.read_text(encoding="utf-8"))
    assert payload["changed_at"] == "2026-03-04T05:06:07Z"


def test_notify_password_changed_outer_exception_returns_false(meta_file, monkeypatch, caplog):
    _write_meta(meta_file.meta, _good_meta())
    user = SimpleNamespace(id=7, username="admin")

    def boom(*a, **k):
        raise RuntimeError("fs")

    monkeypatch.setattr(rn, "_atomic_write_json", boom)
    with caplog.at_level(logging.WARNING, logger=rn.__name__):
        assert rn.notify_password_changed(user) is False
    assert any("写入重置通知 consumed 标记失败" in r.message for r in caplog.records)
    assert not meta_file.marker.exists()
