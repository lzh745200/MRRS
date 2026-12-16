"""backfill sync_version for every model table that declares it

Revision ID: account_package_sync_version_002
Revises: account_package_sync_version_001

## 背景（v1.19.5 现场故障根因）

`TimestampMixin` 给模型声明了 `sync_version`（增量同步版本号），但历史迁移
（`account_package_001`、`account_package_attempts_001`、`8f7ef51ff62e` 等）建表时
没有该列；而 `ENABLE_AUTO_MIGRATION` 默认关闭后，启动不再自动补列 → 升级上来的旧库
在 ORM 查询时整表报 `no such column: <table>.sync_version`：

* `GET /api/v1/account-packages` → `account_package_exports.sync_version`
* `GET /api/v1/account-packages/receipts` → `account_package_receipts.sync_version`
* 账号包导出前置限流/锁定查询 → `account_package_attempts.sync_version`
* 其它经迁移建表且同属 `TimestampMixin` 的旧表同样风险（如 `village_attachments`）。

前序 `account_package_sync_version_001` 只补了 receipts/attempts 两表，漏了
`account_package_exports` 且未覆盖其它可能缺失的表。本迁移以**当前模型元数据**为准，
对所有声明了 `sync_version` 且实际存在但缺列的表幂等补列（BIGINT NOT NULL DEFAULT 1），
存量行自动回填 1；表或列已存在则跳过，可在任意旧库安全重放。

## downgrade

sync_version 是模型正常列（并非本迁移独有的临时结构），回退时若删除会破坏模型与数据
语义；因此 downgrade 有意设计为 no-op。
"""

from __future__ import annotations

import logging

import sqlalchemy as sa
from alembic import op

revision = "account_package_sync_version_002"
down_revision = "account_package_sync_version_001"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration.account_package_sync_version_002")


def model_sync_version_tables() -> list[str]:
    """返回当前 ORM 元数据中所有声明了 `sync_version` 的表名（排序去重）。

    必须触发 `app.models` 的全部懒加载，否则未 import 的模型表不会出现在 metadata。
    """
    import app.models as models_pkg
    from app.models.base import Base

    for _name in list(getattr(models_pkg, "__all__", [])):
        getattr(models_pkg, _name)
    return sorted(
        table.name for table in Base.metadata.tables.values() if "sync_version" in table.c
    )


def _existing_tables(bind) -> set[str]:
    return set(sa.inspect(bind).get_table_names())


def upgrade() -> None:
    bind = op.get_bind()
    existing = _existing_tables(bind)
    added: list[str] = []
    for table in model_sync_version_tables():
        if table not in existing:
            continue
        columns = {col["name"] for col in sa.inspect(bind).get_columns(table)}
        if "sync_version" in columns:
            continue
        op.add_column(
            table,
            sa.Column(
                "sync_version",
                sa.BigInteger(),
                nullable=False,
                server_default=sa.text("1"),
                comment="同步版本号（增量同步依据）",
            ),
        )
        added.append(table)
    if added:
        logger.info("sync_version 补列完成（%d 张表）: %s", len(added), ", ".join(added))
    else:
        logger.info("sync_version 补列：所有存在的模型表均已具备该列，无需变更")


def downgrade() -> None:
    """No-op：sync_version 是 ORM 正常列，回退不应删除存量表上的该列。"""
    logger.info("account_package_sync_version_002 downgrade 为 no-op（保留 sync_version 列）")
