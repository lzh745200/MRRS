# flake8: noqa
"""数据库模型模块 — 按需懒加载。

设计原则：除了 Base 系列基类，所有模型均通过 __getattr__ 按需导入。
这避免了 300+ 行的全量导入，将启动时间从 ~60s 降至 ~5s。

所有应用代码应使用 `from app.models.xxx import Y` 直接导入具体模型。
需要 `from app.models import X` 时，__getattr__ 自动懒加载。
Alembic env.py 通过访问模型类触发懒加载以完成 auto-migration 检测。
"""
from .base import Base, BaseModel, TimestampMixin, SoftDeleteMixin, VersionMixin

_MODULE_MAP = {
    "Base": ".base", "BaseModel": ".base", "TimestampMixin": ".base",
    "SoftDeleteMixin": ".base", "VersionMixin": ".base",
    "User": ".user",
    "BasicRole": ".role", "RbacRole": ".rbac", "UserRole": ".rbac",
    "RolePermission": ".rbac", "UserPermission": ".rbac",
    "ResourceAccessControl": ".rbac", "AccessLog": ".rbac",
    "Organization": ".organization",
    "SupportedVillage": ".supported_village", "VillagePopulation": ".supported_village",
    "VillageIncome": ".supported_village", "ForceInvestment": ".supported_village",
    "IndustrySupport": ".supported_village", "InfrastructureImprovement": ".supported_village",
    "PartyBuildingSupport": ".supported_village", "MedicalSupport": ".supported_village",
    "ConsumptionSupport": ".supported_village", "EmploymentSupport": ".supported_village",
    "EducationSupport": ".supported_village", "SupportFunding": ".supported_village",
    "ReportSubscription": ".supported_village", "VillageAttachment": ".supported_village",
    "VillageCommitteeInfo": ".supported_village", "VillageCommitteeMember": ".supported_village",
    "TeaPlantation": ".industry", "CactusFruitPlot": ".industry",
    "Region": ".region",
    "Project": ".project", "ProjectTask": ".project", "ProjectFile": ".project",
    "ProjectMilestone": ".project_milestone", "ProjectChangeLog": ".project_milestone",
    "Fund": ".fund", "FundAttachment": ".fund",
    "FundBudget": ".fund_budget", "FundTransaction": ".fund_budget",
    "ProjectFundPhase": ".fund_lifecycle", "BudgetBaseline": ".fund_lifecycle",
    "BudgetVersion": ".fund_lifecycle", "FundTransferVoucher": ".fund_lifecycle",
    "FundContract": ".fund_lifecycle", "FundContractPayment": ".fund_lifecycle",
    "FundAnomaly": ".fund_lifecycle", "FundSettlement": ".fund_lifecycle",
    "FundAllocationOrder": ".fund_allocation_order", "AllocationOrderItem": ".fund_allocation_order",
    "FundAssetVerification": ".fund_asset_verification",
    "FundStatusHistory": ".fund_history", "FundFieldChange": ".fund_history",
    "FundOperationLog": ".fund_history",
    "Policy": ".policy", "PolicyCategory": ".policy", "PolicyFavorite": ".policy",
    "School": ".school", "SchoolSupport": ".school", "SchoolAttachment": ".school",
    "SchoolProject": ".school", "ScholarshipStudent": ".school",
    "RuralWork": ".rural_work",
    "Feedback": ".issue_tracking",
    "Todo": ".todo",
    "ApprovalWorkflow": ".approval", "ApprovalNode": ".approval",
    "ApprovalTask": ".approval", "ApprovalRecord": ".approval",
    "Message": ".message", "MessageTemplate": ".message_template",
    "NotificationPreference": ".notification_preference",
    "DataPackage": ".data_package",
    "PackageVersion": ".package_version", "DataReport": ".data_report",
    "ExportTask": ".export_task", "ImportHistory": ".import_history",
    "ImportExportHistory": ".import_export_history", "MachineCode": ".machine_code",
    "MachineRecoveryCode": ".machine_recovery_code",
    "AuditLog": ".audit", "AuditLogV2": ".audit_v2", "AuditChange": ".audit_change",
    "SecurityEvent": ".audit", "LoginAttempt": ".audit",
    "APIAccessLog": ".audit", "DataExportLog": ".audit",
    "SystemMonitor": ".system_monitor",
    "AnnualIndustry": ".annual_industry",
    "AnnualInfrastructure": ".annual_infrastructure", "AnnualPopulation": ".annual_population",
    "ValidationRule": ".validation_rule",
    "ReportTemplate": ".report_template",
    "WorkLog": ".work_log", "DashboardActivity": ".dashboard",
    "HiddenDashboardActivity": ".dashboard",
    "EffectivenessEvaluation": ".effectiveness",
    "DataSyncLog": ".data_sync", "DataConflict": ".data_sync",
    "SystemConfig": ".system_config", "SystemUpdateLog": ".system_config",
    "APIMetric": ".monitoring", "AlertHistory": ".monitoring", "AlertRule": ".monitoring",
    "TokenBlacklist": ".token_blacklist", "TwoFactorAuth": ".two_factor_auth",
    "UserOrganization": ".user_organization",
    "ErrorReport": ".error_report",
    "OrgModulePolicy": ".org_module_policy",
    # R33：单位授权矩阵（上级下发、下级只读执行）
    "OrgGrant": ".org_grant",
    "SubordinateInstance": ".subordinate_registry",
    "PermissionPack": ".permission_pack",
    "AccountPackageExport": ".account_package",
    "AccountPackageReceipt": ".account_package",
    "AccountPackageAttempt": ".account_package",
    "FileBlob": ".file_blob",
    "UserSession": ".user_session",
    "ReminderDisposition": ".reminder_disposition",
    "PairingRecord": ".pairing", "VisitRecord": ".pairing",
    "DonationItem": ".donation_item",
    # W22（v1.14.0）：一户一档 + 影像库 + 消费帮扶
    "Household": ".household", "HouseholdMember": ".household", "HouseholdRiskRecord": ".household",
    "PhotoArchive": ".media",
    "ConsumptionRecord": ".consumption",
    # W22（v1.14.0）：sentiment（舆情）模块已随需求移除，表由迁移 drop。
    # W18-P3-1（同批）：machine_code_permissions 亦未注册 —— 同属"新装缺表"。
    "MachineCodePermission": ".rbac",
    # B4：中心/基层扁平单位（新边界只读 units；旧 organizations 不动）
    "Unit": ".unit",
    "UnitLegacyMap": ".unit",
    "UnitGrant": ".unit",
    # P1：单位上报包签名密钥（公钥 + 生命周期；私钥只在本机密钥文件）
    "UnitPackageKey": ".unit_package_key",
    # P1：上报包/幂等回执新边界（旧 data_packages/data_reports 保留 legacy 映射）
    "ReportPackage": ".report_package",
    "ReportReceipt": ".report_package",
    # P1：per-admin 离线恢复密钥（本机生成、离线保管、一次性使用；仅存哈希）
    "AdminRecoveryKey": ".admin_recovery_key",
}

import sys as _sys
_current_module = _sys.modules[__name__]

def __getattr__(name):
    if name in _MODULE_MAP:
        import importlib as _il
        mod = _il.import_module(_MODULE_MAP[name], __name__)
        attr = getattr(mod, name)
        setattr(_current_module, name, attr)
        return attr
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

__all__ = list(_MODULE_MAP.keys())
