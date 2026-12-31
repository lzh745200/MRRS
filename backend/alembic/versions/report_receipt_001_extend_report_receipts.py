"""extend report_receipts with signed receipt package metadata (P1 .rcpt closure)

Revision ID: report_receipt_001
Revises: report_package_001

- 为 ``report_receipts`` 追加回执包元数据列（``receipt_id`` / ``receipt_file_path`` /
  ``receipt_sha256`` / ``receipt_signer_key_id`` / ``receipt_signer_fingerprint`` /
  ``receipt_signed_at`` / ``center_code``），支撑中心签名导出 ``.rcpt`` 与基层验签导入；
- 只增列、不改既有列，不物理删除历史回执；存在性守卫兼容已按模型建表的库。
"""
from alembic import op
import sqlalchemy as sa


revision = "report_receipt_001"
down_revision = "report_package_001"
branch_labels = None
depends_on = None

_COLUMNS = (
    ("receipt_id", sa.Column("receipt_id", sa.String(64), nullable=True)),
    ("receipt_file_path", sa.Column("receipt_file_path", sa.String(1024), nullable=True)),
    ("receipt_sha256", sa.Column("receipt_sha256", sa.String(64), nullable=True)),
    ("receipt_signer_key_id", sa.Column("receipt_signer_key_id", sa.String(64), nullable=True)),
    (
        "receipt_signer_fingerprint",
        sa.Column("receipt_signer_fingerprint", sa.String(128), nullable=True),
    ),
    ("receipt_signed_at", sa.Column("receipt_signed_at", sa.DateTime(), nullable=True)),
    ("center_code", sa.Column("center_code", sa.String(64), nullable=True)),
)


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table("report_receipts"):
        return
    existing = {col["name"] for col in insp.get_columns("report_receipts")}
    for name, column in _COLUMNS:
        if name not in existing:
            op.add_column("report_receipts", column)
    indexes = {idx["name"] for idx in insp.get_indexes("report_receipts")}
    if "ix_report_receipts_receipt_id" not in indexes:
        op.create_index("ix_report_receipts_receipt_id", "report_receipts", ["receipt_id"])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table("report_receipts"):
        return
    existing = {col["name"] for col in insp.get_columns("report_receipts")}
    indexes = {idx["name"] for idx in insp.get_indexes("report_receipts")}
    if "ix_report_receipts_receipt_id" in indexes:
        op.drop_index("ix_report_receipts_receipt_id", table_name="report_receipts")
    names = [name for name, _column in _COLUMNS if name in existing]
    if names:
        with op.batch_alter_table("report_receipts") as batch:
            for name in names:
                batch.drop_column(name)
