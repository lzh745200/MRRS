"""create audit_logs_v2 table (append-only audit with hash chain)

Revision ID: audit_v2_001
Revises: org_code_backfill_001

- 新表 ``audit_logs_v2``：只追加、默认开链、保留 ≥3 年（清理白名单不含本表）；
- 数据库触发器禁止 UPDATE/DELETE（SQLite）；
- 旧 ``audit_logs`` 不动，首期按 legacy 只读保留一个发布周期。
"""
from alembic import op
import sqlalchemy as sa


revision = "audit_v2_001"
down_revision = "org_code_backfill_001"
branch_labels = None
depends_on = None


def _create_triggers() -> None:
    op.execute(
        "CREATE TRIGGER IF NOT EXISTS audit_logs_v2_no_update "
        "BEFORE UPDATE ON audit_logs_v2 BEGIN "
        "SELECT RAISE(ABORT, 'audit_logs_v2 is append-only'); END"
    )
    op.execute(
        "CREATE TRIGGER IF NOT EXISTS audit_logs_v2_no_delete "
        "BEFORE DELETE ON audit_logs_v2 BEGIN "
        "SELECT RAISE(ABORT, 'audit_logs_v2 is append-only'); END"
    )


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table("audit_logs_v2"):
        op.create_table(
            "audit_logs_v2",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.Integer(), nullable=True),
            sa.Column("username", sa.String(100), nullable=True),
            sa.Column("principal_type", sa.String(32), nullable=True),
            sa.Column("unit_code", sa.String(32), nullable=True),
            sa.Column("action", sa.String(64), nullable=False),
            sa.Column("resource_type", sa.String(100), nullable=True),
            sa.Column("resource_id", sa.String(100), nullable=True),
            sa.Column("details", sa.JSON(), nullable=True),
            sa.Column("status", sa.String(20), nullable=False, server_default="success"),
            sa.Column("level", sa.String(20), nullable=False, server_default="info"),
            sa.Column("ip_address", sa.String(45), nullable=True),
            sa.Column("user_agent", sa.Text(), nullable=True),
            sa.Column("trace_id", sa.String(100), nullable=True),
            sa.Column("prev_hash", sa.String(64), nullable=True),
            sa.Column("payload_hash", sa.String(64), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        )
        op.create_index("ix_audit_logs_v2_user_id", "audit_logs_v2", ["user_id"])
        op.create_index("ix_audit_logs_v2_action", "audit_logs_v2", ["action"])
        op.create_index("ix_audit_logs_v2_created_at", "audit_logs_v2", ["created_at"])
        op.create_index("ix_audit_logs_v2_username", "audit_logs_v2", ["username"])
        op.create_index("ix_audit_logs_v2_unit_code", "audit_logs_v2", ["unit_code"])
    # 链尾唯一（首条 prev_hash 为 NULL，用 COALESCE 归一到 '<root>'）：跨进程并发写同一前驱
    # 时后写者触发唯一冲突 → 应用层回滚重读链尾重试，避免链分叉。
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_audit_logs_v2_chain_prev "
        "ON audit_logs_v2 (COALESCE(prev_hash, '<root>'))"
    )
    _create_triggers()


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS audit_logs_v2_no_update")
    op.execute("DROP TRIGGER IF EXISTS audit_logs_v2_no_delete")
    op.execute("DROP INDEX IF EXISTS ux_audit_logs_v2_chain_prev")
    insp = sa.inspect(op.get_bind())
    if insp.has_table("audit_logs_v2"):
        op.drop_table("audit_logs_v2")
