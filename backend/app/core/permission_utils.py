"""权限工具模块

提供用户权限检查、管理员验证和组织关系查询。
"""

import inspect
import logging
from functools import wraps
from typing import Optional

from fastapi import HTTPException, status

from app.core.constants import ADMIN_ROLES

logger = logging.getLogger(__name__)


def is_superuser(user) -> bool:
    """检查用户是否为超级管理员

    Args:
        user: 用户对象

    Returns:
        bool: 是否为超级管理员
    """
    if user is None:
        return False

    # 检查 is_superuser 属性（仅当为 True 时直接返回）
    if hasattr(user, "is_superuser") and user.is_superuser:
        return True

    # 检查 role 属性
    if hasattr(user, "role"):
        return user.role == "super_admin"

    return False


def _authz_admin(user, error_message: str) -> None:
    """授权门面收口（延迟导入避免 permission_utils ↔ authorize 循环）。"""
    from app.core.authorize import authorize

    if not authorize(user, "admin", "system", legacy_allowed=is_admin(user)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=error_message,
        )


def _authz_superuser(user, error_message: str) -> None:
    from app.core.authorize import authorize

    if not authorize(user, "superuser", "system", legacy_allowed=is_superuser(user)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=error_message,
        )


def is_admin(user) -> bool:
    """检查用户是否为管理员（包括超级管理员）。

    这是全仓**唯一**的管理员判定入口（系统管理层：super_admin / admin）。
    全仓其它内联判权（menus / permission_packs / control_package / deps）均委托
    本函数，避免多份实现漂移。

    语义边界（安全基线，见 test_security_data_isolation::test_is_admin_role_matrix）：
    仅 ``super_admin`` / ``admin``（或其 ``is_superuser=True``）为管理员。
    历史角色 ``manager`` / ``approval_leader`` **不是**系统管理员——它们只是
    "管理级业务角色"（经 :func:`normalize_role` 在业务入口归一化后仍可执行管理
    操作，但不得获得管理员专属能力，如 ``include_deleted`` 查看软删记录、
    数据范围豁免等）。

    Args:
        user: 用户对象

    Returns:
        bool: 是否为管理员
    """
    if user is None:
        return False

    if is_superuser(user):
        return True

    if hasattr(user, "role"):
        return user.role in ADMIN_ROLES

    return False


# 哨兵：区分「无参调用（装饰器工厂）」与「显式传入 None（非法用户，须拒绝）」。
_UNSET = object()


def require_admin(func=_UNSET, *, error_message: str = "需要管理员权限"):
    """管理员权限验证 — 支持装饰器和直接调用两种模式。

    装饰器模式:
        @require_admin
        def admin_only_endpoint(current_user=Depends(get_current_user)):
            pass

    直接调用模式:
        require_admin(current_user)
        require_admin(current_user, error_message="仅管理员可执行")
    """
    # 无参调用 = 装饰器工厂（与显式传入 None 区分开）
    if func is _UNSET:
        def decorator(f):
            return require_admin(f, error_message=error_message)
        return decorator

    # 装饰器模式：参数是「待装饰的函数 / 方法 / 类」。
    # 判定必须用 inspect，**不可用 callable()**：测试与部分调用方传入的是 Mock /
    # MagicMock 用户对象，它们同样是**可调用**的；用 callable() 会把它们误判成
    # 待装饰函数并返回 wrapper，权限校验被静默跳过（fail-open）。
    if inspect.isfunction(func) or inspect.ismethod(func) or inspect.isclass(func):

        @wraps(func)
        async def wrapper(*args, **kwargs):
            # 从 kwargs 中查找 current_user
            current_user = kwargs.get("current_user")
            if current_user is None:
                # 尝试从 args 中查找（如果是位置参数）
                for arg in args:
                    if hasattr(arg, "role") or hasattr(arg, "is_superuser"):
                        current_user = arg
                        break

            if current_user is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="未提供用户认证信息",
                )

            _authz_admin(current_user, error_message)
            return await func(*args, **kwargs)

        return wrapper

    # 直接调用模式：参数是「用户对象」（含 None 等非法值）—— 一律 fail-closed。
    # 原实现以 isinstance(getattr(func, "role", None), str) 判定，使 role 为 None/枚举、
    # 或载荷缺 role 的用户对象落入装饰器分支并返回 wrapper，校验被静默跳过。
    _authz_admin(func, error_message)
    return None


def require_superuser(func=_UNSET, *, error_message: str = "仅超级管理员可执行此操作"):
    """超级管理员权限验证 — 支持装饰器和直接调用两种模式。

    与 :func:`require_admin` 的区别是**不把部门级 admin 视为放行**：只有
    ``is_superuser=True`` 或 ``role == "super_admin"`` 可以通过。

    适用场景（不可逆 / 全库范围 / 密钥材料）：
    - 全库备份下载、备份预览/校验、恢复（含上传恢复）、删除备份；
    - PII 主密钥导出/导入；
    - 关机 / 重启。

    历史缺陷（2026-10-31 审计，SEC-2）：这些端点的错误文案写的是"仅超级管理员"，
    实现却调用 ``require_admin``，于是任意部门级 admin 都能下载/恢复全库、导出
    PII 主密钥。文案与实现必须由本函数统一，不得再以 ``require_admin`` 顶替。

    用法与 :func:`require_admin` 完全一致（装饰器 / 直接调用），非法用户一律
    fail-closed（403，不返回 wrapper）。
    """
    if func is _UNSET:
        def decorator(f):
            return require_superuser(f, error_message=error_message)
        return decorator

    # 装饰器模式：仅有函数/方法/类才当作待装饰对象（同 require_admin 的说明）。
    if inspect.isfunction(func) or inspect.ismethod(func) or inspect.isclass(func):

        @wraps(func)
        async def wrapper(*args, **kwargs):
            current_user = kwargs.get("current_user")
            if current_user is None:
                for arg in args:
                    if hasattr(arg, "role") or hasattr(arg, "is_superuser"):
                        current_user = arg
                        break

            if current_user is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="未提供用户认证信息",
                )

            _authz_superuser(current_user, error_message)
            return await func(*args, **kwargs)

        return wrapper

    _authz_superuser(func, error_message)
    return None


def get_user_org_id(user) -> Optional[int]:
    """获取用户的组织ID

    Args:
        user: 用户对象

    Returns:
        Optional[int]: 组织ID，如果不存在则返回 None
    """
    if user is None:
        return None

    if hasattr(user, "organization_id") and user.organization_id is not None:
        return user.organization_id

    if hasattr(user, "org_id") and user.org_id is not None:
        return user.org_id

    return None


def get_org_with_fallback(
    user=None,
    *,
    current_user=None,
    requested_org_id=None,
    get_first_org_callback=None,
):
    """获取用户的组织ID，支持多种回退策略

    新式调用（关键字参数，返回 org_id:int）：
        org_id = get_org_with_fallback(
            current_user=current_user,
            requested_org_id=data.org_id,
            get_first_org_callback=lambda: _get_first_active_org(db),
        )

    旧式调用（位置参数，返回组织对象，向后兼容）：
        org = get_org_with_fallback(user)

    优先级（新式调用）：
    1. requested_org_id（如果提供）
    2. current_user 的 organization_id 或 org_id
    3. get_first_org_callback() 回调
    4. 返回 None

    Args:
        user: 用户对象（旧式位置参数）
        current_user: 用户对象（新式关键字参数）
        requested_org_id: 请求的组织ID（可选）
        get_first_org_callback: 获取第一个活跃组织的回调函数

    Returns:
        新式调用返回 org_id (int|None)；旧式调用返回组织对象或 None
    """
    # 统一 user 参数：新式调用的 current_user 优先
    effective_user = current_user if current_user is not None else user

    # 判断是否为新式调用
    is_new_style = (
        current_user is not None
        or requested_org_id is not None
        or get_first_org_callback is not None
    )

    if is_new_style:
        # ── 新式调用：返回 org_id (int|None) ──
        # 1. 优先使用请求的 org_id
        if requested_org_id is not None:
            return requested_org_id

        # 2. 从用户对象获取 org_id
        if effective_user is not None:
            if hasattr(effective_user, "organization_id") and effective_user.organization_id is not None:
                return effective_user.organization_id
            if hasattr(effective_user, "org_id") and effective_user.org_id is not None:
                return effective_user.org_id

        # 3. 回调获取第一个活跃组织
        if get_first_org_callback is not None:
            return get_first_org_callback()

        return None

    # ── 旧式调用：返回组织对象（向后兼容） ──
    if effective_user is None:
        return None

    # 直接关系
    if hasattr(effective_user, "organization") and effective_user.organization is not None:
        return effective_user.organization

    # 通过 ID 查询（需要数据库会话，这里不直接查询，由调用方处理）
    if hasattr(effective_user, "organization_id") and effective_user.organization_id is not None:
        # 返回 ID，让调用方查询
        logger.debug("User has organization_id=%s but no direct relationship", effective_user.organization_id)
        return None

    return None


def require_organization(func=None, *, org_param: str = "organization_id"):
    """组织访问控制装饰器

    确保用户只能访问自己所属组织的数据。

    Args:
        func: 被装饰的函数
        org_param: 组织ID参数名

    Usage:
        @require_organization
        def endpoint(organization_id: int, current_user=Depends(get_current_user)):
            ...
    """
    if func is None:
        # 支持带参数和不带参数的两种用法
        def decorator(f):
            return require_organization(f, org_param=org_param)
        return decorator

    @wraps(func)
    async def wrapper(*args, **kwargs):
        current_user = kwargs.get("current_user")
        if current_user is None:
            for arg in args:
                if hasattr(arg, "role") or hasattr(arg, "is_superuser"):
                    current_user = arg
                    break

        if current_user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="未提供用户认证信息",
            )

        # 管理员跳过组织检查
        if is_admin(current_user):
            return await func(*args, **kwargs)

        user_org_id = get_user_org_id(current_user)
        requested_org_id = kwargs.get(org_param)

        # fail-closed：请求显式指定组织时，用户必须「有归属」且与之相同。
        # 原条件附带 user_org_id is not None，使「无组织归属」的账号直接跳过整段
        # 校验，可读取任意 organization_id 的数据（违反 CONTEXT.md 不变量 2）。
        if requested_org_id is not None:
            if user_org_id is None or requested_org_id != user_org_id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="无权访问其他组织的数据",
                )

        return await func(*args, **kwargs)

    return wrapper


def require_permission(permission: str):
    """权限检查装饰器

    Args:
        permission: 所需权限标识，"resource:action" 格式，如 "villages:write"

    Usage:
        @require_permission("villages:write")
        def create_village(...):
            ...
    """
    # 拆分 "resource:action" 完整权限串后再传入 check_permission。
    # 历史缺陷：整串作为 resource、action="" 传入会拼出尾冒号
    # （required="villages:write:"），与用户标准权限格式 "villages:write"
    # 永不匹配，普通用户持有正确权限也恒 403。
    resource, _, action = permission.partition(":")

    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            current_user = kwargs.get("current_user")
            if current_user is None:
                for arg in args:
                    if hasattr(arg, "role") or hasattr(arg, "is_superuser"):
                        current_user = arg
                        break

            if current_user is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="未提供用户认证信息",
                )

            if not check_permission(current_user, resource, action):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"缺少权限: {permission}",
                )

            return await func(*args, **kwargs)

        return wrapper

    return decorator


def _parse_permission_codes(raw) -> list:
    """把 permissions / allowed_permissions 字段解析为字符串列表。

    兼容 JSON 数组字符串、逗号分隔字符串与 Python 列表；脏值一律返回空列表。
    """
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            import json

            parsed = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return [p.strip() for p in text.split(",") if p.strip()]
        raw = parsed if isinstance(parsed, list) else [parsed]
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return []
    return [str(p).strip() for p in raw if str(p).strip()]


def _permission_covers(perm_list: list, resource: str, action: str) -> bool:
    """权限码列表是否覆盖 resource:action。

    支持：精确码、`*:*` / `*:action` / `resource:*` 通配、单数前缀归一
    （`village:read` → `villages:read`）与 legacy 粗粒度别名展开（`data:write` 等），
    归一与展开规则统一复用 `core.permission_catalog`，与 RBAC/前端同一口径。
    """
    required = f"{resource}:{action}"
    wildcards = ("*:*", f"*:{action}", f"{resource}:*")
    if any(p in (required, *wildcards) for p in perm_list):
        return True
    try:
        from app.core.permission_catalog import get_catalog

        return required in get_catalog().expand(perm_list)
    except Exception:  # nosec:swallow - 目录不可用时只按原始码匹配，不放宽权限
        return False


def check_permission(user, resource: str, action: str) -> bool:
    """检查用户对特定资源的特定操作权限

    Args:
        user: 用户对象
        resource: 资源名称（如 "villages", "projects"）
        action: 操作类型（如 "read", "write", "delete"）

    Returns:
        bool: 是否有权限

    口径统一（2026-12-17）：与 RBAC 有效权限解析保持一致 ——
    1. 权限码经 `permission_catalog` 归一（单数前缀 / legacy 粗粒度别名可命中）；
    2. 用户配置了 ``allowed_permissions`` 白名单时，请求权限必须在白名单内
       （白名单只收窄不放宽，避免"旧字段有权限、白名单已收窄"时被绕过）。
    """
    if user is None:
        return False

    # 管理员拥有所有权限
    if is_admin(user):
        return True

    # 检查用户的 permissions 字段（JSON 格式或逗号分隔字符串）
    if not hasattr(user, "permissions"):
        return False
    perm_list = _parse_permission_codes(user.permissions)
    if not perm_list:
        return False
    if not _permission_covers(perm_list, resource, action):
        return False

    # 白名单收窄：allowed_permissions 非空时必须同样命中（与 rbac_service 取交集口径一致）
    allowed_raw = getattr(user, "allowed_permissions_list", None)
    if allowed_raw:
        allowed_list = _parse_permission_codes(allowed_raw)
        if not allowed_list or not _permission_covers(allowed_list, resource, action):
            return False

    return True
