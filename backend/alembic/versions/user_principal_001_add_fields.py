"""add principal_type/unit_id to users (B4 new principals)

Revision ID: user_principal_001
Revises: audit_v2_001

- ``users.principal_type``：新主体类型（center_admin / unit_admin / filler）；NULL = 旧账号
- ``users.unit_id``：新主体所属单位 ID；旧账号为空
- 只加可空列 + 索引，不改/不删既有账号数据，旧账号行为保持不变。
- 全部按存在性守卫：001_baseline 的 create_all 可能已按当前模型建出新列。
"""
from alembic import op
import sqlalchemy as sa


revision = "user_principal_001"
down_revision = "audit_v2_001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table("users"):
        return
    cols = {c["name"] for c in insp.get_columns("users")}
    if "principal_type" not in cols:
        op.add_column("users", sa.Column("principal_type", sa.String(32), nullable=True))
    if "unit_id" not in cols:
        op.add_column("users", sa.Column("unit_id", sa.Integer(), nullable=True))
    indexes = {i["name"] for i in insp.get_indexes("users")}
    if "ix_users_principal_type" not in indexes:
        op.create_index("ix_users_principal_type", "users", ["principal_type"])
    if "ix_users_unit_id" not in indexes:
        op.create_index("ix_users_unit_id", "users", ["unit_id"])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table("users"):
        return
    cols = {c["name"] for c in insp.get_columns("users")}
    indexes = {i["name"] for i in insp.get_indexes("users")}
    if "ix_users_unit_id" in indexes:
        op.drop_index("ix_users_unit_id", table_name="users")
    if "ix_users_principal_type" in indexes:
        op.drop_index("ix_users_principal_type", table_name="users")
    if "unit_id" in cols:
        op.drop_column("users", "unit_id")
    if "principal_type" in cols:
        op.drop_column("users", "principal_type")
