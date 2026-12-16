"""add sync_version to account_package_receipts / account_package_attempts

Revision ID: account_package_sync_version_001
Revises: account_package_long_term_001

v1.19.5 回归修复：`TimestampMixin` 新增的 `sync_version` 列在模型上已存在，但这两张表
由早期迁移创建，缺少补列迁移 → 旧库升级后 `SELECT ... sync_version` 报
`no such column`（账号包签发记录/导入回执读取失败）。
本迁移幂等补列（已有列则跳过），并回填默认值 1。
"""

from alembic import op
import sqlalchemy as sa

revision = "account_package_sync_version_001"
down_revision = "account_package_long_term_001"
branch_labels = None
depends_on = None

_TABLES = ("account_package_receipts", "account_package_attempts")


def _table_exists(bind, table: str) -> bool:
    return table in set(sa.inspect(bind).get_table_names())


def upgrade() -> None:
    bind = op.get_bind()
    for table in _TABLES:
        if not _table_exists(bind, table):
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


def downgrade() -> None:
    bind = op.get_bind()
    for table in _TABLES:
        if not _table_exists(bind, table):
            continue
        columns = {col["name"] for col in sa.inspect(bind).get_columns(table)}
        if "sync_version" not in columns:
            continue
        with op.batch_alter_table(table) as batch_op:
            batch_op.drop_column("sync_version")
