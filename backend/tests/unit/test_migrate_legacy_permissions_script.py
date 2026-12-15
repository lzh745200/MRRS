# -*- coding: utf-8 -*-
"""存量权限码迁移脚本单测：dry-run / 应用 / 备份 / 幂等 / 未匹配保留。"""

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _load():
    name = "migrate_legacy_permissions_t"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "scripts" / "migrate_legacy_permissions.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "perm.db"
    con = sqlite3.connect(path)
    con.executescript("""
    CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT,
                        permissions TEXT, allowed_permissions TEXT);
    CREATE TABLE rbac_user_permissions (id TEXT PRIMARY KEY, user_id INTEGER, permission TEXT);
    CREATE TABLE rbac_role_permissions (id TEXT PRIMARY KEY, role_id TEXT, permission TEXT);
    """)
    con.executemany(
        "INSERT INTO users VALUES (?,?,?,?)",
        [
            (1, "admin", "village:read,fund:write,bogus:thing",
             json.dumps(["user:read", "village:manage"])),
            (2, "u2", None, "[]"),
        ],
    )
    con.executemany(
        "INSERT INTO rbac_user_permissions VALUES (?,?,?)",
        [
            ("u1", 1, "village:read"),          # 与下面的规范码重复 → 删除
            ("u2", 1, "villages:read"),
            ("u3", 2, "project:write"),          # 单数前缀 → 更新
            ("u4", 2, "org:manage"),             # 粗粒度 → 展开多码
            ("u5", 2, "bogus:thing"),            # 未匹配 → 保留
        ],
    )
    con.executemany(
        "INSERT INTO rbac_role_permissions VALUES (?,?,?)",
        [
            ("r1", "role-a", "system:read"),
            ("r2", "role-a", "fund:manage"),
        ],
    )
    con.commit()
    con.close()
    return path


def _url(path: Path) -> str:
    return "sqlite:///" + path.as_posix()


def test_pure_helpers():
    from app.core.permission_catalog import get_catalog

    module = _load()
    catalog = get_catalog()
    assert module.canonical_codes("village:read", catalog) == (["villages:read"], True)
    assert module.canonical_codes("villages:read", catalog) == (["villages:read"], True)
    assert module.canonical_codes("bogus:x", catalog) == (["bogus:x"], False)
    assert module.canonical_codes("", catalog) == ([], True)
    result = module.migrate_code_list(["village:read", "villages:read"], catalog)
    assert result["after"] == ["villages:read"] and result["changed"] is True
    assert module._split_json("not-json") == []
    assert module._split_json('{"a":1}') == []
    assert module._split_json('["a", 3, " b "]') == ["a", "b"]
    assert module._split_csv(" a , ,b ") == ["a", "b"]


def test_dry_run_apply_and_idempotent(db_path, tmp_path, capsys):
    module = _load()
    url = _url(db_path)

    # 1) dry-run 不写库
    assert module.main(["--db-url", url, "--dry-run"]) == 0
    assert "[dry-run] 未写库" in capsys.readouterr().out
    con = sqlite3.connect(db_path)
    assert con.execute("SELECT permissions FROM users WHERE id=1").fetchone()[0].startswith("village:read")
    con.close()

    # 2) --apply 缺少备份必须拒绝
    assert module.main(["--db-url", url, "--apply"]) == 2
    assert "必须同时提供 --backup" in capsys.readouterr().err

    # 3) apply + backup
    backup = tmp_path / "backup.json"
    assert module.main(["--db-url", url, "--apply", "--backup", str(backup)]) == 0
    out = capsys.readouterr().out
    assert "未匹配（保持原样）" in out and "bogus:thing" in out
    data = json.loads(backup.read_text(encoding="utf-8"))
    assert data["plan"]["summary"]["unmatched"] == 1

    con = sqlite3.connect(db_path)
    perms, allowed = con.execute(
        "SELECT permissions, allowed_permissions FROM users WHERE id=1").fetchone()
    assert perms == "villages:read,funds:write,bogus:thing"
    assert set(json.loads(allowed)) == {
        "users-orgs:read", "villages:read", "villages:write", "villages:delete",
    }
    user_perms = sorted(r[0] for r in con.execute(
        "SELECT permission FROM rbac_user_permissions"))
    assert "village:read" not in user_perms
    assert "villages:read" in user_perms
    assert "projects:write" in user_perms
    assert "organizations:read" in user_perms and "organizations:write" in user_perms
    assert "organizations:delete" in user_perms
    assert "bogus:thing" in user_perms
    role_perms = sorted(r[0] for r in con.execute(
        "SELECT permission FROM rbac_role_permissions"))
    assert "system:read" in role_perms
    assert "funds:read" in role_perms and "funds:write" in role_perms and "funds:delete" in role_perms
    assert "fund:manage" not in role_perms
    con.close()

    # 4) 再跑一次幂等（0 变更）
    assert module.main(["--db-url", url, "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["summary"] == {
        "users_permissions": 0, "users_allowed": 0,
        "rbac_user_permissions": 0, "rbac_role_permissions": 0, "unmatched": 1,
    }
