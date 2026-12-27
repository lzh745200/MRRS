"""兼容期访问边界（B4）。

新主体（``principal_type`` = center_admin / unit_admin / filler）在旧接口迁移完成前：
- 只能访问本端命名空间（``/api/v1/center/*`` 或 ``/api/v1/unit/*``）与公共/认证接口；
- 访问未迁移的 legacy 接口一律 403 + 审计 ``compat_denied``；
- ``is_admin`` / ``is_superuser`` / ``role`` 不构成旁路——只看 ``principal_type``。

旧账号（无 ``principal_type``）保持原行为，不受影响。
"""
from __future__ import annotations

from typing import Optional, cast

from fastapi import HTTPException

from app.core.error_messages import HELP_UPPER, four_part

NEW_PRINCIPAL_TYPES = frozenset({"center_admin", "unit_admin", "filler"})
PUBLIC_PREFIXES = ("/api/v1/auth", "/api/v1/public", "/health", "/docs", "/openapi.json", "/redoc")


def get_principal_type(user) -> Optional[str]:
    """只接受明确的新主体取值；旧账号/缺省/非字符串一律视为旧账号。"""
    value = getattr(user, "principal_type", None)
    if isinstance(value, str) and value in NEW_PRINCIPAL_TYPES:
        return value
    return None


def classify_route(path: str) -> str:
    """把请求路径归为 center / unit / public / legacy 四类。"""
    p = path or ""
    if p.startswith("/api/v1/center"):
        return "center"
    if p.startswith("/api/v1/unit"):
        return "unit"
    if any(p.startswith(prefix) for prefix in PUBLIC_PREFIXES):
        return "public"
    return "legacy"


def _deny(user, path: str, reason: str) -> None:
    try:
        from app.utils.audit_logger import AuditAction, log_audit

        log_audit(
            cast(AuditAction, "compat_denied"),
            username=getattr(user, "username", None),
            resource_type="route",
            resource_id=path,
            details={"reason": reason, "principal_type": get_principal_type(user)},
        )
    except Exception:  # noqa: BLE001 - 审计失败不改变拒绝结论  # nosec:swallow
        pass
    # 新审计表（B3）：只追加 + 链；安全版本失败只告警，不阻断 403
    from app.core.audit_v2 import append_audit_v2_safe

    append_audit_v2_safe(
        action="compat_denied",
        username=getattr(user, "username", None),
        principal_type=get_principal_type(user),
        resource_type="route",
        resource_id=path,
        details={"reason": reason},
    )
    raise HTTPException(status_code=403, detail="当前账号类型无权访问该接口（兼容期访问边界）")


def enforce_compat_boundary(user, path: str) -> None:
    """新主体访问边界：legacy 一律 403；center/unit 各归其端；公共接口放行。"""
    principal_type = get_principal_type(user)
    if principal_type is None:
        return
    route_class = classify_route(path)
    if route_class == "public":
        return
    if route_class == "legacy":
        _deny(user, path, "legacy_route")
    if route_class == "center" and principal_type != "center_admin":
        _deny(user, path, "center_requires_center_admin")
    if route_class == "unit" and principal_type not in ("unit_admin", "filler"):
        _deny(user, path, "unit_requires_unit_principal")


def enforce_compat_boundary_for_request(user, request) -> None:
    """从 Request 取路径后执行边界校验；取不到路径（直接调用/无请求）则跳过。"""
    url = getattr(request, "url", None)
    path = getattr(url, "path", None)
    if not isinstance(path, str):
        return
    enforce_compat_boundary(user, path)


def require_unit_scope(user, target_unit_id) -> None:
    """新主体访问某单位数据时的归属校验（供后续 /unit 路由复用）。

    - 旧账号：不改变原行为；
    - 汇总中心：不能直接读写基层明细（只能导入包/读汇总）；
    - 基层主体：只能访问本单位（unit_id 必须匹配）。
    """
    principal_type = get_principal_type(user)
    if principal_type is None:
        return
    if principal_type == "center_admin":
        raise HTTPException(status_code=403, detail="汇总中心不能直接读写基层明细")
    own = getattr(user, "unit_id", None)
    if own is None or target_unit_id is None or str(own) != str(target_unit_id):
        raise HTTPException(
            status_code=403,
            detail=four_part(
                "不能查看其他单位的数据：这是系统的数据隔离保护。",
                "确认账号是否属于该单位；如需跨单位查看，由上级单位授权。",
                HELP_UPPER,
            ),
        )


def require_center_principal(user) -> None:
    """``/center/*`` 路由级守卫：只认 ``principal_type == center_admin``。

    旧账号（含超管/管理员）不因角色被放行——新端点的准入只看新主体类型，
    ``is_admin`` 不构成旁路。
    """
    if get_principal_type(user) != "center_admin":
        raise HTTPException(status_code=403, detail="仅汇总中心账号可访问该接口")


def require_unit_principal(user) -> str:
    """``/unit/*`` 路由级守卫：只认基层主体且必须已绑定单位；返回主体类型。"""
    principal_type = get_principal_type(user)
    if principal_type not in ("unit_admin", "filler"):
        raise HTTPException(status_code=403, detail="仅基层单位账号可访问该接口")
    if getattr(user, "unit_id", None) is None:
        raise HTTPException(status_code=403, detail="当前账号未绑定单位")
    return principal_type
