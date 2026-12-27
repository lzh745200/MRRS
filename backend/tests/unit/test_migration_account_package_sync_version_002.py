"""sync_version 全表补列迁移回归（``account_package_sync_version_002``）+ 真实链路。

## 背景
v1.19.5 升级现场报错：``no such column: account_package_exports.sync_version`` /
``account_package_receipts.sync_version`` / ``account_package_attempts.sync_version``。
根因是 ``TimestampMixin`` 声明的 ``sync_version`` 在部分历史建表迁移中缺失，
而生产默认 ``ENABLE_AUTO_MIGRATION=false``，启动不再自动补列。
前序 ``account_package_sync_version_001`` 只补了 receipts/attempts，漏了 exports。

## 本文件锁定
1. ``_002`` 按当前 ORM 元数据，把**所有**声明 sync_version 的存量表幂等补列并回填 1；
2. 非 sync_version 表不受影响；表缺失/列已存在均跳过；downgrade 为 no-op 保留数据；
3. 完整 Alembic 链：从 ``account_package_long_term_001`` 旧库（三张账号包表均无
   sync_version）执行 ``upgrade head`` 后，三表均补齐，list_exports / list_receipts /
   check_attempt_allowed 与 GET /account-packages、/receipts 接口直接调用不再报错。
"""

from __future__ import annotations

import importlib.util
import pathlib
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy.orm import sessionmaker

BACKEND = pathlib.Path(__file__).resolve().parents[2]
VERSIONS = BACKEND / "alembic" / "versions"
MIGRATION_PATH = VERSIONS / "account_package_sync_version_002.py"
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


def _run(mod, conn, fn: str):
    ctx = MigrationContext.configure(conn)
    with Operations.context(ctx):
        getattr(mod, fn)()


def _columns(conn, table: str) -> set[str]:
    return {row[1] for row in conn.execute(sa.text(f'PRAGMA table_info("{table}")')).fetchall()}


@pytest.fixture()
def bind():
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        yield conn
    engine.dispose()


def test_metadata_target_tables_include_account_package_tables():
    mod = _load(MIGRATION_PATH, "session_sync_002_meta")
    targets = mod.model_sync_version_tables()
    assert set(ACCOUNT_TABLES) <= set(targets)
    # 全部目标表来自模型 sync_version 列，不含无该列的 audit_logs。
    assert "audit_logs" not in targets
    assert targets == sorted(set(targets))


def test_upgrade_adds_missing_sync_version_to_all_existing_model_tables(bind):
    mod = _load(MIGRATION_PATH, "session_sync_002_full")
    targets = mod.model_sync_version_tables()
    for table in targets:
        bind.execute(sa.text(f'CREATE TABLE "{table}" (id INTEGER PRIMARY KEY)'))
        bind.execute(sa.text(f'INSERT INTO "{table}" (id) VALUES (1)'))
    bind.execute(sa.text('CREATE TABLE "audit_logs" (id INTEGER PRIMARY KEY)'))

    _run(mod, bind, "upgrade")

    for table in targets:
        assert "sync_version" in _columns(bind, table), table
        value = bind.execute(
            sa.text(f'SELECT sync_version FROM "{table}" WHERE id = 1')
        ).scalar()
        assert value == 1
    assert "sync_version" not in _columns(bind, "audit_logs")

    # 幂等：已有列再次执行不报错、不改值
    bind.execute(sa.text('UPDATE "funds" SET sync_version = 7 WHERE id = 1'))
    _run(mod, bind, "upgrade")
    assert bind.execute(sa.text('SELECT sync_version FROM "funds" WHERE id = 1')).scalar() == 7


def test_upgrade_and_downgrade_skip_missing_tables_and_preserve_existing(bind):
    mod = _load(MIGRATION_PATH, "session_sync_002_missing")
    _run(mod, bind, "upgrade")  # 全空库：所有表缺失 → 跳过
    _run(mod, bind, "downgrade")  # no-op

    bind.execute(sa.text('CREATE TABLE "account_package_exports" (id INTEGER PRIMARY KEY)'))
    _run(mod, bind, "upgrade")
    _run(mod, bind, "downgrade")

    assert "sync_version" in _columns(bind, "account_package_exports")


def _legacy_migration_schema(db_path: pathlib.Path) -> None:
    """在临时 SQLite 中复现升级前的账号包旧库（三表均由历史迁移建出、无 sync_version）。"""
    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    with engine.begin() as conn:
        for filename, name in (
            ("account_package_001.py", "legacy_account_package_001"),
            ("account_package_attempts_001.py", "legacy_account_package_attempts_001"),
        ):
            mod = _load(VERSIONS / filename, name)
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mod.upgrade()
        conn.execute(sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
        conn.execute(
            sa.text("INSERT INTO alembic_version (version_num) VALUES ('account_package_long_term_001')")
        )
        conn.execute(
            sa.text(
                "INSERT INTO account_package_exports "
                "(package_id, issuer_org_code, target_org_code, kdf_iterations, payload_sha256, "
                " expires_at, created_at, updated_at) VALUES "
                "('pkg-legacy', '520000', '520100', 600000, 'abc', '2030-01-01 00:00:00', "
                " '2026-12-01 00:00:00', '2026-12-01 00:00:00')"
            )
        )
        conn.execute(
            sa.text(
                "INSERT INTO account_package_receipts "
                "(package_id, state, fail_count, created_at, updated_at) VALUES "
                "('pkg-legacy', 'used', 0, '2026-12-01 00:00:00', '2026-12-01 00:00:00')"
            )
        )
        conn.execute(
            sa.text(
                "INSERT INTO account_package_attempts "
                "(subject_key, fail_count, created_at, updated_at) VALUES "
                "('export:1', 0, '2026-12-01 00:00:00', '2026-12-01 00:00:00')"
            )
        )
    engine.dispose()


def test_alembic_upgrade_head_repairs_legacy_account_package_db(tmp_path):
    db_path = tmp_path / "legacy_account_package.db"
    _legacy_migration_schema(db_path)

    cfg = Config(str(BACKEND / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND / "alembic"))
    url = f"sqlite:///{db_path.as_posix()}"
    cfg.set_main_option("sqlalchemy.url", url)
    cfg.set_main_option("alembic.url_override", url)
    command.upgrade(cfg, "head")

    engine = sa.create_engine(url)
    try:
        with engine.connect() as conn:
            version = conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar()
            # 从迁移脚本读取当前 head，避免每次新增迁移都要手工改这条断言。
            assert version == ScriptDirectory.from_config(cfg).get_current_head()
            for table in ACCOUNT_TABLES:
                assert "sync_version" in _columns(conn, table), table
            assert conn.execute(
                sa.text("SELECT sync_version FROM account_package_exports WHERE package_id='pkg-legacy'")
            ).scalar() == 1

        session = sessionmaker(bind=engine)()
        try:
            from app.api.v1 import account_package as api_mod
            from app.services.account_package_service import AccountPackageService

            svc = AccountPackageService(session)
            assert [row.package_id for row in svc.list_exports(None)] == ["pkg-legacy"]
            assert [row.package_id for row in svc.list_receipts()] == ["pkg-legacy"]
            svc.check_attempt_allowed("export:1")  # 实现查询 account_package_attempts.sync_version

            admin = SimpleNamespace(
                id=1, username="root", role="super_admin", is_superuser=True, organization_id=None
            )
            listed = api_mod.list_account_packages(limit=10, current_user=admin, db=session)
            assert listed["data"]["total"] == 1
            receipts = api_mod.list_account_package_receipts(
                limit=10, offset=0, _current_user=admin, db=session
            )
            assert receipts["data"]["total"] == 1
        finally:
            session.close()
    finally:
        engine.dispose()


def test_http_endpoints_no_longer_return_503_after_legacy_upgrade(tmp_path):
    """截图同款链路：旧库升级后 GET /account-packages 与 /receipts 均 200 返回数据。"""
    from fastapi.testclient import TestClient

    from app.core.database import get_db
    from app.core.security import get_current_user
    from app.main import app

    db_path = tmp_path / "legacy_http.db"
    _legacy_migration_schema(db_path)
    cfg = Config(str(BACKEND / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND / "alembic"))
    url = f"sqlite:///{db_path.as_posix()}"
    cfg.set_main_option("sqlalchemy.url", url)
    cfg.set_main_option("alembic.url_override", url)
    command.upgrade(cfg, "head")

    engine = sa.create_engine(url)
    session = sessionmaker(bind=engine)()
    admin = SimpleNamespace(
        id=1, username="root", role="super_admin", is_superuser=True, organization_id=None
    )
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: admin
    try:
        client = TestClient(app, raise_server_exceptions=False)
        r1 = client.get("/api/v1/account-packages")
        assert r1.status_code == 200, r1.text
        assert r1.json()["data"]["total"] == 1
        r2 = client.get("/api/v1/account-packages/receipts")
        assert r2.status_code == 200, r2.text
        assert r2.json()["data"]["total"] == 1
    finally:
        app.dependency_overrides.clear()
        session.close()
        engine.dispose()
