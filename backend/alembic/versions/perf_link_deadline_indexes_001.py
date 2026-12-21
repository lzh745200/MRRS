"""performance: add indexes for messages.link and todos.deadline (2026-12-20)

Revision ID: perf_link_deadline_indexes_001
Revises: perf_fk_indexes_001

背景：提醒/待办服务按 ``Message.link`` 去重与回查提醒、按 ``Todo.deadline``
过滤即将到期/已逾期待办，这两列此前无索引，数据量增长后走全表扫描。
模型侧已声明同名索引，本迁移为存量库补建（幂等：表不存在或索引已存在时跳过）。
"""

from alembic import op
import sqlalchemy as sa

revision = "perf_link_deadline_indexes_001"
down_revision = "perf_fk_indexes_001"
branch_labels = None
depends_on = None

_INDEXES = (
    ("ix_messages_link", "messages", "link"),
    ("ix_todos_deadline", "todos", "deadline"),
)


def _existing_indexes(inspector, table: str) -> set:
    try:
        return {idx["name"] for idx in inspector.get_indexes(table)}
    except Exception:  # 表不存在等场景交给调用方判断
        return set()


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    for name, table, column in _INDEXES:
        if table not in tables:
            continue
        if name in _existing_indexes(inspector, table):
            continue
        op.create_index(name, table, [column])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    for name, table, _column in _INDEXES:
        if table not in tables:
            continue
        if name in _existing_indexes(inspector, table):
            op.drop_index(name, table_name=table)
