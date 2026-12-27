"""启动迁移 stamp 分支的 schema 对齐回归（2026-12-16）。

## 背景

`_run_alembic_upgrade` 对「已有业务表但无 alembic_version」的库直接 `stamp head`，
跳过全部历史迁移。旧安装库（模型新增 `TimestampMixin.sync_version` 之前建的）
若走了这条分支，版本号会被记成 head 但列仍缺失 → 账号包读取/签发持续
`no such column: account_package_*.sync_version`，且再启动也不会补。

## 本文件锁定

1. stamp 前先按当前模型补齐存量表缺失列（`account_package_*` 三表）；
2. 补列后版本号仍为 head、ORM 查询（list_exports / list_receipts /
   check_attempt_allowed）正常；
3. 重复启动幂等（第二次走 upgrade head 无副作用）；
4. 补列抛错时不得静默 stamp（由外层 fail-loud 记录，开发环境降级）。
5. `DISABLE_AUTO_MIGRATION=1`、补列真实失败、inspector 失败时同样不得 stamp
   （stamp 前补列必须以 strict=True 调用，未确认补齐就不能把库标成 head）。
"""

from __future__ import annotations

import importlib.util
import pathlib

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy.orm import sessionmaker

BACKEND = pathlib.Path(__file__).resolve().parents[2]
VERSIONS = BACKEND / "alembic" / "versions"
ACCOUNT_TABLES = (
    "account_package_exports",
    "account_package_receipts",
    "account_package_attempts",
)


def _load(path: pathlib.Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _build_legacy_db(db_path: pathlib.Path) -> str:
    """复现旧安装库：账号包三表由历史迁移建出（无 sync_version），无 alembic_version。"""
    url = f"sqlite:///{db_path.as_posix()}"
    engine = sa.create_engine(url)
    try:
        with engine.begin() as conn:
            for filename, name in (
                ("account_package_001.py", "legacy_stamp_ap_001"),
                ("account_package_attempts_001.py", "legacy_stamp_apa_001"),
            ):
                mod = _load(VERSIONS / filename, name)
                ctx = MigrationContext.configure(conn)
                with Operations.context(ctx):
                    mod.upgrade()
            conn.execute(sa.text("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT)"))
            conn.execute(sa.text("CREATE TABLE supported_villages (id INTEGER PRIMARY KEY)"))
            conn.execute(
                sa.text(
                    "INSERT INTO account_package_exports "
                    "(package_id, issuer_org_code, target_org_code, kdf_iterations, "
                    " payload_sha256, expires_at, created_at, updated_at) VALUES "
                    "('pkg-stamp', '520000', '520100', 600000, 'x', "
                    " '2030-01-01 00:00:00', '2026-12-01 00:00:00', '2026-12-01 00:00:00')"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO account_package_receipts "
                    "(package_id, state, fail_count, created_at, updated_at) VALUES "
                    "('pkg-stamp', 'used', 0, '2026-12-01 00:00:00', '2026-12-01 00:00:00')"
                )
            )
    finally:
        engine.dispose()
    return url


def _columns(engine, table: str) -> set[str]:
    with engine.connect() as conn:
        return {row[1] for row in conn.execute(sa.text(f'PRAGMA table_info("{table}")')).fetchall()}


def _setup(monkeypatch, url: str):
    from app.core import config as config_mod
    from app.core import database as db_mod

    engine = sa.create_engine(url)
    monkeypatch.setattr(config_mod.settings, "DATABASE_URL", url)
    monkeypatch.setattr(db_mod, "engine", engine)
    return engine


def test_startup_stamp_aligns_missing_sync_version_columns(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy_stamp.db"
    url = _build_legacy_db(db_path)
    engine = _setup(monkeypatch, url)

    from app.main import _migration_status, _run_alembic_upgrade

    snapshot = dict(_migration_status)
    try:
        # 前置：旧库确实缺列（否则本用例是空转）
        for table in ACCOUNT_TABLES:
            assert "sync_version" not in _columns(engine, table), table

        _run_alembic_upgrade()

        assert _migration_status["at_head"] is True
        for table in ACCOUNT_TABLES:
            assert "sync_version" in _columns(engine, table), table
        with engine.connect() as conn:
            # 从迁移脚本读取当前 head，避免每次新增迁移都要手工改这条断言。
            assert conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar() == (
                ScriptDirectory(str(BACKEND / "alembic")).get_current_head()
            )

        session = sessionmaker(bind=engine)()
        try:
            from app.services.account_package_service import AccountPackageService

            svc = AccountPackageService(session)
            assert [row.package_id for row in svc.list_exports(None)] == ["pkg-stamp"]
            assert [row.package_id for row in svc.list_receipts()] == ["pkg-stamp"]
            svc.check_attempt_allowed("export:1")  # 查询 account_package_attempts.sync_version
        finally:
            session.close()

        # 幂等：已有 alembic_version 时第二次启动走 upgrade head，不报错不重复补列
        _run_alembic_upgrade()
        assert _migration_status["at_head"] is True
    finally:
        _migration_status.clear()
        _migration_status.update(snapshot)
        engine.dispose()


def test_startup_stamp_failure_is_not_silently_stamped(tmp_path, monkeypatch):
    """补列失败时不得继续 stamp（否则会把缺列库标记成 head，故障永久化）。"""
    db_path = tmp_path / "legacy_stamp_fail.db"
    url = _build_legacy_db(db_path)
    engine = _setup(monkeypatch, url)

    from app.core import migration_helper
    from app.main import _migration_status, _run_alembic_upgrade

    calls = []

    def _boom(*args, **kwargs):
        calls.append(kwargs)
        raise RuntimeError("alter table failed")

    monkeypatch.setattr(migration_helper, "migrate_missing_columns", _boom)
    snapshot = dict(_migration_status)
    try:
        _run_alembic_upgrade()
        # 开发/测试环境：记录失败类型、不崩溃；关键是不产生 alembic_version（未 stamp）
        assert _migration_status["at_head"] is False
        assert _migration_status["error_type"] == "RuntimeError"
        assert calls and calls[0].get("strict") is True
        with engine.connect() as conn:
            tables = set(sa.inspect(conn).get_table_names())
        assert "alembic_version" not in tables
    finally:
        _migration_status.clear()
        _migration_status.update(snapshot)
        engine.dispose()


def test_startup_stamp_refuses_when_auto_migration_disabled(tmp_path, monkeypatch):
    """DISABLE_AUTO_MIGRATION=1 时不能「不校验直接 stamp」：缺列库应保持未 stamp。"""
    db_path = tmp_path / "legacy_stamp_disabled.db"
    url = _build_legacy_db(db_path)
    engine = _setup(monkeypatch, url)
    monkeypatch.setenv("DISABLE_AUTO_MIGRATION", "1")

    from app.main import _migration_status, _run_alembic_upgrade

    snapshot = dict(_migration_status)
    try:
        _run_alembic_upgrade()
        assert _migration_status["at_head"] is False
        assert _migration_status["error_type"] == "RuntimeError"
        for table in ACCOUNT_TABLES:
            assert "sync_version" not in _columns(engine, table), table
        with engine.connect() as conn:
            tables = set(sa.inspect(conn).get_table_names())
        assert "alembic_version" not in tables
    finally:
        _migration_status.clear()
        _migration_status.update(snapshot)
        engine.dispose()


def test_startup_stamp_refuses_when_real_backfill_fails(tmp_path, monkeypatch):
    """真实补列失败（_sqlite_col_spec 抛 ValueError）时不得 stamp，列也不应被补上。"""
    db_path = tmp_path / "legacy_stamp_real_fail.db"
    url = _build_legacy_db(db_path)
    engine = _setup(monkeypatch, url)

    from app.core import migration_helper
    from app.main import _migration_status, _run_alembic_upgrade

    def _bad_spec(_col):
        raise ValueError("bad column spec")

    monkeypatch.setattr(migration_helper, "_sqlite_col_spec", _bad_spec)
    snapshot = dict(_migration_status)
    try:
        _run_alembic_upgrade()
        assert _migration_status["at_head"] is False
        assert _migration_status["error_type"] == "RuntimeError"
        for table in ACCOUNT_TABLES:
            assert "sync_version" not in _columns(engine, table), table
        with engine.connect() as conn:
            tables = set(sa.inspect(conn).get_table_names())
        assert "alembic_version" not in tables
    finally:
        _migration_status.clear()
        _migration_status.update(snapshot)
        engine.dispose()


def test_startup_stamp_refuses_when_backfill_inspector_fails(tmp_path, monkeypatch):
    """补列前的 inspector 阶段失败时同样按失败处理、不 stamp。"""
    db_path = tmp_path / "legacy_stamp_inspector_fail.db"
    url = _build_legacy_db(db_path)
    engine = _setup(monkeypatch, url)

    from app.core import migration_helper
    from app.main import _migration_status, _run_alembic_upgrade

    def _bad_inspect(_engine):
        raise RuntimeError("inspect failed")

    monkeypatch.setattr(migration_helper, "sa_inspect", _bad_inspect)
    snapshot = dict(_migration_status)
    try:
        _run_alembic_upgrade()
        assert _migration_status["at_head"] is False
        assert _migration_status["error_type"] == "RuntimeError"
        with engine.connect() as conn:
            tables = set(sa.inspect(conn).get_table_names())
        assert "alembic_version" not in tables
    finally:
        _migration_status.clear()
        _migration_status.update(snapshot)
        engine.dispose()


@pytest.mark.parametrize("table", ACCOUNT_TABLES)
def test_legacy_db_fixture_really_lacks_sync_version(table):
    """夹具自检：三张账号包表在旧库中确实没有 sync_version（防止回归时空转）。"""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        url = _build_legacy_db(pathlib.Path(tmp) / "x.db")
        engine = sa.create_engine(url)
        try:
            assert "sync_version" not in _columns(engine, table)
        finally:
            engine.dispose()
