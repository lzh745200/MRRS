"""create report_packages/report_receipts (P1 new boundary)

Revision ID: report_package_001
Revises: unit_key_001
"""

from alembic import op
import sqlalchemy as sa


revision = "report_package_001"
down_revision = "unit_key_001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table("report_packages"):
        op.create_table(
            "report_packages",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("package_id", sa.String(64), nullable=False),
            sa.Column("unit_id", sa.Integer(), sa.ForeignKey("units.id"), nullable=False),
            sa.Column("unit_code", sa.String(64), nullable=False),
            sa.Column("period", sa.String(16), nullable=False),
            sa.Column("seq", sa.Integer(), nullable=False),
            sa.Column("schema_version", sa.String(16), nullable=False, server_default="2.0"),
            sa.Column("package_type", sa.String(16), nullable=False, server_default="report"),
            sa.Column("file_path", sa.String(1024), nullable=False),
            sa.Column("file_size", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("sha256", sa.String(64), nullable=False),
            sa.Column("signature", sa.String(1024), nullable=False),
            sa.Column("signer_key_id", sa.String(64), nullable=False),
            sa.Column("record_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("manifest_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("base_package_id", sa.String(64), nullable=True),
            sa.Column("status", sa.String(16), nullable=False, server_default="received"),
            sa.Column("error_summary", sa.Text(), nullable=True),
            sa.Column("received_at", sa.DateTime(), nullable=True),
            sa.Column("received_by", sa.Integer(), nullable=True),
            sa.Column("validated_at", sa.DateTime(), nullable=True),
            sa.Column("committed_at", sa.DateTime(), nullable=True),
            sa.Column("committed_by", sa.Integer(), nullable=True),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.Column("revoked_by", sa.Integer(), nullable=True),
            sa.Column("legacy_package_id", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
            sa.Column("sync_version", sa.BigInteger(), nullable=False, server_default=sa.text("1")),
            sa.UniqueConstraint("unit_id", "period", "seq", name="uq_report_package_unit_period_seq"),
        )
        op.create_index("ix_report_packages_package_id", "report_packages", ["package_id"], unique=True)
        for col in ("unit_id", "unit_code", "period", "sha256", "signer_key_id", "status", "legacy_package_id"):
            op.create_index(f"ix_report_packages_{col}", "report_packages", [col])

    if not insp.has_table("report_receipts"):
        op.create_table(
            "report_receipts",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("package_id", sa.String(64), nullable=False),
            sa.Column("unit_id", sa.Integer(), sa.ForeignKey("units.id"), nullable=False),
            sa.Column("unit_code", sa.String(64), nullable=False),
            sa.Column("period", sa.String(16), nullable=False),
            sa.Column("seq", sa.Integer(), nullable=False),
            sa.Column("result", sa.String(16), nullable=False),
            sa.Column("message", sa.Text(), nullable=True),
            sa.Column("acknowledged_at", sa.DateTime(), nullable=True),
            sa.Column("acknowledged_by", sa.Integer(), nullable=True),
            sa.Column("legacy_report_id", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
            sa.Column("sync_version", sa.BigInteger(), nullable=False, server_default=sa.text("1")),
        )
        op.create_index("ix_report_receipts_package_id", "report_receipts", ["package_id"], unique=True)
        for col in ("unit_id", "unit_code", "period", "legacy_report_id"):
            op.create_index(f"ix_report_receipts_{col}", "report_receipts", [col])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if insp.has_table("report_receipts"):
        op.drop_table("report_receipts")
    if insp.has_table("report_packages"):
        op.drop_table("report_packages")
