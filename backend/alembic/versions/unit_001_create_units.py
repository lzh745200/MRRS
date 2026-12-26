"""create units / unit_legacy_map / unit_grants tables (B4 flat units)

Revision ID: unit_001
Revises: user_principal_001

- ``units``：中心/基层扁平单位主档（unit_code 唯一不可变）
- ``unit_legacy_map``：旧组织 → 新单位映射（旧 organizations 不动）
- ``unit_grants``：单位 × 表单 三态授权（无继承布尔）
- 全部按存在性守卫：001_baseline 的 create_all 可能已按当前模型建出这些表。
"""
from alembic import op
import sqlalchemy as sa


revision = "unit_001"
down_revision = "user_principal_001"
branch_labels = None
depends_on = None


def _create_units(insp) -> None:
    if not insp.has_table("units"):
        op.create_table(
            "units",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("unit_code", sa.String(64), nullable=False),
            sa.Column("name", sa.String(200), nullable=False),
            sa.Column("unit_type", sa.String(16), nullable=False, server_default="grassroots"),
            sa.Column("parent_id", sa.Integer(), sa.ForeignKey("units.id"), nullable=True),
            sa.Column("status", sa.String(16), nullable=False, server_default="active"),
            sa.Column("legacy_organization_id", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
            sa.Column("sync_version", sa.BigInteger(), nullable=False, server_default=sa.text("1")),
        )
        op.create_index("ix_units_unit_code", "units", ["unit_code"], unique=True)
        op.create_index("ix_units_unit_type", "units", ["unit_type"])
        op.create_index("ix_units_parent_id", "units", ["parent_id"])
        op.create_index("ix_units_status", "units", ["status"])
        op.create_index("ix_units_legacy_organization_id", "units", ["legacy_organization_id"])


def _create_legacy_map(insp) -> None:
    if not insp.has_table("unit_legacy_map"):
        op.create_table(
            "unit_legacy_map",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("unit_id", sa.Integer(), sa.ForeignKey("units.id"), nullable=False),
            sa.Column("legacy_organization_id", sa.Integer(), nullable=False),
            sa.Column("legacy_org_name", sa.String(200), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
            sa.Column("sync_version", sa.BigInteger(), nullable=False, server_default=sa.text("1")),
        )
        op.create_index("ix_unit_legacy_map_unit_id", "unit_legacy_map", ["unit_id"])
        op.create_index(
            "ix_unit_legacy_map_legacy_organization_id",
            "unit_legacy_map",
            ["legacy_organization_id"],
            unique=True,
        )


def _create_grants(insp) -> None:
    if not insp.has_table("unit_grants"):
        op.create_table(
            "unit_grants",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("unit_id", sa.Integer(), sa.ForeignKey("units.id"), nullable=False),
            sa.Column("form_code", sa.String(64), nullable=False),
            sa.Column("grant_level", sa.String(16), nullable=False, server_default="none"),
            sa.Column("updated_by", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
            sa.Column("sync_version", sa.BigInteger(), nullable=False, server_default=sa.text("1")),
            sa.UniqueConstraint("unit_id", "form_code", name="uq_unit_grant_unit_form"),
        )
        op.create_index("ix_unit_grants_unit_id", "unit_grants", ["unit_id"])
        op.create_index("ix_unit_grants_form_code", "unit_grants", ["form_code"])


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    _create_units(insp)
    _create_legacy_map(insp)
    _create_grants(insp)


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    for table in ("unit_grants", "unit_legacy_map", "units"):
        if insp.has_table(table):
            op.drop_table(table)
