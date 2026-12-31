"""create admin_recovery_keys table (P1 per-admin offline recovery key)

Revision ID: admin_recovery_001
Revises: report_receipt_001

- 新表 ``admin_recovery_keys``：per-admin 离线恢复密钥记录（仅存哈希与提示，不存明文）；
- 一次性使用（``status`` active → used/revoked），同一账号生成新密钥时旧密钥置 revoked；
- 存在性守卫兼容 001_baseline 的 create_all 已建出该表的库。
"""
from alembic import op
import sqlalchemy as sa


revision = "admin_recovery_001"
down_revision = "report_receipt_001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if insp.has_table("admin_recovery_keys"):
        return
    op.create_table(
        "admin_recovery_keys",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("username", sa.String(64), nullable=False),
        sa.Column("key_hash", sa.String(128), nullable=False),
        sa.Column("key_hint", sa.String(16), nullable=False, server_default=""),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.Column("failed_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("used_at", sa.DateTime(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("sync_version", sa.BigInteger(), nullable=False, server_default=sa.text("1")),
    )
    op.create_index("ix_admin_recovery_keys_user_id", "admin_recovery_keys", ["user_id"])
    op.create_index("ix_admin_recovery_keys_username", "admin_recovery_keys", ["username"])
    op.create_index("ix_admin_recovery_keys_status", "admin_recovery_keys", ["status"])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if insp.has_table("admin_recovery_keys"):
        op.drop_table("admin_recovery_keys")
