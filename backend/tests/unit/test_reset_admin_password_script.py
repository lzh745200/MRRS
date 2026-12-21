# -*- coding: utf-8 -*-
"""运维脚本 reset_admin_password 的导入路径与退出码回归。"""

import importlib.util
import re
import sys
from pathlib import Path
from types import SimpleNamespace


BACKEND_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = BACKEND_ROOT / "scripts" / "reset_admin_password.py"


def _load():
    name = "reset_admin_password_under_test"
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class _Query:
    def __init__(self, admin):
        self.admin = admin

    def filter(self, *args, **kwargs):
        return self

    def first(self):
        return self.admin


class _DB:
    def __init__(self, admin):
        self.admin = admin
        self.commits = 0
        self.rollbacks = 0
        self.closes = 0

    def query(self, model):
        return _Query(self.admin)

    def commit(self):
        self.commits += 1
        if self.admin is not None and getattr(self, "fail_commit", False):
            raise RuntimeError("commit failed")

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closes += 1


def test_script_adds_backend_root_not_scripts_dir():
    module = _load()
    assert module.BACKEND_ROOT == BACKEND_ROOT


def test_missing_admin_returns_nonzero_and_closes(monkeypatch, capsys):
    from app.core import database

    module = _load()
    db = _DB(None)
    monkeypatch.setattr(database, "SessionLocal", lambda: db)
    assert module.main() == 1
    assert db.commits == 0 and db.closes == 1
    assert "未找到管理员用户" in capsys.readouterr().out


def test_reset_success_clears_lock_and_forces_password_change(monkeypatch, capsys):
    from app.core import database

    module = _load()
    revoke_calls = []
    admin = SimpleNamespace(
        hashed_password="old",
        must_change_password=False,
        failed_login_count=5,
        locked_until="2026-01-01",
        revoke_all_tokens=lambda: revoke_calls.append(True),
    )
    db = _DB(admin)
    monkeypatch.setattr(database, "SessionLocal", lambda: db)
    assert module.main() == 0
    out = capsys.readouterr().out
    match = re.search(r"临时密码: (\S+)", out)
    assert match is not None
    # 用实际 bcrypt 哈希验证打印的临时密码，避免假定哈希串的内部前缀。
    from app.core.security import verify_password

    assert verify_password(match.group(1), admin.hashed_password)
    assert admin.must_change_password is True
    assert admin.failed_login_count == 0 and admin.locked_until is None
    assert revoke_calls == [True] and db.commits == 1 and db.closes == 1
    assert "管理员密码已重置" in out


def test_commit_failure_rolls_back_and_returns_nonzero(monkeypatch, capsys):
    from app.core import database
    from app.core import security

    module = _load()
    admin = SimpleNamespace(
        hashed_password="old",
        must_change_password=False,
        failed_login_count=0,
        locked_until=None,
        revoke_all_tokens=lambda: None,
    )
    db = _DB(admin)
    db.fail_commit = True
    monkeypatch.setattr(database, "SessionLocal", lambda: db)
    monkeypatch.setattr(security, "hash_password", lambda raw: "new-hash")
    assert module.main() == 1
    assert db.rollbacks == 1 and db.closes == 1
    assert "重置密码错误" in capsys.readouterr().out
