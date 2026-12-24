"""离线超级管理员密码重置 CLI（v1.19.12 设计）。

覆盖默认空间校验、超级管理员目标选择、暂存文件安全写入、事务内改密/审计、
审计链、失败回滚，以及 main 的输出和退出码。旧版本的服务停止/备份/命令行
确认语义已废弃（由 root 包装脚本负责停止与恢复服务），不再保留过期断言。
"""

from __future__ import annotations

import importlib
import json
import os
import pkgutil
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session

import app.models
from app.cli import reset_admin_password as reset_cli
from app.core.config import settings
from app.core.security import hash_password, verify_password
from app.models.audit import AuditLog
from app.models.base import Base
from app.models.user import User

OLD_PASSWORD = "OldPassw0rd!x"
NEW_PASSWORD = "NewPassw0rd!x"
_MODELS_LOADED = False


def _load_all_models() -> None:
    global _MODELS_LOADED
    if _MODELS_LOADED:
        return
    for module_info in pkgutil.walk_packages(app.models.__path__, prefix="app.models."):
        importlib.import_module(module_info.name)
    _MODELS_LOADED = True


def _sqlite_url(path: Path) -> str:
    return f"sqlite:///{path.as_posix()}"


def _create_schema(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(_sqlite_url(db_path))
    try:
        Base.metadata.create_all(engine)
    finally:
        engine.dispose()


def _with_session(db_path: Path):
    return Session(create_engine(_sqlite_url(db_path)))


def _add_user(
    db_path: Path,
    username: str = "admin",
    *,
    role: str = "super_admin",
    is_superuser: bool = False,
    is_active: bool = True,
    token_version: int = 3,
) -> int:
    engine = create_engine(_sqlite_url(db_path))
    try:
        with Session(engine) as session:
            user = User(
                username=username,
                hashed_password=hash_password(OLD_PASSWORD),
                role=role,
                is_superuser=is_superuser,
                is_active=is_active,
                token_version=token_version,
                failed_login_count=4,
                locked_until=datetime.now(timezone.utc),
                must_change_password=False,
            )
            session.add(user)
            session.commit()
            return int(user.id)
    finally:
        engine.dispose()


def _user_state(db_path: Path, username: str = "admin") -> dict:
    engine = create_engine(_sqlite_url(db_path))
    try:
        with Session(engine) as session:
            row = session.query(User).filter(User.username == username).one()
            return {
                "id": row.id,
                "hashed_password": row.hashed_password,
                "role": row.role,
                "is_active": row.is_active,
                "token_version": row.token_version,
                "failed_login_count": row.failed_login_count,
                "locked_until": row.locked_until,
                "must_change_password": row.must_change_password,
            }
    finally:
        engine.dispose()


def _audit_rows(db_path: Path) -> list[dict]:
    engine = create_engine(_sqlite_url(db_path))
    try:
        with Session(engine) as session:
            return [
                {
                    "action": row.action,
                    "username": row.username,
                    "resource_type": row.resource_type,
                    "resource_id": row.resource_id,
                    "user_agent": row.user_agent,
                    "status": row.status,
                    "level": row.level,
                    "user_id": row.user_id,
                    "prev_hash": row.prev_hash,
                    "payload_hash": row.payload_hash,
                    "new_value": row.new_value,
                }
                for row in session.query(AuditLog).order_by(AuditLog.id).all()
            ]
    finally:
        engine.dispose()


@pytest.fixture
def reset_env(tmp_path, monkeypatch):
    _load_all_models()
    default_db = tmp_path / "data" / "rural_revitalization.db"
    staging = tmp_path / "staging" / "reset-password.staging"
    db_url = _sqlite_url(default_db)
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setattr(settings, "DATABASE_URL", db_url)
    monkeypatch.setattr(settings, "RESET_PASSWORD_STAGING_FILE", str(staging))
    return SimpleNamespace(tmp_path=tmp_path, default_db=default_db, staging=staging)


def test_configured_staging_path_defaults_when_setting_blank(monkeypatch):
    monkeypatch.setattr(settings, "RESET_PASSWORD_STAGING_FILE", "  ")
    assert reset_cli._configured_staging_path() == Path(reset_cli.DEFAULT_STAGING_FILE)


def test_resolve_staging_path_accepts_configured_and_explicit_file(reset_env):
    configured = reset_cli._resolve_staging_path(None)
    explicit = reset_cli._resolve_staging_path(str(reset_env.staging.with_name("other.staging")))
    assert configured == reset_env.staging.resolve()
    assert explicit == reset_env.staging.with_name("other.staging").resolve()


def test_resolve_staging_path_rejects_relative_and_outside(reset_env):
    with pytest.raises(reset_cli.ResetError, match="绝对路径"):
        reset_cli._resolve_staging_path("relative.staging")
    with pytest.raises(reset_cli.ResetError, match="允许目录"):
        reset_cli._resolve_staging_path(str(reset_env.tmp_path / "outside.staging"))


def test_resolve_database_path_requires_existing_database(reset_env):
    with pytest.raises(reset_cli.ResetError, match="数据库不存在"):
        reset_cli._resolve_database_path()
    reset_env.default_db.parent.mkdir(parents=True, exist_ok=True)
    reset_env.default_db.write_bytes(b"")
    assert reset_cli._resolve_database_path() == reset_env.default_db.resolve()


def test_generate_temporary_password_retries_weak_candidates(monkeypatch):
    from app.core.security import PasswordPolicy

    monkeypatch.setattr("app.core.security.generate_password", lambda **_kwargs: "weak")
    with patch.object(PasswordPolicy, "validate", side_effect=[(False, "弱"), (True, "")]):
        assert reset_cli._generate_temporary_password("admin") == "weak"


def test_generate_temporary_password_exhaustion_is_generic(monkeypatch):
    from app.core.security import PasswordPolicy

    monkeypatch.setattr("app.core.security.generate_password", lambda **_kwargs: "weak")
    with patch.object(PasswordPolicy, "validate", return_value=(False, "弱")):
        with pytest.raises(reset_cli.ResetError, match="无法生成符合密码策略"):
            reset_cli._generate_temporary_password("admin")


def test_select_target_user_covers_missing_multi_admin_and_non_super_errors(reset_env):
    _create_schema(reset_env.default_db)
    _add_user(reset_env.default_db, "admin")
    _add_user(reset_env.default_db, "root")
    _add_user(reset_env.default_db, "viewer", role="viewer")
    with _with_session(reset_env.default_db) as session:
        with pytest.raises(reset_cli.ResetError, match="多个超级管理员账号（admin, root）"):
            reset_cli._select_target_user(session, None)
        assert reset_cli._select_target_user(session, " root ").username == "root"
        with pytest.raises(reset_cli.ResetError, match="不能为空"):
            reset_cli._select_target_user(session, "   ")
        with pytest.raises(reset_cli.ResetError, match="用户不存在: missing"):
            reset_cli._select_target_user(session, "missing")
        with pytest.raises(reset_cli.ResetError, match="不是超级管理员"):
            reset_cli._select_target_user(session, "viewer")
        with pytest.raises(reset_cli.ResetError, match="不允许的字符"):
            _add_user(reset_env.default_db, 'bad"name')
            reset_cli._select_target_user(session, 'bad"name')


def test_select_target_user_allows_unique_default_admin_and_superuser_flag(reset_env):
    _create_schema(reset_env.default_db)
    _add_user(reset_env.default_db, "admin", role="admin", is_superuser=True)
    with _with_session(reset_env.default_db) as session:
        assert reset_cli._select_target_user(session, None).username == "admin"
        assert reset_cli._is_super_admin(SimpleNamespace(role="viewer", is_superuser=True)) is True
        assert reset_cli._is_super_admin(SimpleNamespace(role="viewer", is_superuser=False)) is False


def test_write_staging_temp_success_and_private_mode(reset_env):
    path = reset_env.tmp_path / "private" / "staging"
    tmp_path = reset_cli._write_staging_temp(path, "secret\n")
    assert tmp_path.parent == path.parent
    assert tmp_path.read_text(encoding="utf-8") == "secret\n"
    if os.name != "nt":
        assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o600


def test_write_staging_temp_cleans_up_after_fsync_failure(reset_env, monkeypatch):
    path = reset_env.tmp_path / "private" / "staging"
    monkeypatch.setattr(reset_cli.os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(reset_cli.ResetError, match="无法写入密码暂存文件"):
        reset_cli._write_staging_temp(path, "secret\n")
    assert list(path.parent.glob("*.tmp")) == []


def test_write_staging_temp_failure_before_temp_created_is_generic(reset_env, monkeypatch):
    path = reset_env.tmp_path / "private" / "staging"
    with patch.object(reset_cli.tempfile, "mkstemp", side_effect=OSError("disk")):
        with pytest.raises(reset_cli.ResetError, match="无法写入密码暂存文件"):
            reset_cli._write_staging_temp(path, "secret\n")


def test_install_staging_success_and_failure_cleans_temp(reset_env, monkeypatch):
    source = reset_env.tmp_path / "source.tmp"
    target = reset_env.tmp_path / "target"
    source.write_text("hello", encoding="utf-8")
    reset_cli._install_staging(source, target)
    assert not source.exists() and target.read_text(encoding="utf-8") == "hello"

    source2 = reset_env.tmp_path / "source2.tmp"
    source2.write_text("bye", encoding="utf-8")
    monkeypatch.setattr(reset_cli.os, "replace", lambda _a, _b: (_ for _ in ()).throw(OSError("busy")))
    with pytest.raises(reset_cli.ResetError, match="安装密码暂存文件失败"):
        reset_cli._install_staging(source2, reset_env.tmp_path / "target2")
    assert not source2.exists()


def test_perform_reset_updates_password_clears_lock_and_writes_audit_chain(reset_env):
    _create_schema(reset_env.default_db)
    admin_id = _add_user(reset_env.default_db, "admin", token_version=3)
    result = reset_cli._perform_reset(
        reset_env.default_db,
        reset_env.staging,
        None,
        NEW_PASSWORD,
        "nonce-1",
        "2026-01-01T00:00:00Z",
    )
    assert result["user_id"] == admin_id
    assert result["username"] == "admin"
    assert result["token_version_before"] == 3
    assert result["token_version"] == 4
    assert result["was_active"] is True
    state = _user_state(reset_env.default_db)
    assert verify_password(NEW_PASSWORD, state["hashed_password"])
    assert not verify_password(OLD_PASSWORD, state["hashed_password"])
    assert state["must_change_password"] is True
    assert state["failed_login_count"] == 0
    assert state["locked_until"] is None
    assert state["role"] == "super_admin"
    assert state["is_active"] is True
    body = reset_env.staging.read_text(encoding="utf-8")
    assert "schema=1\n" in body
    assert "space_id=default\n" in body
    assert "user_id=" in body and "nonce=nonce-1\n" in body
    assert "password=" + NEW_PASSWORD + "\n" in body
    audits = _audit_rows(reset_env.default_db)
    assert len(audits) == 1
    row = audits[0]
    assert row["action"] == "reset_admin_password"
    assert row["username"] == "kylin-reset-tool"
    assert row["user_agent"] == "assistance-reset-admin-password"
    assert row["user_id"] is None
    assert row["resource_type"] == "user" and row["resource_id"] == str(admin_id)
    assert row["status"] == "success" and row["level"] == "warning"
    assert row["prev_hash"] is None
    assert row["new_value"]["target_username"] == "admin"
    assert row["new_value"]["space_id"] == "default"
    assert row["new_value"]["token_version_before"] == 3
    assert row["new_value"]["token_version_after"] == 4
    assert row["new_value"]["must_change_password"] is True
    assert row["new_value"]["was_active"] is True
    assert NEW_PASSWORD not in json.dumps(row, ensure_ascii=False, default=str)

    second = reset_cli._perform_reset(
        reset_env.default_db,
        reset_env.staging,
        "admin",
        NEW_PASSWORD,
        "nonce-2",
        "2026-01-01T00:01:00Z",
    )
    audits = _audit_rows(reset_env.default_db)
    assert audits[1]["prev_hash"] == audits[0]["payload_hash"]
    assert second["audit_prev_hash"] == audits[0]["payload_hash"]
    assert second["token_version_before"] == 4


def test_perform_reset_keeps_inactive_account_inactive(reset_env):
    _create_schema(reset_env.default_db)
    _add_user(reset_env.default_db, "admin", is_active=False)
    result = reset_cli._perform_reset(
        reset_env.default_db, reset_env.staging, None, NEW_PASSWORD, "n", "t"
    )
    assert result["was_active"] is False
    assert _user_state(reset_env.default_db)["is_active"] is False


def test_perform_reset_rejects_write_lock_without_changing_password(reset_env):
    _create_schema(reset_env.default_db)
    _add_user(reset_env.default_db)
    before = _user_state(reset_env.default_db)
    lock_error = OperationalError("BEGIN IMMEDIATE", {}, Exception("locked"))
    with patch("sqlalchemy.orm.Session.execute", side_effect=lock_error):
        with pytest.raises(reset_cli.ResetError, match="写操作占用"):
            reset_cli._perform_reset(
                reset_env.default_db, reset_env.staging, None, NEW_PASSWORD, "n", "t"
            )
    assert _user_state(reset_env.default_db)["hashed_password"] == before["hashed_password"]
    assert not reset_env.staging.exists()


def test_perform_reset_commit_failure_rolls_back_and_removes_staging(reset_env):
    _create_schema(reset_env.default_db)
    _add_user(reset_env.default_db)
    before = _user_state(reset_env.default_db)
    with patch("sqlalchemy.orm.Session.commit", side_effect=SQLAlchemyError("fail")):
        with pytest.raises(reset_cli.ResetError, match="数据库更新失败"):
            reset_cli._perform_reset(
                reset_env.default_db, reset_env.staging, None, NEW_PASSWORD, "n", "t"
            )
    after = _user_state(reset_env.default_db)
    assert after["hashed_password"] == before["hashed_password"]
    assert after["token_version"] == before["token_version"]
    assert not reset_env.staging.exists()
    assert _audit_rows(reset_env.default_db) == []


def test_perform_reset_staging_write_error_propagates_before_update(reset_env):
    _create_schema(reset_env.default_db)
    _add_user(reset_env.default_db)
    before = _user_state(reset_env.default_db)
    with patch.object(reset_cli, "_write_staging_temp", side_effect=reset_cli.ResetError("写失败")):
        with pytest.raises(reset_cli.ResetError, match="写失败"):
            reset_cli._perform_reset(
                reset_env.default_db, reset_env.staging, None, NEW_PASSWORD, "n", "t"
            )
    assert _user_state(reset_env.default_db)["hashed_password"] == before["hashed_password"]


def test_perform_reset_install_failure_surfaces_after_commit(reset_env):
    _create_schema(reset_env.default_db)
    _add_user(reset_env.default_db)
    with patch.object(reset_cli, "_install_staging", side_effect=reset_cli.ResetError("安装失败")):
        with pytest.raises(reset_cli.ResetError, match="安装失败"):
            reset_cli._perform_reset(
                reset_env.default_db, reset_env.staging, None, NEW_PASSWORD, "n", "t"
            )
    assert verify_password(NEW_PASSWORD, _user_state(reset_env.default_db)["hashed_password"])


def test_main_success_does_not_print_password_and_returns_zero(reset_env, monkeypatch, capsys):
    _create_schema(reset_env.default_db)
    _add_user(reset_env.default_db)
    monkeypatch.setattr(reset_cli, "_generate_temporary_password", lambda _username: NEW_PASSWORD)
    rc = reset_cli.main([])
    captured = capsys.readouterr()
    assert rc == 0
    assert "超级管理员密码重置成功（离线）" in captured.out
    assert "数据空间: default" in captured.out
    assert "用户名:   admin" in captured.out
    assert str(reset_env.staging) in captured.out
    assert NEW_PASSWORD not in captured.out + captured.err
    assert verify_password(NEW_PASSWORD, _user_state(reset_env.default_db)["hashed_password"])


def test_main_accepts_explicit_username_for_policy_and_warns_inactive(reset_env, monkeypatch, capsys):
    _create_schema(reset_env.default_db)
    _add_user(reset_env.default_db, "admin", is_active=False)
    seen = []
    monkeypatch.setattr(
        reset_cli, "_generate_temporary_password", lambda username: seen.append(username) or NEW_PASSWORD
    )
    rc = reset_cli.main(["--username", "admin"])
    captured = capsys.readouterr()
    assert rc == 0
    assert seen == ["admin"]
    assert "is_active=False" in captured.err
    assert NEW_PASSWORD not in captured.out + captured.err


def test_main_reports_reset_error_as_generic_stderr(reset_env, capsys):
    rc = reset_cli.main([])
    captured = capsys.readouterr()
    assert rc == 1
    assert "错误: 默认数据空间数据库不存在" in captured.err


def test_main_catches_unexpected_exception_without_leaking_detail(reset_env, monkeypatch, capsys):
    def boom():
        raise RuntimeError("secret-db-path")

    monkeypatch.setattr(reset_cli, "_resolve_database_path", boom)
    rc = reset_cli.main([])
    captured = capsys.readouterr()
    assert rc == 1
    assert "检查服务状态与数据目录权限后重试" in captured.err
    assert "secret-db-path" not in captured.err
    assert "Traceback" not in captured.err


def test_main_refuses_multiple_superadmins_without_username(reset_env, capsys):
    _create_schema(reset_env.default_db)
    _add_user(reset_env.default_db, "admin")
    _add_user(reset_env.default_db, "root")
    rc = reset_cli.main([])
    captured = capsys.readouterr()
    assert rc == 1
    assert "多个超级管理员账号（admin, root）" in captured.err


def test_parser_accepts_documented_options():
    parser = reset_cli._build_parser()
    args = parser.parse_args(["--username", "root", "--notice-staging", "/tmp/x"])
    assert args.username == "root"
    assert args.notice_staging == "/tmp/x"


def test_start_entry_help_dispatches_to_offline_cli_without_server():
    backend_dir = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, str(backend_dir / "start.py"), "--reset-admin-password", "--help"],
        cwd=str(backend_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "assistance-reset-admin-password" in result.stdout
    assert "usage:" in result.stdout.lower()
    assert "Uvicorn running" not in result.stdout
