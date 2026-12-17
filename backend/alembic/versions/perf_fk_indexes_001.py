"""performance: add indexes for uncovered foreign-key columns (2026-12-17)

Revision ID: perf_fk_indexes_001
Revises: account_package_sync_version_002

背景：外键索引门禁（scripts/check_fk_indexes.py）实测 44 个外键列无索引，
按这些列过滤/关联/级联删除走全表扫描。模型侧已为同名列声明 index=True，
本迁移为存量库补建同名索引（幂等：表不存在或索引已存在时跳过）。
"""

from alembic import op
import sqlalchemy as sa

revision = "perf_fk_indexes_001"
down_revision = "account_package_sync_version_002"
branch_labels = None
depends_on = None

_INDEXES = (
    ("ix_approval_records_transfer_to_id", "approval_records", "transfer_to_id"),
    ("ix_approval_workflows_created_by", "approval_workflows", "created_by"),
    ("ix_data_conflicts_sync_log_id", "data_conflicts", "sync_log_id"),
    ("ix_data_packages_created_by", "data_packages", "created_by"),
    ("ix_data_packages_imported_by", "data_packages", "imported_by"),
    ("ix_data_reports_created_by", "data_reports", "created_by"),
    ("ix_data_reports_package_id", "data_reports", "package_id"),
    ("ix_data_reports_reviewed_by", "data_reports", "reviewed_by"),
    ("ix_data_reports_submitted_by", "data_reports", "submitted_by"),
    ("ix_data_sync_logs_user_id", "data_sync_logs", "user_id"),
    ("ix_donation_items_project_id", "donation_items", "project_id"),
    ("ix_donation_items_school_id", "donation_items", "school_id"),
    ("ix_donation_items_village_id", "donation_items", "village_id"),
    ("ix_effectiveness_evaluations_evaluated_by", "effectiveness_evaluations", "evaluated_by"),
    ("ix_fund_allocation_orders_target_organization_id", "fund_allocation_orders", "target_organization_id"),
    ("ix_fund_budgets_created_by", "fund_budgets", "created_by"),
    ("ix_fund_budgets_organization_id", "fund_budgets", "organization_id"),
    ("ix_fund_contract_payments_task_id", "fund_contract_payments", "task_id"),
    ("ix_fund_field_changes_changed_by", "fund_field_changes", "changed_by"),
    ("ix_fund_operation_logs_operator_id", "fund_operation_logs", "operator_id"),
    ("ix_fund_status_history_operator_id", "fund_status_history", "operator_id"),
    ("ix_fund_transactions_budget_id", "fund_transactions", "budget_id"),
    ("ix_fund_transactions_created_by", "fund_transactions", "created_by"),
    ("ix_funds_school_id", "funds", "school_id"),
    ("ix_machine_codes_created_by", "machine_codes", "created_by"),
    ("ix_package_versions_created_by", "package_versions", "created_by"),
    ("ix_pairing_records_school_id", "pairing_records", "school_id"),
    ("ix_pairing_records_subject_user_id", "pairing_records", "subject_user_id"),
    ("ix_pairing_records_village_id", "pairing_records", "village_id"),
    ("ix_permission_packs_created_by", "permission_packs", "created_by"),
    ("ix_photo_archives_project_id", "photo_archives", "project_id"),
    ("ix_photo_archives_school_id", "photo_archives", "school_id"),
    ("ix_project_change_logs_operator_id", "project_change_logs", "operator_id"),
    ("ix_project_files_uploaded_by", "project_files", "uploaded_by"),
    ("ix_project_fund_phases_fund_id", "project_fund_phases", "fund_id"),
    ("ix_rbac_user_roles_role_id", "rbac_user_roles", "role_id"),
    ("ix_report_templates_created_by", "report_templates", "created_by"),
    ("ix_rural_works_created_by", "rural_works", "created_by"),
    ("ix_rural_works_updated_by", "rural_works", "updated_by"),
    ("ix_security_events_resolved_by", "security_events", "resolved_by"),
    ("ix_security_events_user_id", "security_events", "user_id"),
    ("ix_users_permission_pack_id", "users", "permission_pack_id"),
    ("ix_visit_records_household_id", "visit_records", "household_id"),
    ("ix_work_logs_school_id", "work_logs", "school_id"),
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
