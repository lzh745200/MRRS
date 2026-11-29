"""allow long-term account packages (account_package_exports.expires_at NULL)

Revision ID: account_package_long_term_001
Revises: role_normalize_001

v1.18.69：账号开通包有效期新增“长期”选项。长期包在清单/包头中不写
expires_at，导入端跳过过期检查；导出记录用 NULL 表示长期有效。
SQLite 通过 batch_alter_table 重建表完成可空变更。
"""

from alembic import op
import sqlalchemy as sa

revision = "account_package_long_term_001"
down_revision = "role_normalize_001"
branch_labels = None
depends_on = None


def _table_exists(bind, table: str) -> bool:
    return table in set(sa.inspect(bind).get_table_names())


def upgrade() -> None:
    bind = op.get_bind()
    if not _table_exists(bind, "account_package_exports"):
        return
    columns = {col["name"]: col for col in sa.inspect(bind).get_columns("account_package_exports")}
    current = columns.get("expires_at")
    if current is None or current.get("nullable"):
        return
    with op.batch_alter_table("account_package_exports") as batch:
        batch.alter_column(
            "expires_at",
            existing_type=sa.DateTime(timezone=True),
            nullable=True,
        )


def downgrade() -> None:
    bind = op.get_bind()
    if not _table_exists(bind, "account_package_exports"):
        return
    columns = {col["name"]: col for col in sa.inspect(bind).get_columns("account_package_exports")}
    current = columns.get("expires_at")
    if current is None or not current.get("nullable"):
        return
    # 回滚前把长期记录填成一个明确的历史时间，避免 NOT NULL 变更失败。
    op.execute(
        sa.text(
            "UPDATE account_package_exports "
            "SET expires_at = '1970-01-01 00:00:00' "
            "WHERE expires_at IS NULL"
        )
    )
    with op.batch_alter_table("account_package_exports") as batch:
        batch.alter_column(
            "expires_at",
            existing_type=sa.DateTime(timezone=True),
            nullable=False,
        )
