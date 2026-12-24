"""
权限配置包 Pydantic Schema

用于离线多机协作场景：管理员导出权限配置为 ZIP 包，
在另一台电脑导入后完全还原权限分配。
"""

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field


# ══════════════════════════════════════════════════════════════
# 导出
# ══════════════════════════════════════════════════════════════

class PermissionPackageExportRequest(BaseModel):
    """导出权限配置包请求"""
    password: Optional[str] = Field(None, description="导出包加密密码（可选，为空则不加密）")
    description: Optional[str] = Field(None, description="导出说明")
    role_names: Optional[List[str]] = Field(
        None, description="选择性导出：仅包含这些角色（含其用户绑定）。为空/None 导出全部"
    )
    bind_machine_code: bool = Field(False, description="绑定本机机器码（导入时校验）")


class PermissionPackageManifest(BaseModel):
    """权限配置包清单"""
    version: str = Field("1.0", description="配置包版本号")
    export_time: str = Field(..., description="导出时间 ISO 8601")
    user_count: int = Field(0, description="包含的用户数")
    role_count: int = Field(0, description="包含的 RBAC 角色数")
    description: Optional[str] = Field(None, description="导出说明")
    checksum: Optional[str] = Field(None, description="SHA-256 校验和")
    content_checksum: Optional[str] = Field(None, description="数据段内容校验和")
    encryption: Optional[Dict[str, Any]] = Field(None, description="加密信息")
    security: Optional[Dict[str, Any]] = Field(None, description="签名信任分级与来源元数据")
    signature: Optional[str] = Field(None, description="manifest 的 Ed25519 签名")
    trust_level: Optional[Literal["standard", "trusted"]] = Field(None, description="声明的信任等级")


class PermissionPackageExportResult(BaseModel):
    """导出结果"""
    success: bool = True
    file_path: Optional[str] = None
    file_name: Optional[str] = None
    file_size: Optional[int] = None
    checksum: Optional[str] = None
    user_count: int = 0
    role_count: int = 0
    message: Optional[str] = None
    trust_level: Optional[Literal["standard", "trusted"]] = None
    package_id: Optional[str] = None
    signed: bool = False


# ══════════════════════════════════════════════════════════════
# 导入
# ══════════════════════════════════════════════════════════════

class PermissionPackagePreview(BaseModel):
    """导入预览数据"""
    version: str = ""
    export_time: Optional[str] = None
    integrity: Optional[str] = Field(None, description="完整性状态：verified / legacy_unverified")
    roles: List[Dict[str, Any]] = Field(default_factory=list, description="角色预览列表")
    role_count: int = 0
    user_role_count: int = 0
    user_permission_count: int = 0
    user_menu_count: int = 0
    user_legacy_count: int = 0
    warnings: List[str] = Field(default_factory=list, description="导入前警告")
    trust_level: Optional[Literal["standard", "trusted"]] = None
    package_id: Optional[str] = None
    trusted: bool = False
    signed: bool = False
    source_space_id: Optional[str] = None
    source_username: Optional[str] = None
    requires_merge: bool = False


class PermissionPackageImportResult(BaseModel):
    """导入验证结果"""
    success: bool = True
    package_id: Optional[str] = None
    preview: Optional[PermissionPackagePreview] = None
    integrity: Optional[str] = Field(None, description="完整性状态：verified / legacy_unverified")
    errors: List[str] = Field(default_factory=list)
    message: Optional[str] = None
    trust_level: Optional[Literal["standard", "trusted"]] = None
    trusted: bool = False
    signed: bool = False
    requires_merge: bool = False
    status_code: Optional[int] = None
    error_code: Optional[str] = None
    warnings: List[str] = Field(default_factory=list)
    # 服务端保存的文件名，供前端两步导入（import → confirm/{file_name}）使用
    saved_file_name: Optional[str] = None
    file_name: Optional[str] = None


class PermissionPackageConfirmRequest(BaseModel):
    """确认导入请求"""
    overwrite_existing: bool = Field(True, description="是否覆盖已有配置（mirror 模式）")
    # 取值必须是封闭集合：未知取值（"MERGE"/"mirror"/拼写错）此前被服务层当作
    # "非 merge"，静默走破坏性 mirror 清空路径（深审 LIVE）。非法值现在直接 422。
    mode: Optional[Literal["overwrite", "merge"]] = Field(
        None, description="导入模式：overwrite=完全替换（默认），merge=合并（保留目标机既有配置）"
    )
    password: Optional[str] = Field(
        None, description="加密权限配置包口令（确认导入时需重新提供）"
    )


class PermissionPackageConfirmResult(BaseModel):
    """确认导入结果"""
    success: bool = True
    roles_created: int = 0
    roles_updated: int = 0
    user_roles_assigned: int = 0
    user_permissions_assigned: int = 0
    user_roles_skipped: int = 0
    user_permissions_skipped: int = 0
    user_menus_updated: int = 0
    user_legacy_updated: int = 0
    legacy_privileges_skipped: int = 0
    errors: List[str] = Field(default_factory=list)
    message: Optional[str] = None
    trust_level: Optional[Literal["standard", "trusted"]] = None
    package_id: Optional[str] = None
    trusted: bool = False
    signed: bool = False
    source_space_id: Optional[str] = None
    source_username: Optional[str] = None
    warnings: List[str] = Field(default_factory=list)
    status_code: Optional[int] = None
    error_code: Optional[str] = None
