"""账号包 sync_version 补列迁移回归（``account_package_sync_version_001``）。

## 背景
v1.19.5 线上老库升级后报错：``no such column: account_package_attempts.sync_version`` /
``account_package_receipts.sync_version``。根因是 ``TimestampMixin`` 新增了 ``sync_version``
列，而这两张表由早期迁移创建、没有补列迁移。

## 本文件锁定
1. 老库（无 sync_version）执行 upgrade 后两表都有该列，存量行回填为 1；
2. upgrade 幂等（已有列时再次执行不报错）；
3. downgrade 删除该列且可重复执行；
4. 表不存在时不抛错。
"""

from __future__ import annotations

import importlib.util
import pathlib

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

ROOT = pathlib.Path(__file__).resolve().parents[2]
MIGRATION_PATH = ROOT / "alembic" / "versions" / "account_package_sync_version_001.py"
TABLES = ("account_package_receipts", "account_package_attempts")


def load_migration():
    spec = importlib.util.spec_from_file_location("account_package_sync_version_001", MIGRATION_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def bind():
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        yield conn
    engine.dispose()


def _create_legacy_tables(conn):
    for table in TABLES:
        conn.execute(sa.text(f'CREATE TABLE "{table}" (id INTEGER PRIMARY KEY, subject_key VARCHAR(64))'))
        conn.execute(sa.text(f'INSERT INTO "{table}" (subject_key) VALUES (:k)'), {"k": "legacy"})


def _run(mod, conn, fn: str):
    ctx = MigrationContext.configure(conn)
    with Operations.context(ctx):
        getattr(mod, fn)()


def _columns(conn, table: str) -> set[str]:
    return {row[1] for row in conn.execute(sa.text(f'PRAGMA table_info("{table}")')).fetchall()}


def test_upgrade_adds_column_and_backfills_existing_rows(bind):
    _create_legacy_tables(bind)
    mod = load_migration()
    _run(mod, bind, "upgrade")

    for table in TABLES:
        assert "sync_version" in _columns(bind, table)
        row = bind.execute(
            sa.text(f'SELECT sync_version FROM "{table}" WHERE subject_key = :k'), {"k": "legacy"}
        ).scalar()
        value = row
        assert value == 1


def test_upgrade_is_idempotent(bind):
    _create_legacy_tables(bind)
    mod = load_migration()
    _run(mod, bind, "upgrade")
    _run(mod, bind, "upgrade")
    for table in TABLES:
        assert "sync_version" in _columns(bind, table)


def test_downgrade_drops_column_and_is_idempotent(bind):
    _create_legacy_tables(bind)
    mod = load_migration()
    _run(mod, bind, "upgrade")
    _run(mod, bind, "downgrade")
    _run(mod, bind, "downgrade")
    for table in TABLES:
        assert "sync_version" not in _columns(bind, table)


def test_missing_tables_are_skipped(bind):
    mod = load_migration()
    _run(mod, bind, "upgrade")
    _run(mod, bind, "downgrade")
    # 空库无表可补：迁移两端均不得凭空建表/抛错
    assert sa.inspect(bind).get_table_names() == []
