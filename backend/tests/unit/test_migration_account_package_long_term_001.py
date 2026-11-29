"""账号包「长期有效」迁移回归（``account_package_long_term_001``）。

## 背景
v1.19.0 起账号包有效期可选「长期」：长期包不写 ``expires_at``，导出记录用 NULL 表示。
因此 ``account_package_exports.expires_at`` 必须从 NOT NULL 放宽为可空；否则老库升级后
写入长期包会直接 IntegrityError。

## 本文件锁定
1. 老库（NOT NULL）执行 upgrade 后列可空，且能插入 NULL；
2. upgrade 幂等（已是可空时再次执行不报错）；
3. downgrade 先把 NULL 填成 1970 再恢复 NOT NULL，不因存量长期记录失败；
4. downgrade 幂等（已是 NOT NULL 时再次执行不报错）；
5. 表不存在时不抛错（历史库未启用账号包）。
"""

from __future__ import annotations

import importlib.util
import pathlib

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

ROOT = pathlib.Path(__file__).resolve().parents[2]
MIGRATION_PATH = ROOT / "alembic" / "versions" / "account_package_long_term_001.py"
TABLE = "account_package_exports"


def load_migration():
    spec = importlib.util.spec_from_file_location("account_package_long_term_001", MIGRATION_PATH)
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


def _create_legacy_table(conn):
    conn.execute(
        sa.text(
            f'CREATE TABLE "{TABLE}" ('
            "id INTEGER PRIMARY KEY, "
            "package_id VARCHAR(64) NOT NULL, "
            "expires_at DATETIME NOT NULL"
            ")"
        )
    )
    conn.execute(
        sa.text(f'INSERT INTO "{TABLE}" (package_id, expires_at) VALUES (:pid, :exp)'),
        {"pid": "p-old", "exp": "2026-12-31 00:00:00"},
    )


def _run(mod, conn, fn: str):
    ctx = MigrationContext.configure(conn)
    with Operations.context(ctx):
        getattr(mod, fn)()


def _notnull(conn) -> int:
    cols = conn.execute(sa.text(f'PRAGMA table_info("{TABLE}")')).fetchall()
    return {row[1]: row[3] for row in cols}["expires_at"]


def test_upgrade_relaxes_not_null_and_keeps_rows(bind):
    mod = load_migration()
    _create_legacy_table(bind)
    assert _notnull(bind) == 1

    _run(mod, bind, "upgrade")
    assert _notnull(bind) == 0
    # 历史行仍在
    assert bind.execute(sa.text(f'SELECT COUNT(*) FROM "{TABLE}"')).scalar() == 1
    # 长期包写入 NULL 不再被拒
    bind.execute(
        sa.text(f'INSERT INTO "{TABLE}" (package_id, expires_at) VALUES (:pid, NULL)'),
        {"pid": "p-long"},
    )
    assert bind.execute(
        sa.text(f'SELECT expires_at FROM "{TABLE}" WHERE package_id = :pid'), {"pid": "p-long"}
    ).scalar() is None


def test_upgrade_is_idempotent(bind):
    mod = load_migration()
    _create_legacy_table(bind)
    _run(mod, bind, "upgrade")
    _run(mod, bind, "upgrade")
    assert _notnull(bind) == 0


def test_downgrade_backfills_null_and_restores_not_null(bind):
    mod = load_migration()
    _create_legacy_table(bind)
    _run(mod, bind, "upgrade")
    bind.execute(
        sa.text(f'INSERT INTO "{TABLE}" (package_id, expires_at) VALUES (:pid, NULL)'),
        {"pid": "p-long"},
    )

    _run(mod, bind, "downgrade")
    assert _notnull(bind) == 1
    filled = bind.execute(
        sa.text(f'SELECT expires_at FROM "{TABLE}" WHERE package_id = :pid'), {"pid": "p-long"}
    ).scalar()
    assert str(filled).startswith("1970-01-01")


def test_downgrade_is_idempotent(bind):
    mod = load_migration()
    _create_legacy_table(bind)
    _run(mod, bind, "downgrade")
    assert _notnull(bind) == 1


def test_absent_table_is_skipped(bind):
    mod = load_migration()
    _run(mod, bind, "upgrade")
    _run(mod, bind, "downgrade")
    assert TABLE not in sa.inspect(bind).get_table_names()
