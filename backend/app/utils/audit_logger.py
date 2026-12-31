"""
审计日志工具

用于记录关键业务操作的审计日志，包括：
- 用户操作（登录、登出、权限变更）
- 数据修改（创建、更新、删除）
- 敏感操作（导出、备份、配置变更）

审计日志同时写入：
1. Python logging 系统（app.log 中的 [AUDIT] JSON 行）
2. 数据库 audit_logs / login_attempts 表（合规审计追踪）
3. 只追加审计表 audit_logs_v2（B3：哈希链，镜像写入；旧表保留兼容读取）
"""

import json
import logging
from app.utils.time_utils import utcnow
from enum import Enum
from typing import Any, Dict, Optional, Union
from app.core.transaction import safe_commit
from app.core.audit_v2 import append_audit_v2_safe

logger = logging.getLogger(__name__)


def _safe_json(payload: Dict[str, Any]) -> str:
    """审计数据 JSON 序列化（绝不抛异常）。

    details 里可能出现 datetime/Decimal/ORM 对象（log_data_change 传入
    old_data/new_data），default=str 兜住类型问题（深审 #81）；循环引用会让
    json.dumps 抛 ValueError，此时降级为最小可读摘要 —— 审计序列化失败
    绝不能冒泡进业务流。
    """
    try:
        return json.dumps(payload, ensure_ascii=False, default=str)
    except (TypeError, ValueError) as exc:
        logger.warning("审计数据序列化失败，降级为摘要: %s", exc)
        return json.dumps(
            {"action": str(payload.get("action")), "serialization_error": str(exc)},
            ensure_ascii=False,
        )


def _json_safe_value(value: Any) -> Any:
    """把 details 归一成**可 JSON 序列化的结构**（datetime/Decimal/ORM → str）。

    背景（2026-10-29 审计）：new_value 直接写 Column(JSON)，而引擎未设 json_serializer，
    details 里出现 datetime/Decimal/ORM 对象时驱动写出抛 TypeError → 被外层 except 吞掉，
    只留下一条 error 日志，**整条审计记录静默丢失**。带日期的操作（恢复备份、重置密码等
    恰好是最需要审计的）就是这样丢的。这里入库前先 round-trip 一次，把不可直写类型转字符串。
    """
    if value is None:
        return None
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError) as exc:
        logger.warning("审计 details 无法序列化，已降级为字符串摘要: %s", exc)
        return {"_unserializable": str(value)[:2000]}


class AuditAction(str, Enum):
    """审计操作类型"""

    # 认证相关
    LOGIN = "login"
    LOGOUT = "logout"
    LOGIN_FAILED = "login_failed"
    PASSWORD_CHANGE = "password_change"

    # 数据操作
    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"
    BATCH_DELETE = "batch_delete"

    # 敏感操作
    EXPORT = "export"
    IMPORT = "import"
    BACKUP = "backup"
    RESTORE = "restore"
    CONFIG_CHANGE = "config_change"
    # 备份恢复时密钥指纹不一致（拒绝与强制都留痕）：历史上以裸字符串直传，
    # 值必须与历史落库字符串逐字一致。
    SYSTEM_RESTORE_KEY_MISMATCH = "system_restore_key_mismatch"

    # 权限操作
    # 介质数据包（P2）：导入/导出台账动作
    PACKAGE_IMPORT = "package_import"
    PACKAGE_EXPORT = "package_export"
    PACKAGE_RECEIPT = "package_receipt"

    # 上报包（P1 新边界）与回执动作；篡改固定记 package_tamper
    REPORT_PACKAGE_IMPORT = "report_package_import"
    REPORT_PACKAGE_VALIDATE = "report_package_validate"
    REPORT_PACKAGE_COMMIT = "report_package_commit"
    REPORT_PACKAGE_REVOKE = "report_package_revoke"
    REPORT_PACKAGE_REJECTED = "report_package_rejected"
    REPORT_PACKAGE_EXPORT = "report_package_export"
    REPORT_RECEIPT_ACK = "report_receipt_ack"
    REPORT_RECEIPT_EXPORT = "report_receipt_export"
    REPORT_RECEIPT_REJECTED = "report_receipt_rejected"
    CENTER_KEY_TRUSTED = "center_key_trusted"
    PACKAGE_TAMPER = "package_tamper"

    # per-admin 离线恢复密钥（生成/吊销/一次性使用）
    ADMIN_RECOVERY_KEY_GENERATE = "admin_recovery_key_generate"
    ADMIN_RECOVERY_KEY_REVOKE = "admin_recovery_key_revoke"
    ADMIN_RECOVERY_KEY_USED = "admin_recovery_key_used"

    # 备份三层保留策略配置变更（7 日 / 4 周 / 12 月）
    BACKUP_RETENTION_CONFIG = "backup_retention_config"

    # 账号开通包（P1-b）
    ACCOUNT_PACKAGE_EXPORT = "account_package_export"
    ACCOUNT_PACKAGE_LOCAL_OPEN = "account_package_local_open"
    ACCOUNT_PACKAGE_REVOKE = "account_package_revoke"
    ACCOUNT_PACKAGE_CONFIRM = "account_package_confirm"
    ACCOUNT_PACKAGE_IMPORT_FAILED = "account_package_import_failed"
    # 跨机信任：手动信任/移除签发机公钥（指纹带外核对后的落库动作）。
    ACCOUNT_PACKAGE_TRUST_KEY = "account_package_trust_key"
    ACCOUNT_PACKAGE_UNTRUST_KEY = "account_package_untrust_key"

    PERMISSION_GRANT = "permission_grant"
    PERMISSION_REVOKE = "permission_revoke"
    ROLE_CHANGE = "role_change"

    # 帮扶村专项动作：这两处历史上以裸字符串直传 AuditLogger.log（绕过枚举），
    # 值必须与历史落库字符串逐字一致，否则按 action 检索的审计口径会漂移。
    VILLAGE_TRANSITION_CHANGE = "village_transition_change"
    VILLAGE_PURGE = "village_purge"

    # 组织删除（危险操作强制审计）：历史上以裸字符串直传 AuditLogger.log，
    # 值必须与历史落库字符串逐字一致。
    ORGANIZATION_DELETE = "organization_delete"

    # 认证/中间件/监控/RBAC 链路上的审计动作：此前以裸字符串直传 AuditLogger.log，
    # 值必须与历史落库字符串逐字一致，否则按 action 检索的审计口径会漂移。
    REGISTER_DENIED_UNTRUSTED = "register_denied_untrusted"
    VIEWER_WRITE_DENIED = "viewer_write_denied"
    ERROR_REPORT_CREATE = "error_report_create"
    SECRETS_ROTATE = "secrets_rotate"
    RBAC_ASSIGN_ROLE = "rbac_assign_role"
    RBAC_REVOKE_ROLE = "rbac_revoke_role"
    RBAC_GRANT_PERMISSIONS = "rbac_grant_permissions"
    RBAC_REVOKE_PERMISSIONS = "rbac_revoke_permissions"
    RBAC_SAVE_PERMISSIONS = "rbac_save_permissions"
    # 单位授权矩阵启停（仅超级管理员；停用即 matrix.active=False 绕过写守卫）。
    GRANT_MATRIX_TOGGLE = "grant_matrix_toggle"
    # 启动时强制解除 admin 锁定（防止单机误锁死）；审计详情含原锁定截止时间、
    # 失败次数、启动时间与执行来源。解锁后必须强制修改密码。
    ADMIN_FORCED_UNLOCK = "admin_forced_unlock"


class AuditLevel(str, Enum):
    """审计级别"""

    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


class AuditLogger:
    """审计日志记录器

    同时将审计事件写入 Python 日志和数据库，确保合规审计追踪完整。
    数据库写入使用独立 session，不影响调用方的事务。
    """

    @staticmethod
    def log(
        action: AuditAction,
        user_id: Optional[int] = None,
        username: Optional[str] = None,
        resource_type: Optional[str] = None,
        # resource_id 列是 String(100)：整数主键与文件名都会写入（落库前统一 str()）。
        resource_id: Optional[Union[int, str]] = None,
        details: Optional[Dict[str, Any]] = None,
        level: AuditLevel = AuditLevel.INFO,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
        principal_type: Optional[str] = None,
        unit_code: Optional[str] = None,
        trace_id: Optional[str] = None,
    ) -> None:
        """
        记录审计日志

        同时写入 Python 日志系统和数据库，确保审计追踪不丢失。

        Args:
            action: 操作类型
            user_id: 用户ID
            username: 用户名
            resource_type: 资源类型（如 "project", "fund", "village"）
            resource_id: 资源ID
            details: 详细信息（字典格式）
            level: 审计级别
            ip_address: IP地址
            user_agent: 用户代理
            principal_type: 新主体类型（B4；旧账号为空）
            unit_code: 新主体所属单位编码（B4；旧账号为空）
            trace_id: 链路追踪 ID（可选）
        """
        audit_data = {
            "timestamp": utcnow().isoformat(),
            "action": action.value if isinstance(action, AuditAction) else str(action),
            "user_id": user_id,
            "username": username,
            "resource_type": resource_type,
            "resource_id": resource_id,
            "details": details or {},
            "level": level.value if isinstance(level, AuditLevel) else str(level),
            "ip_address": ip_address,
            "user_agent": user_agent,
            "principal_type": principal_type,
            "unit_code": unit_code,
            "trace_id": trace_id,
        }

        # 1. 写入 Python 日志系统（app.log 中的 [AUDIT] JSON 行）
        log_message = f"[AUDIT] {_safe_json(audit_data)}"

        if level == AuditLevel.CRITICAL:
            logger.critical(log_message)
        elif level == AuditLevel.WARNING:
            logger.warning(log_message)
        else:
            logger.info(log_message)

        # 2. 持久化到数据库（audit_logs / login_attempts 表）
        AuditLogger._persist_to_db(audit_data, action)

    @staticmethod
    def log_safely(*args: Any, **kwargs: Any) -> bool:
        """记录审计，但**永不**把异常抛给调用方（返回是否成功）。

        用于「审计是附加动作、业务结果更重要」的路径：备份创建/删除、
        跨机导入确认、危险操作留痕等。审计失败必须留 WARNING 日志，
        否则等于静默丢证据（AGENTS.md「宽泛 catch 必须留痕」）。

        历史（2026-11-01 类型债棘轮）：此前每个调用点各自写
        ``try: AuditLogger.log(...) except Exception: logger.warning(...)``，
        三处重复的宽泛 catch 把 ``except Exception`` 计数抬高 3 处；
        收敛到本方法后全库只保留一个「审计不得影响业务」的边界。
        """
        try:
            AuditLogger.log(*args, **kwargs)
        except Exception:  # noqa: BLE001 - 审计失败不得影响业务，必须留痕
            logger.warning("审计日志写入失败（业务不受影响）", exc_info=True)
            return False
        return True

    @staticmethod
    def _persist_to_db(
        audit_data: Dict[str, Any],
        action: AuditAction,
    ) -> None:
        """将审计事件持久化到数据库。

        使用独立的 DB session，不影响调用方的事务。
        如果数据库写入失败，仅记录错误日志，不抛出异常（避免影响主业务流程）。

        Args:
            audit_data: 审计事件数据字典
            action: 审计操作类型
        """
        db = None
        try:
            from app.core.space_registry import new_space_session
            from app.models.audit import AuditLog as AuditLogModel, LoginAttempt

            db = new_space_session()

            # 写入 audit_logs 表
            log_entry = AuditLogModel(
                user_id=audit_data.get("user_id") or None,
                username=audit_data.get("username"),
                user_ip=audit_data.get("ip_address"),
                user_agent=audit_data.get("user_agent"),
                action=audit_data.get("action", ""),
                resource_type=audit_data.get("resource_type"),
                resource_id=str(audit_data["resource_id"]) if audit_data.get("resource_id") else None,
                new_value=_json_safe_value(audit_data.get("details")),
                status="success",
                level=audit_data.get("level", "info"),
            )
            # 可选哈希链：只在开启时多一次“查上一行”的读；默认关零开销。
            from app.core.config import settings as _settings

            if getattr(_settings, "AUDIT_CHAIN_ENABLED", False):
                from app.core.audit_chain import compute_payload_hash

                previous = (
                    db.query(AuditLogModel.payload_hash)
                    .order_by(AuditLogModel.id.desc())
                    .first()
                )
                log_entry.prev_hash = previous[0] if previous else None
                log_entry.payload_hash = compute_payload_hash(log_entry)

            db.add(log_entry)

            # 登录相关事件同时写入 login_attempts 表
            if action in (AuditAction.LOGIN, AuditAction.LOGIN_FAILED):
                details = audit_data.get("details") or {}
                success = action == AuditAction.LOGIN
                login_attempt = LoginAttempt(
                    username=audit_data.get("username") or "",
                    ip_address=audit_data.get("ip_address"),
                    user_agent=audit_data.get("user_agent"),
                    success=success,
                    failure_reason=details.get("failure_reason"),
                )
                db.add(login_attempt)

            safe_commit(db)

            # B3：通用审计事件同步追加到只追加哈希链表 audit_logs_v2。
            # 旧表保留兼容读取；镜像失败只告警、不阻断主流程，且沿用同一会话。
            append_audit_v2_safe(
                action=audit_data.get("action", ""),
                session=db,
                user_id=audit_data.get("user_id") or None,
                username=audit_data.get("username"),
                principal_type=audit_data.get("principal_type"),
                unit_code=audit_data.get("unit_code"),
                resource_type=audit_data.get("resource_type"),
                resource_id=(
                    str(audit_data["resource_id"]) if audit_data.get("resource_id") else None
                ),
                details=_json_safe_value(audit_data.get("details")),
                level=audit_data.get("level", "info"),
                ip_address=audit_data.get("ip_address"),
                user_agent=audit_data.get("user_agent"),
                trace_id=audit_data.get("trace_id"),
            )
        except Exception as exc:
            # 审计写入失败不应影响主业务流程，仅记录错误日志
            logger.error("审计日志持久化到数据库失败: %s", exc, exc_info=True)
            if db is not None:
                try:
                    db.rollback()
                except Exception as rb_err:
                    logger.warning("审计日志回滚失败: %s", rb_err)
        finally:
            if db is not None:
                try:
                    db.close()
                except Exception as close_err:
                    logger.warning("审计日志关闭数据库连接失败: %s", close_err)

    @staticmethod
    def log_login(
        user_id: int,
        username: str,
        success: bool = True,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
        failure_reason: Optional[str] = None,
    ) -> None:
        """记录登录操作"""
        action = AuditAction.LOGIN if success else AuditAction.LOGIN_FAILED
        level = AuditLevel.INFO if success else AuditLevel.WARNING
        details: Dict[str, Any] = {"success": success}
        if failure_reason:
            details["failure_reason"] = failure_reason

        AuditLogger.log(
            action=action,
            user_id=user_id,
            username=username,
            details=details,
            level=level,
            ip_address=ip_address,
            user_agent=user_agent,
        )

    @staticmethod
    def log_data_change(
        action: AuditAction,
        user_id: int,
        username: str,
        resource_type: str,
        resource_id: Optional[Union[int, str]] = None,
        old_data: Optional[Dict[str, Any]] = None,
        new_data: Optional[Dict[str, Any]] = None,
        ip_address: Optional[str] = None,
    ) -> None:
        """记录数据变更操作"""
        details = {}
        if old_data:
            details["old_data"] = old_data
        if new_data:
            details["new_data"] = new_data

        AuditLogger.log(
            action=action,
            user_id=user_id,
            username=username,
            resource_type=resource_type,
            resource_id=resource_id,
            details=details,
            level=AuditLevel.INFO,
            ip_address=ip_address,
        )

    @staticmethod
    def log_sensitive_operation(
        action: AuditAction,
        user_id: int,
        username: str,
        details: Optional[Dict[str, Any]] = None,
        ip_address: Optional[str] = None,
    ) -> None:
        """记录敏感操作"""
        AuditLogger.log(
            action=action,
            user_id=user_id,
            username=username,
            details=details,
            level=AuditLevel.CRITICAL,
            ip_address=ip_address,
        )

    @staticmethod
    def log_permission_change(
        action: AuditAction,
        operator_id: int,
        operator_name: str,
        target_user_id: int,
        target_username: str,
        permission_details: Dict[str, Any],
        ip_address: Optional[str] = None,
    ) -> None:
        """记录权限变更操作"""
        details = {
            "target_user_id": target_user_id,
            "target_username": target_username,
            **permission_details,
        }

        AuditLogger.log(
            action=action,
            user_id=operator_id,
            username=operator_name,
            resource_type="user_permission",
            resource_id=target_user_id,
            details=details,
            level=AuditLevel.CRITICAL,
            ip_address=ip_address,
        )


# 便捷函数
def log_audit(
    action: AuditAction,
    user_id: Optional[int] = None,
    username: Optional[str] = None,
    **kwargs,
) -> None:
    """便捷的审计日志记录函数"""
    AuditLogger.log(action=action, user_id=user_id, username=username, **kwargs)
