"""可信本地超级管理员（影子账号）的统一保护守卫。

恢复出来的数据空间会带一个受信任的本地管理员映射行，用于在默认空间与
恢复空间之间安全往返。该影子账号只能由空间切换流程使用，普通用户管理接口
不得查看、修改、删除、重置密码或吊销它的会话。所有入口统一调用本模块，
避免各路由各自判断导致遗漏。
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from fastapi import HTTPException, status

logger = logging.getLogger(__name__)

SHADOW_ADMIN_PROTECTED = "SHADOW_ADMIN_PROTECTED"
SHADOW_ADMIN_ERROR_DETAIL = "不允许修改系统预留的本地超级管理员账号"


def is_shadow_local_admin(space_id: Optional[str], target_user: Any) -> bool:
    """目标用户是否是当前空间的影子本地超级管理员映射。"""
    raw_user_id = getattr(target_user, "id", target_user)
    try:
        user_id = int(raw_user_id)
    except (TypeError, ValueError):
        return False
    if not space_id or user_id <= 0:
        return False
    try:
        from app.core.control_db import control_session
        from app.models.control import SpaceLocalAdmin

        with control_session() as control_db:
            return (
                control_db.query(SpaceLocalAdmin)
                .filter(
                    SpaceLocalAdmin.space_id == str(space_id),
                    SpaceLocalAdmin.user_id == user_id,
                )
                .first()
                is not None
            )
    except Exception:  # noqa: BLE001 - 控制面不可用时按非影子处理，避免阻断登录
        logger.warning(
            "读取影子管理员映射失败: space=%s user_id=%s", space_id, user_id, exc_info=True
        )
        return False


def _record_shadow_admin_block(
    *,
    space_id: Optional[str],
    current_user: Any,
    target_user: Any,
    action: str,
) -> None:
    """拦截时至少写控制面审计；业务审计失败不影响 403 返回。"""
    target_id = getattr(target_user, "id", None)
    actor_id = getattr(current_user, "id", None)
    actor_username = getattr(current_user, "username", None)
    target_username = getattr(target_user, "username", None)
    detail = {
        "reason": SHADOW_ADMIN_PROTECTED,
        "action": action,
        "space_id": str(space_id) if space_id else None,
        "target_user_id": target_id,
        "target_username": target_username,
    }
    try:
        from app.services.space_restore_service import write_control_audit

        write_control_audit(
            action="shadow_admin_protected",
            target_type="user",
            target_id=str(target_id) if target_id is not None else None,
            detail=detail,
            actor_user_id=actor_id,
            actor_username=actor_username,
            actor_space_id=space_id,
        )
    except Exception:  # noqa: BLE001 - 审计层故障不得改变拒绝结果
        logger.warning(
            "写入影子管理员拦截控制面审计失败: space=%s target=%s",
            space_id,
            target_id,
            exc_info=True,
        )
    try:
        from app.utils.audit_logger import AuditLogger

        AuditLogger.log_safely(
            action="shadow_admin_protected",
            user_id=actor_id,
            username=actor_username,
            resource_type="user",
            resource_id=str(target_id) if target_id is not None else None,
            details=detail,
        )
    except Exception:  # noqa: BLE001 - 业务库可能暂不可用
        logger.warning("写入影子管理员拦截业务审计失败: target=%s", target_id, exc_info=True)


def assert_not_shadow_local_admin(
    space_id: Optional[str],
    current_user: Any,
    target_user: Any,
    action: str = "修改该用户",
) -> None:
    """拒绝通过用户管理入口操作系统预留的影子超级管理员。

    注意：该函数只处理「影子行」。恢复空间里原备份携带的超管由复核流程单独
    禁用；默认空间管理员重置他人密码还要遵守 ``admin_reset_password`` 自己
    的「不得重置任何超管」限制。
    """
    if not is_shadow_local_admin(space_id, target_user):
        return
    _record_shadow_admin_block(
        space_id=space_id,
        current_user=current_user,
        target_user=target_user,
        action=action,
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=SHADOW_ADMIN_ERROR_DETAIL,
    )


__all__ = [
    "SHADOW_ADMIN_PROTECTED",
    "SHADOW_ADMIN_ERROR_DETAIL",
    "is_shadow_local_admin",
    "assert_not_shadow_local_admin",
]
