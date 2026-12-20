"""
权限管理 API 路由
"""

from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func as sa_func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.response import success_response
from app.core.security import get_current_user, require_admin
from app.core.permission_utils import is_superuser
from app.models.rbac import RbacRole, RolePermission, UserRole
from app.models.user import User
from app.core.transaction import TransactionManager, safe_commit
from app.services.rbac_service import Permission, rbac_service
from app.utils.audit_logger import AuditAction, AuditLevel, AuditLogger
from app.utils.pagination import clamp_offset_limit

router = APIRouter(prefix="/rbac", tags=["权限管理"])

logger = __import__("logging").getLogger(__name__)

#: users.role 的四个系统角色值（core.constants.PRACTICAL_ROLES 同口径）。
#: RBAC 自建角色不得占用这些名称/编码，否则「角色名」与账号角色语义混淆。
_RESERVED_ROLE_VALUES = frozenset({"super_admin", "admin", "user", "viewer"})


def _require_superuser(current_user) -> None:
    """角色定义属全局配置，仅超级管理员可增删改。"""
    if not is_superuser(current_user):
        raise HTTPException(status_code=403, detail="仅超级管理员可管理角色定义")


def _ensure_target_user_in_org(db: Session, current_user, target_user_id) -> None:
    """非超管授权/撤销权限前，校验目标用户存在且与操作者同组织（fail-closed）。"""
    if is_superuser(current_user):
        return
    org_id = getattr(current_user, "organization_id", None)
    target = db.query(User).filter(User.id == target_user_id).first() if org_id is not None else None
    target_org = getattr(target, "organization_id", None) if target is not None else None
    if org_id is None or target is None or target_org is None or target_org != org_id:
        raise HTTPException(status_code=403, detail="无权操作其他组织的用户")


def _assert_role_not_reserved(name=None, code=None, current_name=None, current_code=None) -> None:
    """拒绝创建/重命名占用系统角色名或编码的自建角色（400）。

    ``current_*`` 用于更新场景：系统角色自身的名称/编码保持不变时允许更新
    其它字段（描述、权限等），只有真正改名/改码为保留值才拒绝。
    """
    for field, value, current in (
        ("名称", name, current_name),
        ("编码", code, current_code),
    ):
        normalized = str(value or "").strip().lower()
        if normalized in _RESERVED_ROLE_VALUES and normalized != str(current or "").strip().lower():
            raise HTTPException(
                status_code=400,
                detail=(
                    f"角色{field} '{value}' 与系统内置角色冲突（保留值: "
                    f"{', '.join(sorted(_RESERVED_ROLE_VALUES))}），请使用其他{field}"
                ),
            )


def _audit_permission_change(
    action: AuditAction,
    current_user,
    details: dict,
    level: AuditLevel = AuditLevel.INFO,
) -> None:
    """权限/角色变更审计（2026-10-29 审计补口）。

    背景：本文件 8 个写路由此前 AuditLogger 出现 0 次 —— 军审口径下
    「谁把哪个权限给了谁/撤了谁」完全不可追溯，而权限变更恰恰是最高危操作。

    约定：
    - details 只放可 JSON 序列化的标量（id/name/username/role/权限列表），
      绝不放 ORM 对象或 datetime（否则写 JSON 列时 TypeError，整条审计被静默丢弃）；
    - **审计失败不得阻断业务**，但必须落 error 日志（不允许无声失败）。
    """
    try:
        AuditLogger.log(
            action=action,
            username=getattr(current_user, "username", None),
            resource_type="rbac",
            details=details,
            level=level,
        )
    except Exception:
        logger.exception("RBAC 审计写入失败 action=%s details=%s", action, details)


# ==================== 数据模型 ====================


class RoleCreate(BaseModel):
    name: str
    # 角色编码：后端权威字段。前端此前用「名称大写」派生，改名即漂移；
    # 留空则后端按同一规则派生一次并落库（保证列表不再由前端造值）。
    code: Optional[str] = None
    description: str
    permissions: List[str]
    is_system: bool = False


class RoleUpdate(BaseModel):
    name: Optional[str] = None
    code: Optional[str] = None
    description: Optional[str] = None
    permissions: Optional[List[str]] = None
    is_active: Optional[bool] = None


class RoleResponse(BaseModel):
    id: str
    name: str
    description: str
    is_system: bool
    is_active: bool
    priority: int
    created_at: datetime
    updated_at: datetime


class PermissionGrant(BaseModel):
    user_id: int
    permissions: List[str]
    expires_at: Optional[datetime] = None


class RoleRevoke(BaseModel):
    user_id: int
    role_id: str


class RoleAssign(BaseModel):
    user_id: int
    role_id: str
    expires_at: Optional[datetime] = None


class PermissionCheckRequest(BaseModel):
    permission: str
    resource_type: Optional[str] = None
    resource_id: Optional[str] = None


class UserPermissionsResponse(BaseModel):
    user_id: str
    permissions: List[str]
    roles: List[dict]


# ==================== 权限检查 API ====================


@router.post("/check")
async def check_permission(
    request: PermissionCheckRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """检查用户权限"""
    current_user_id = str(current_user.id)
    has_permission = await rbac_service.check_permission(
        user_id=current_user_id,
        permission=request.permission,
        resource_type=request.resource_type,
        resource_id=request.resource_id,
        db=db,
    )
    try:
        safe_commit(db)
    except SQLAlchemyError:
        # 访问日志落库失败（磁盘满/锁超时等）不得影响权限判定响应
        logger.error("RBAC 权限检查访问日志落库失败", exc_info=True)

    return success_response(
        has_permission=has_permission,
        permission=request.permission,
        user_id=current_user_id,
    )


@router.get("/user/{user_id}/permissions")
async def get_user_permissions(
    user_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """获取用户所有权限（普通用户仅可查看自己的权限，管理员可查看任意用户）"""
    current_user_id = str(current_user.id)
    current_role = getattr(current_user, "role", "")
    if current_user_id != user_id and current_role not in ("admin", "super_admin"):
        raise HTTPException(status_code=403, detail="无权查看其他用户的权限")

    permissions = await rbac_service.get_user_permissions(user_id, db)
    roles = await rbac_service.get_user_roles(user_id, db)
    return UserPermissionsResponse(user_id=user_id, permissions=list(permissions), roles=roles)


@router.get("/user/{user_id}/roles")
async def get_user_roles(
    user_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """获取用户角色（普通用户仅可查看自己的角色，管理员可查看任意用户）"""
    current_user_id = str(current_user.id)
    current_role = getattr(current_user, "role", "")
    if current_user_id != user_id and current_role not in ("admin", "super_admin"):
        raise HTTPException(status_code=403, detail="无权查看其他用户的角色")

    roles = await rbac_service.get_user_roles(user_id, db)
    return success_response(data=roles, count=len(roles))


# ==================== 角色管理 API ====================


@router.post("/roles")
async def create_role(
    role_data: RoleCreate,
    db: Session = Depends(get_db),
    current_user=Depends(require_admin()),
):
    """创建角色（具有事务原子性）"""
    _require_superuser(current_user)
    _assert_role_not_reserved(name=role_data.name, code=role_data.code)
    with TransactionManager.transaction(db) as sess:
        role_id = await rbac_service.create_role(
            name=role_data.name,
            description=role_data.description,
            permissions=role_data.permissions,
            is_system=role_data.is_system,
            code=role_data.code,
            db=sess,
        )
    return success_response(
        role_id=role_id,
        message=f"角色 '{role_data.name}' 创建成功",
    )


@router.get("/roles")
async def list_roles(
    skip: int = 0,
    limit: int = 50,
    db: Session = Depends(get_db),
    current_user=Depends(require_admin()),
):
    """获取角色列表（分页）"""
    # 先查询总数
    total = db.query(sa_func.count(RbacRole.id)).scalar() or 0

    # 再查询分页数据
    # 钳制分页：limit=-1 在 SQLite 下等同不限量、skip 为负是非法偏移
    offset, lim = clamp_offset_limit(skip, limit)
    roles = (
        db.query(RbacRole).order_by(RbacRole.priority.asc(), RbacRole.created_at.desc()).offset(offset).limit(lim).all()
    )

    # 注意：此处不用 ok_list() —— 前端 Role.vue / PermissionAssignmentDrawer.vue
    # 以 res.data 直接读取角色数组，包成 {items,...} 会破坏数组语义。
    return success_response(data=[r.to_dict() for r in roles], total=total)


@router.get("/roles/{role_id}")
async def get_role(
    role_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(require_admin()),
):
    """获取角色详情"""
    role = db.query(RbacRole).filter(RbacRole.id == role_id).first()
    if not role:
        # R28-M17：统一错误信封。原实现返回裸 {"error": "角色不存在"} ——
        # 既非本仓信封 {code,message,success}，也与同文件其它两处 404
        # （update_role:230 / delete_role:266 的 HTTPException(detail=str)）不一致；
        # 前端 _extractServerMessage 只认 detail/message 字符串，裸 error 键会让
        # 兜底提示落空。改抛 HTTPException，与兄弟端点同形。
        raise HTTPException(status_code=404, detail="角色不存在")

    perms = db.query(RolePermission.permission).filter(RolePermission.role_id == role_id).all()

    data = role.to_dict()
    data["permissions"] = [p[0] for p in perms]
    return success_response(data=data)


@router.put("/roles/{role_id}")
async def update_role(
    role_id: str,
    role_data: RoleUpdate,
    db: Session = Depends(get_db),
    current_user=Depends(require_admin()),
):
    """更新角色（具有事务原子性）"""
    _require_superuser(current_user)
    with TransactionManager.transaction(db) as sess:
        role = sess.query(RbacRole).filter(RbacRole.id == role_id).first()
        if not role:
            raise HTTPException(status_code=404, detail="角色不存在")
        # 系统内置角色允许改描述（既有产品行为），但权限矩阵与启停状态是
        # 角色默认值的事实源：任何 admin 改写会静默影响所有引用该角色的账号。
        if getattr(role, "is_system", False) is True:
            if role_data.permissions is not None:
                raise HTTPException(status_code=400, detail="系统内置角色的权限不可修改")
            if role_data.is_active is False:
                raise HTTPException(status_code=400, detail="系统内置角色不可停用")
        # 兼容测试桩与历史数据：旧角色可能没有 code 列值（SQLAlchemy 模型允许 NULL）。
        _assert_role_not_reserved(
            name=role_data.name,
            code=role_data.code,
            current_name=getattr(role, "name", ""),
            current_code=getattr(role, "code", None),
        )

        # 更新基本字段
        if role_data.name is not None:
            role.name = role_data.name
        if role_data.code is not None:
            role.code = role_data.code
        if role_data.description is not None:
            role.description = role_data.description
        if role_data.is_active is not None:
            role.is_active = role_data.is_active

        # 更新权限列表（先删后增）
        if role_data.permissions is not None:
            sess.query(RolePermission).filter(RolePermission.role_id == role_id).delete(
                synchronize_session=False,
            )
            for perm in role_data.permissions:
                sess.add(RolePermission(role_id=role_id, permission=perm))

        sess.flush()
        sess.refresh(role)

    return success_response(message=f"角色 '{role.name}' 更新成功")


@router.delete("/roles/{role_id}")
async def delete_role(
    role_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(require_admin()),
):
    """删除角色（具有事务原子性，系统角色不可删除）"""
    _require_superuser(current_user)
    with TransactionManager.transaction(db) as sess:
        role = sess.query(RbacRole).filter(RbacRole.id == role_id).first()
        if not role:
            raise HTTPException(status_code=404, detail="角色不存在")
        if role.is_system:
            raise HTTPException(status_code=400, detail="系统内置角色不可删除")

        sess.delete(role)  # cascade 会自动删除关联的 UserRole 和 RolePermission

    return success_response(message=f"角色 '{role.name}' 已删除")


@router.get("/roles/{role_id}/users")
async def get_role_users(
    role_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(require_admin()),
):
    """获取角色关联的用户列表"""
    rows = (
        db.query(User.id, User.username, User.full_name, User.email, User.role, User.is_active)
        .join(UserRole, User.id == UserRole.user_id)
        .filter(UserRole.role_id == role_id)
        .all()
    )

    users = [
        {
            "id": r.id,
            "username": r.username,
            "full_name": r.full_name,
            # email 一并返回：角色关联用户弹窗有"邮箱"列，此前后端不返回该字段
            # → 前端列恒为空（前端还曾误取 real_name，后端从未提供过该字段）。
            "email": r.email,
            "role": r.role,
            "is_active": r.is_active,
        }
        for r in rows
    ]
    return success_response(data=users, total=len(users))


# ==================== 权限分配 API ====================


@router.post("/assign/role")
async def assign_role(
    assignment: RoleAssign,
    db: Session = Depends(get_db),
    current_user=Depends(require_admin()),
):
    """分配角色给用户（具有事务原子性）"""
    _ensure_target_user_in_org(db, current_user, assignment.user_id)
    with TransactionManager.transaction(db) as sess:
        result = await rbac_service.assign_role(
            user_id=str(assignment.user_id),
            role_id=assignment.role_id,
            granted_by=str(current_user.id),
            expires_at=assignment.expires_at.isoformat() if assignment.expires_at else None,
            db=sess,
        )

    if result["success"]:
        status = "已完成分配" if result["newly_granted"] else "角色已存在（无需操作）"
        _audit_permission_change(
            AuditAction.RBAC_ASSIGN_ROLE,
            current_user,
            {
                "target_user_id": str(assignment.user_id),
                "role_id": assignment.role_id,
                "newly_granted": bool(result["newly_granted"]),
                "expires_at": assignment.expires_at.isoformat() if assignment.expires_at else None,
            },
        )
        return success_response(
            newly_granted=result["newly_granted"],
            message=f"角色分配成功: 用户 {assignment.user_id} -> 角色 {assignment.role_id} — {status}",
        )
    raise HTTPException(status_code=400, detail="角色分配失败")


@router.delete("/revoke/role")
async def revoke_role(
    revoke: RoleRevoke,
    db: Session = Depends(get_db),
    current_user=Depends(require_admin()),
):
    """撤销用户角色（具有事务原子性）"""
    _ensure_target_user_in_org(db, current_user, revoke.user_id)
    with TransactionManager.transaction(db) as sess:
        success = await rbac_service.revoke_role(
            user_id=str(revoke.user_id), role_id=revoke.role_id, db=sess,
        )

    if success:
        _audit_permission_change(
            AuditAction.RBAC_REVOKE_ROLE,
            current_user,
            {"target_user_id": str(revoke.user_id), "role_id": revoke.role_id},
            level=AuditLevel.WARNING,
        )
        return success_response(
            message=f"角色撤销成功: 用户 {revoke.user_id} -> 角色 {revoke.role_id}",
        )
    raise HTTPException(status_code=400, detail="角色撤销失败")


@router.post("/grant/permission")
async def grant_permission(
    grant: PermissionGrant,
    db: Session = Depends(get_db),
    current_user=Depends(require_admin()),
):
    """直接授予用户权限（支持批量，具有事务原子性）"""
    _ensure_target_user_in_org(db, current_user, grant.user_id)
    with TransactionManager.transaction(db) as sess:
        result = await rbac_service.grant_permissions_batch(
            user_id=str(grant.user_id),
            permissions=grant.permissions,
            granted_by=str(current_user.id),
            expires_at=grant.expires_at.isoformat() if grant.expires_at else None,
            db=sess,
        )

    _audit_permission_change(
        AuditAction.RBAC_GRANT_PERMISSIONS,
        current_user,
        {
            "target_user_id": str(grant.user_id),
            "granted": list(result["granted"]),
            "skipped": list(result["skipped"]),
            "failed": list(result["failed"]),
        },
        level=AuditLevel.WARNING,
    )
    return success_response(
        granted=result["granted"],
        skipped=result["skipped"],
        failed=result["failed"],
        message=(
            f"权限授予完成: 新增 {len(result['granted'])}"
            + (f", 跳过(已存在) {len(result['skipped'])}" if result["skipped"] else "")
        ),
    )


@router.post("/revoke/permission")
async def revoke_permission(
    revoke: PermissionGrant,  # 复用 PermissionGrant 模型（user_id + permissions: List[str]）
    db: Session = Depends(get_db),
    current_user=Depends(require_admin()),
):
    """批量撤销用户权限（具有事务原子性）"""
    _ensure_target_user_in_org(db, current_user, revoke.user_id)
    with TransactionManager.transaction(db) as sess:
        revoked, failed = await rbac_service.revoke_permissions_batch(
            user_id=str(revoke.user_id),
            permissions=revoke.permissions,
            db=sess,
        )

    _audit_permission_change(
        AuditAction.RBAC_REVOKE_PERMISSIONS,
        current_user,
        {
            "target_user_id": str(revoke.user_id),
            "revoked": list(revoked),
            "failed": list(failed),
        },
        level=AuditLevel.WARNING,
    )
    return success_response(
        success=len(failed) == 0,
        revoked=revoked,
        failed=failed,
        message=f"权限撤销完成: 成功 {len(revoked)}, 失败 {len(failed)}",
    )


@router.post("/save-permissions")
async def save_permissions(
    grant: PermissionGrant,
    db: Session = Depends(get_db),
    current_user=Depends(require_admin()),
):
    """原子性保存用户权限——在单个事务内完成撤销 + 授予（具有事务原子性）"""
    _ensure_target_user_in_org(db, current_user, grant.user_id)
    with TransactionManager.transaction(db) as sess:
        result = await rbac_service.save_permissions(
            user_id=str(grant.user_id),
            permissions=grant.permissions,
            granted_by=str(current_user.id),
            expires_at=grant.expires_at.isoformat() if grant.expires_at else None,
            db=sess,
        )

    _audit_permission_change(
        AuditAction.RBAC_SAVE_PERMISSIONS,
        current_user,
        {
            "target_user_id": str(grant.user_id),
            "granted": list(result.get("granted") or []),
            "revoked": list(result.get("revoked") or []),
            "skipped": list(result.get("skipped") or []),
        },
        level=AuditLevel.WARNING,
    )
    return success_response(
        success=True,
        **result,
        message=(
            f"权限保存完成: 授予 {len(result['granted'])}"
            + (f", 撤销 {len(result['revoked'])}" if result["revoked"] else "")
            + (f", 跳过(已存在) {len(result['skipped'])}" if result["skipped"] else "")
        ),
    )


# ==================== 权限列表 API ====================


@router.get("/permissions")
async def list_permissions(current_user=Depends(get_current_user)):
    """获取所有可用权限列表"""
    permissions = [
        {
            "code": perm.value,
            "name": perm.name,
            "category": perm.value.split(":")[0] if ":" in perm.value else "other",
            "description": perm.value.replace("_", " ").replace(":", " - "),
        }
        for perm in Permission
    ]

    # 按类别分组
    categories: dict = {}
    for perm in permissions:
        category = perm["category"]
        if category not in categories:
            categories[category] = []
        categories[category].append(perm)

    return success_response(
        data=permissions,
        categories=categories,
        total=len(permissions),
    )
