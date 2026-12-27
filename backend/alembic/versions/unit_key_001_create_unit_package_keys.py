"""create unit_package_keys table (P1 unit package signing key lifecycle)

Revision ID: unit_key_001
Revises: unit_001

- 新表 ``unit_package_keys``：单位级 Ed25519 签名公钥 + 生命周期
  （``status`` ∈ active|retired|revoked，``not_before`` / ``expires_at`` / ``revoked_at``）；
- 私钥不入库（只在本机 ``runtime_secrets.json``），本表只登记公钥与指纹；
- 存在性守卫：001_baseline 的 create_all 可能已按当前模型建出该表。
"""
from alembic import op
import sqlalchemy as sa


revision = "unit_key_001"
down_revision = "unit_001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if insp.has_table("unit_package_keys"):
        return
    op.create_table(
        "unit_package_keys",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("unit_id", sa.Integer(), sa.ForeignKey("units.id"), nullable=False),
        sa.Column("key_id", sa.String(64), nullable=False),
        sa.Column("algorithm", sa.String(16), nullable=False, server_default="ed25519"),
        sa.Column("public_key", sa.String(64), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.Column("not_before", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("sync_version", sa.BigInteger(), nullable=False, server_default=sa.text("1")),
    )
    op.create_index("ix_unit_package_keys_unit_id", "unit_package_keys", ["unit_id"])
    op.create_index("ix_unit_package_keys_key_id", "unit_package_keys", ["key_id"], unique=True)
    op.create_index("ix_unit_package_keys_fingerprint", "unit_package_keys", ["fingerprint"])
    op.create_index("ix_unit_package_keys_status", "unit_package_keys", ["status"])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if insp.has_table("unit_package_keys"):
        op.drop_table("unit_package_keys")
