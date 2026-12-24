"""已停用特性统一拒绝入口（v1.19.12）。

对外只有一件事：写审计，然后抛 403 + 中文 detail。禁止用 410 表达「下线」。
审计分两层：业务审计 ``audit_logs``（``AuditLogger.log_safely``，永不向调用方
抛异常）与控制面审计 ``control_audit_logs``（无登录用户也能留下匿名记录）。

调用方必须先执行原有的鉴权/授权依赖（未认证仍是 401、无权仍是 403），再调用
``raise_feature_disabled``；该助手自身不做鉴权。
"""

from __future__ import annotations

import logging
from typing import Any, NoReturn

from fastapi import HTTPException

logger = logging.getLogger(__name__)

# 特性 key：在审计日志中稳定引用，禁止复用于其它端点。
FEATURE_ADMIN_RESTORE = "admin_restore"
FEATURE_BACKUP_RESTORE = "backup_restore"
FEATURE_BACKUP_UPLOAD_RESTORE = "backup_upload_restore"
FEATURE_OFFLINE_MAP_DOWNLOAD = "offline_map_download"
FEATURE_MACHINE_CODE_ORGANIZATION = "machine_code_organization"

FEATURE_LABELS = {
    FEATURE_ADMIN_RESTORE: "旧管理员直连恢复",
    FEATURE_BACKUP_RESTORE: "旧整库覆盖恢复",
    FEATURE_BACKUP_UPLOAD_RESTORE: "旧上传覆盖恢复",
    FEATURE_OFFLINE_MAP_DOWNLOAD: "离线地图在线抓取",
    FEATURE_MACHINE_CODE_ORGANIZATION: "组织通行码",
}

DISABLED_FEATURE_ACTION = "feature_disabled"
FEATURE_DISABLED_STATUS = 403

_DISABLED_FEATURE_RESOURCE = "disabled_feature"
_DISABLED_FEATURE_TARGET = "feature"


def _is_real_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _actor_from_user(current_user: Any) -> tuple[int | None, str | None]:
    """从 FastAPI 的 current_user 依赖对象读取审计标识（容错处理 mock/空值）。"""
    if current_user is None:
        return None, None
    if _is_real_int(current_user):
        return current_user, None
    user_id = getattr(current_user, "id", None)
    username = getattr(current_user, "username", None)
    return (
        user_id if _is_real_int(user_id) else None,
        username if isinstance(username, str) and username else None,
    )


def _resolve_actor(current_user: Any, db: Any) -> tuple[int | None, str | None]:
    """解析操作人：显式 current_user → 请求上下文 user id → 尽力补 username。"""
    user_id, username = _actor_from_user(current_user)
    if user_id is None:
        try:
            from app.middleware.audit_context import get_current_user as get_context_user_id

            context_user_id = get_context_user_id()
            if _is_real_int(context_user_id):
                user_id = context_user_id
        except Exception:  # noqa: BLE001 - 审计上下文不可用时按匿名记录
            logger.debug("读取审计上下文用户失败，按匿名处理", exc_info=True)

    if username is None and user_id is not None and db is not None:
        try:
            from app.models.user import User

            row = db.query(User).filter(User.id == user_id).first()
            name = getattr(row, "username", None)
            if isinstance(name, str) and name:
                username = name
        except Exception:  # noqa: BLE001 - 补查用户名失败不影响拒绝与审计
            logger.debug("补查操作人用户名失败（user_id=%s）", user_id, exc_info=True)
    return user_id, username


def _resolve_space_id() -> str | None:
    try:
        from app.core.space_context import get_current_space_id

        space_id = get_current_space_id()
        return space_id if isinstance(space_id, str) and space_id else None
    except Exception:  # noqa: BLE001 - 空间上下文缺失时仅少写归属字段  # nosec:swallow - 不阻断 403
        return None


def _resolve_ip(request: Any) -> str | None:
    if request is None:
        return None
    try:
        client = getattr(request, "client", None)
        host = getattr(client, "host", None)
        return host if isinstance(host, str) and host else None
    except Exception:  # noqa: BLE001 - getattr 链在任意对象上可能抛  # nosec:swallow - IP 解析失败仅少写审计字段
        return None


def _write_control_audit(
    feature_key: str,
    detail: str,
    *,
    user_id: int | None,
    username: str | None,
    space_id: str | None,
    ip_address: str | None,
) -> bool:
    """向控制面写一条（可为匿名的）禁用特性审计；失败只告警，绝不抛异常。"""
    try:
        from app.core.control_db import control_session
        from app.models.control import ControlAuditLog
    except Exception:  # noqa: BLE001 - 控制面模块不可用时仍要给出 403
        logger.warning("禁用特性控制面审计不可用（feature=%s）", feature_key, exc_info=True)
        return False

    try:
        with control_session() as control_db:
            control_db.add(
                ControlAuditLog(
                    actor_user_id=user_id,
                    actor_username=username,
                    actor_space_id=space_id,
                    action=DISABLED_FEATURE_ACTION,
                    target_type=_DISABLED_FEATURE_TARGET,
                    target_id=feature_key,
                    detail=detail,
                    ip_address=ip_address,
                )
            )
            control_db.commit()
        return True
    except Exception:  # noqa: BLE001 - 审计失败不得影响 403/中文响应
        logger.warning("禁用特性控制面审计写入失败（feature=%s）", feature_key, exc_info=True)
        return False


def raise_feature_disabled(
    db: Any,
    feature_key: str,
    detail: str,
    *,
    current_user: Any = None,
    request: Any = None,
) -> NoReturn:
    """记录禁用特性调用审计后抛 ``HTTPException(403, detail=中文)``。

    Args:
        db: 当前请求的业务数据库会话；调用方没有时可传 ``None``。
        feature_key: 上方 ``FEATURE_*`` 常量之一（用于审计过滤）。
        detail: 面向用户的中文说明，原样作为 403 的 detail 返回。
        current_user: 已通过鉴权的当前用户（可选；缺省从审计上下文取 user id）。
        request: 可选 FastAPI Request，仅用于记录来源 IP（不记录 query/path）。

    无论有没有当前用户、有没有 db、审计写入是否失败，都会抛出 403，不会
    因为审计问题把「已禁用」变成 500。
    """
    key = str(feature_key or "unknown_feature").strip() or "unknown_feature"
    message = detail if isinstance(detail, str) and detail.strip() else "该功能已停用"

    user_id, username = _resolve_actor(current_user, db)
    space_id = _resolve_space_id()
    ip_address = _resolve_ip(request)
    feature_label = FEATURE_LABELS.get(key, key)
    details = {
        "feature_key": key,
        "feature_name": feature_label,
        "detail": message,
        "status_code": FEATURE_DISABLED_STATUS,
    }

    # 1) 当前空间的业务审计（audit_logs）。log_safely 保证不抛异常。
    try:
        from app.utils.audit_logger import AuditLevel, AuditLogger

        AuditLogger.log_safely(
            action=DISABLED_FEATURE_ACTION,
            user_id=user_id,
            username=username,
            resource_type=_DISABLED_FEATURE_RESOURCE,
            resource_id=key,
            details=details,
            level=AuditLevel.WARNING,
            ip_address=ip_address,
        )
    except Exception:  # noqa: BLE001 - 审计失败不得影响 403/中文响应
        logger.warning("禁用特性业务审计写入失败（feature=%s）", key, exc_info=True)

    # 2) 控制面审计（匿名调用也留痕）。尽力而为，失败只告警。
    _write_control_audit(
        key,
        message,
        user_id=user_id,
        username=username,
        space_id=space_id,
        ip_address=ip_address,
    )

    logger.warning(
        "已停用特性被调用并拒绝（feature=%s，user_id=%s，username=%s）",
        key,
        user_id,
        username,
    )
    raise HTTPException(status_code=FEATURE_DISABLED_STATUS, detail=message)


__all__ = [
    "DISABLED_FEATURE_ACTION",
    "FEATURE_ADMIN_RESTORE",
    "FEATURE_BACKUP_RESTORE",
    "FEATURE_BACKUP_UPLOAD_RESTORE",
    "FEATURE_LABELS",
    "FEATURE_MACHINE_CODE_ORGANIZATION",
    "FEATURE_OFFLINE_MAP_DOWNLOAD",
    "raise_feature_disabled",
]
