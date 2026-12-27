"""API dependencies."""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import Depends, Header, HTTPException, Query, Request

from app.core.database import get_db  # noqa: F401 — 统一从 database.py re-export
from app.core.security import get_current_user, verify_password
from app.core.permission_utils import check_permission, is_admin, is_superuser  # noqa: F401 — re-export
from app.core.constants import ADMIN_ROLES  # noqa: F401 — 单一来源：app.core.constants
from app.core.error_messages import HELP_ADMIN, four_part

logger = logging.getLogger(__name__)

# 别名,兼容新代码
get_current_active_user = get_current_user


def authenticated_user_id(current_user) -> int:
    """当前登录用户主键。

    服务层（审批/经费/权限）一律用 `int`，而 ORM legacy Column 让静态检查把
    `User.id` 看成 `int | None`。这里做一次 fail-closed 收窄：登录态用户必然已落库，
    真出现非法认证对象就在入口 401，而不是把 None 写进数据库。
    """
    user_id = getattr(current_user, "id", None)
    if not isinstance(user_id, int):
        raise HTTPException(status_code=401, detail="认证信息无效，请重新登录")
    return user_id


def authenticated_username(current_user) -> str:
    """当前登录用户名（服务层 `str` 形参的唯一出口，语义同 authenticated_user_id）。"""
    username = getattr(current_user, "username", None)
    if not isinstance(username, str) or not username:
        raise HTTPException(status_code=401, detail="认证信息无效，请重新登录")
    return username


# 管理角色列表（可执行创建/编辑/删除操作）—— 单一来源 app.core.constants.ADMIN_ROLES
# 注意：manager/approval_leader 是"管理级业务角色"，仅在 require_manager_role 等业务
# 入口经 normalize_role() 归一化后放行管理操作；is_admin()（系统管理层）不含它们。


def require_manager_role(current_user) -> None:
    """要求管理角色，否则返回 403。在 funds / fund_lifecycle 等模块共用。"""
    from app.core.constants import normalize_role

    # 归一化角色：历史角色值（manager/approval_leader）映射为 admin，
    # 保证存量用户的管理权限不因角色精简而降级
    role = normalize_role(getattr(current_user, "role", ""))
    if role not in ADMIN_ROLES and not is_superuser(current_user):
        raise HTTPException(
            status_code=403,
            detail=four_part(
                "没有这个操作的权限：当前账号不能执行该功能。",
                "联系本机管理员开通权限。",
                HELP_ADMIN,
            ),
        )


def require_policy_operator_role(current_user) -> None:
    """政策法规模块操作权限：放行全部已认证角色（admin/user/viewer 均可）。

    产品要求（2026-08-15）：普通用户的政策法规功能与管理员完全一致，
    增删改查全部可用；数据隔离由 filter_by_data_scope 保障。
    """
    # 已通过 get_current_user 认证即放行；显式保留函数便于未来收紧策略
    return None


# 经费管理可操作角色白名单（allowlist）：
# super_admin / admin / user 可完整操作经费流程；viewer 只读；其余角色一律拒绝。
_FUNDS_OPERATOR_ROLES = frozenset({"super_admin", "admin", "user"})


def require_funds_operator_role(current_user) -> None:
    """经费管理操作权限：放行 user 及以上角色（viewer 保持只读）。

    产品要求普通用户（user）可完整操作经费管理（申请/审批/拨付/结算全流程），
    viewer 仍为只读角色；数据隔离由 filter_by_data_scope / check_record_access 保障。

    安全约定（W15 深审 #36）：本函数原为 **denylist**（只拒绝 viewer），而
    normalize_role 对未知角色原样返回、对空值兜底为 user，于是拼写错误、
    脏数据、无角色账号全部被放行 → 等价于给任意非法角色发放经费全流程写权限。
    现改为 **allowlist**（fail-closed）：归一化后不在白名单内一律 403。
    """
    from app.core.constants import normalize_role

    # 显式 is_superuser 标记（历史账号 role 可能不是 super_admin）仍需放行
    if is_superuser(current_user):
        return None

    raw_role = getattr(current_user, "role", None)
    # 空角色没有任何授权基础：normalize_role 会把空值兜底成 user，
    # 沿用该兜底等于让"未分配角色"的账号获得写权限 → 这里直接 fail-closed。
    if not isinstance(raw_role, str) or not raw_role.strip():
        raise HTTPException(
            status_code=403,
            detail=four_part(
                "没有这个操作的权限：账号还没有分配有效角色。",
                "联系本机管理员为账号分配角色后再试。",
                HELP_ADMIN,
            ),
        )

    role = normalize_role(raw_role)
    if role == "viewer":
        raise HTTPException(
            status_code=403,
            detail=four_part(
                "没有这个操作的权限：只读角色只能查看经费数据。",
                "联系本机管理员开通录入权限。",
                HELP_ADMIN,
            ),
        )
    if role not in _FUNDS_OPERATOR_ROLES:
        raise HTTPException(
            status_code=403,
            detail=four_part(
                "没有这个操作的权限：当前角色不能操作经费数据。",
                "联系本机管理员开通权限。",
                HELP_ADMIN,
            ),
        )
    return None


def enforce_admin_include_deleted(
    include_deleted: bool = Query(False, description="是否包含已软删的记录（仅管理员可用）"),
    current_user=Depends(get_current_user),
) -> bool:
    """依赖项：非管理员传入 include_deleted=true 时降级为 False，管理员正常透传。

    本依赖统一收敛 4 个软删端点（supported-villages / schools / projects / funds）
    的 `include_deleted` 权限，避免每个端点重复编写 3 行内联判断，同时保证
    非管理员即使显式传入 `include_deleted=true` 也无法越权查看软删记录。

    参考：AGENTS.md → "软删除模式" 章节 → "include_deleted=true 显示全部（管理员）"。

    Returns:
        实际生效的 include_deleted 值（True=显示软删记录，False=隐藏）。
    """
    if include_deleted and not is_admin(current_user):
        # 静默降级：不抛 403 以免暴露参数存在，而是返回 False 让查询走默认过滤
        return False
    return include_deleted


def build_viewable_because(current_user, record) -> str | None:
    """生成软删记录可见性元数据。

    当管理员查看一条已软删的记录时，返回 "admin" 字符串，便于前端审计展示。
    其他情况（记录未删除、非管理员、无权限）返回 None。

    用法（详情端点）::

        data = record.to_dict()
        data["viewableBecause"] = build_viewable_because(current_user, record)
        return success_response(data=data)

    Args:
        current_user: 当前登录用户（FastAPI 依赖注入）。
        record: ORM 模型实例，需具有 ``is_active`` 属性。

    Returns:
        "admin" 或 None。
    """
    if record is None or current_user is None:
        return None
    is_deleted = not bool(getattr(record, "is_active", True))
    if not is_deleted:
        return None
    # 已软删记录：只有管理员才能看到详情（非管理员会被 _get_xxx_or_404 拦截）
    if is_admin(current_user):
        return "admin"
    return None


def verify_confirm_password_value(
    request: Request,
    confirm_password: str,
    current_user,
) -> None:
    """高风险操作二次确认（当前用户密码，走请求头避免落入访问日志）。

    测试环境默认跳过，生产默认开启；显式设置 ``CONFIRM_PASSWORD_ENFORCED``
    可覆盖。缺失密码返回 428，交由前端统一弹出确认框后重放请求。
    """
    from app.core.config import settings

    if not getattr(settings, "CONFIRM_PASSWORD_ENFORCED", True):
        return
    # 仓库测试统一使用 ENVIRONMENT=testing（见 tests/conftest.py）；同时兼容 test。
    if getattr(settings, "ENVIRONMENT", "") in ("test", "testing"):
        return
    if not confirm_password:
        raise HTTPException(status_code=428, detail="REAUTH_REQUIRED")
    path = getattr(getattr(request, "url", None), "path", "")
    key = f"confirm_pwd:{getattr(current_user, 'id', 'anon')}:{path}"
    from app.services.resource_limiter import check_rate_limit as _check_limit

    if not _check_limit(key=key, limit=5, window=60):
        raise HTTPException(status_code=429, detail="确认过于频繁，请稍后再试")
    if not verify_password(confirm_password, getattr(current_user, "hashed_password", "") or ""):
        raise HTTPException(status_code=400, detail="二次确认失败：密码不正确")


def require_confirm_password(
    request: Request,
    confirm_password: str = Header("", alias="X-Confirm-Password"),
    current_user=Depends(get_current_user),
) -> None:
    """FastAPI 依赖：高风险端点必须携带当前用户密码。"""
    verify_confirm_password_value(request, confirm_password, current_user)


def require_action(permission: str, *, module: Optional[str] = None):
    """动作权限守卫的薄包装（不新增权限实现）。

    行为由 `app/core/perm_modes.py` 统一决定：
    - ``off``：直接放行（零开销）
    - ``shadow``（默认）：解析有效权限，缺权限只记 WARNING，不拦截
    - ``enforce``（或模块在 ``PERM_ENFORCE_MODULES`` 灰度清单）：返回 403

    权限判定薄包装 `permission_utils.check_permission`（不新增实现，不触库）；
    超管（super_admin / is_superuser）始终豁免。
    """
    module_key = module or permission.partition(":")[0]

    async def dependency(request: Request, current_user=Depends(get_current_user)):
        from app.core import guard_metrics, perm_modes

        mode = perm_modes.action_mode_for(module_key)
        if mode == perm_modes.MODE_OFF:
            return current_user
        if is_superuser(current_user):
            # 超管豁免：只计数不逐条打日志（action 默认 shadow，正常请求量大）
            guard_metrics.record_request_decision(
                "action", mode, request, would_block=False, blocked=False,
                module=module_key, user=current_user, reason="superuser", log=False,
            )
            return current_user

        resource, _sep, action = permission.partition(":")
        try:
            allowed = check_permission(current_user, resource, action)
        except (TypeError, ValueError):
            # 脏数据/替身对象的 permissions 不可迭代：按无权限处理（shadow 仅记日志）
            allowed = False
        if allowed:
            guard_metrics.record_request_decision(
                "action", mode, request, would_block=False, blocked=False,
                module=module_key, user=current_user, log=False,
            )
            return current_user

        logger.warning(
            "动作守卫[%s] permission=%s user=%s module=%s denied",
            mode, permission, getattr(current_user, "username", "-"), module_key,
        )
        guard_metrics.record_request_decision(
            "action", mode, request, would_block=True,
            blocked=(mode == perm_modes.MODE_ENFORCE), module=module_key,
            user=current_user, reason="denied",
        )
        if mode == perm_modes.MODE_ENFORCE:
            raise HTTPException(status_code=403, detail=f"缺少权限: {permission}")
        return current_user

    dependency.__action_permission__ = permission  # type: ignore[attr-defined]
    dependency.__action_module__ = module_key  # type: ignore[attr-defined]
    return dependency
