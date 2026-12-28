"""恢复为新的独立数据空间（v1.19.12）。

本模块实现「从既有备份恢复为新空间」的服务层：恢复作业的受理与状态机、
备份包安全解压与数据库校验、PII 密钥交接、原超管停用与本地超管影子账号创建、
控制面原子激活以及空间复核流程。

关键安全约束：

* 恢复永远落在 ``SPACES_DIR/<sp_16hex>/`` 的独立目录，绝不覆盖默认业务库/上传；
* 备份文件/解压路径不得越出暂存区；
* 备份必须自带 PII 密钥与指纹，旧备份因缺少密钥信息被拒绝；
* 激活严格遵循「先提交 activating 意图 → start_space → 成功事务置
  active/completed」；失败用定向补偿事务删除关联行并隔离目录，绝不整库
  覆盖在线控制面（控制面快照仅供离线人工恢复）；
* 对外错误信息与审计详情不包含物理路径或密钥。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import stat
import threading
import uuid
import zipfile
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional, cast

from sqlalchemy import create_engine, delete, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.constants import normalize_role
from app.core.error_messages import four_part
from app.core.control_db import (
    DEFAULT_SPACE_ID,
    control_session,
    get_control_engine,
)
from app.core.space_context import (
    InvalidSpaceId,
    current_space,
    get_current_space_id,
    validate_space_id,
)
from app.core.space_cookie import SPACE_COOKIE_NAME as SPACE_COOKIE_NAME
from app.core.space_registry import (
    dispose_space_engine,
    get_space,
    invalidate_space_cache,
    list_spaces,
    space_session,
)
from app.models.control import (
    ControlAuditLog,
    RestoreAuthorization,
    RestoreJob,
    RestoreLock,
    RestoredSuperadminReview,
    Space,
    SpaceLocalAdmin,
    SpacePiiKey,
)
from app.models.user import User
from app.utils.paths import get_space_paths

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

RESTORE_LOCK_NAME = "restore"
ACTIVE_JOB_STATUSES = frozenset(
    {"pending", "staging", "validating", "snapshotting", "activating"}
)
MAX_UPLOAD_BYTES = 10 * 1024 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 5 * 1024 * 1024 * 1024
MAX_COMPRESSION_RATIO = 200
COMPRESSION_RATIO_MIN_BYTES = 64 * 1024 * 1024
MIN_FREE_MARGIN_BYTES = 200 * 1024 * 1024
RESTORE_STALE_HOURS = 6
MAX_BACKUP_INFO_BYTES = 1024 * 1024
MAX_DISPLAY_NAME_LENGTH = 80
DEFAULT_DISPLAY_NAME = "恢复的数据空间"
SHADOW_PREFIX = "local_admin_"

ERROR_MESSAGES: dict[str, str] = {
    "RESTORE_BAD_REQUEST": "恢复请求参数无效",
    "RESTORE_FORBIDDEN": "仅默认空间超级管理员可执行此操作",
    "RESTORE_AUTHZ_INVALID": "恢复预授权无效或不可用，请重新确认",
    "RESTORE_IN_PROGRESS": "已有恢复任务正在进行，请稍后重试",
    "BACKUP_NOT_FOUND": "备份文件不存在，请刷新备份列表后重试",
    "BACKUP_INVALID_NAME": "备份文件名无效",
    "BACKUP_ZIP_INVALID": "备份文件不是有效的 ZIP 备份包或已损坏",
    "BACKUP_ZIP_UNSAFE": "备份包包含不安全的路径或文件类型，已拒绝恢复",
    "BACKUP_TOO_LARGE": "备份包解压后体积超出限制，已拒绝恢复",
    "BACKUP_INCOMPLETE": "备份包不完整，未找到数据库文件",
    "BACKUP_ENCRYPTED": (
        "备份文件已加密，请提供备份解密密码（恢复为新空间不会自动使用本机平台密钥；"
        "本机自动/手动生成的加密备份请填写创建时设置的密码，或改用旧版覆盖恢复入口）"
    ),
    "BACKUP_PASSWORD_INVALID": "备份解密失败，请检查解密密码或备份文件是否损坏",
    "BACKUP_INTEGRITY_FAILED": "备份数据库完整性校验失败，无法恢复",
    "BACKUP_AUDIT_CHAIN_BROKEN": four_part(
        "备份中的审计记录校验不通过：这份备份的审计记录可能被改动过，系统拒绝用它恢复。",
        "换一份备份；不要强行恢复。",
        "技术支持（必须附诊断包）",
        "无需回退，未做任何改动",
    ),
    "BACKUP_SCHEMA_UNSUPPORTED": "备份数据库版本与当前程序不兼容，无法恢复为新空间",
    "BACKUP_PII_KEY_MISSING": "备份缺少个人信息加密密钥信息，旧版本备份无法恢复为新空间",
    "BACKUP_PII_KEY_MISMATCH": "备份中的个人信息加密密钥校验不一致，无法恢复为新空间",
    "RESTORE_FAILED": four_part(
        "恢复没有完成：新空间未启用，当前数据未受影响。",
        "查看「恢复任务」里的失败原因，重新发起恢复。",
        "技术支持（请附诊断包）",
        "可以——当前空间保持原样，可继续正常使用",
    ),
    "RESTORE_INTERRUPTED": "恢复任务已中断，请重新发起恢复",
    "RESTORE_ACTIVATION_FAILED": "恢复空间激活失败，已回滚，请稍后重试",
    "RESTORE_SPACE_START_FAILED": "恢复空间已创建但启动校验未通过，已被隔离",
    "RESTORE_NOT_FOUND": "恢复作业不存在",
    "RESTORE_CONFLICT": "目标数据空间已存在，无法恢复",
    "RESTORE_DISK_FULL": "磁盘剩余空间不足，无法恢复该备份",
    "RESTORE_AUTHZ_NOT_FOUND": "恢复预授权不存在",
    "RESTORE_REVIEW_NOT_FOUND": "待复核的超级管理员记录不存在",
    "RESTORE_REVIEW_INVALID": "复核决定无效",
    "RESTORE_UPLOAD_FAILED": "上传备份文件失败，请重试",
    "SPACE_NOT_FOUND": "数据空间不存在",
    "SPACE_NOT_ACTIVE": "数据空间当前不可用",
    "SPACE_LEAVE_NOT_LINKED": "当前账号没有默认空间映射，无法返回默认空间",
}

_PENDING_OPTIONS: dict[str, dict[str, Any]] = {}
_WORKER_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# 异常与小工具
# ---------------------------------------------------------------------------


class SpaceRestoreError(Exception):
    """带通用中文消息的恢复领域异常（不携带物理路径/密钥）。"""

    def __init__(
        self,
        code: str,
        message: Optional[str] = None,
        status_code: int = 400,
    ) -> None:
        self.code = code
        self.message = message or ERROR_MESSAGES.get(code, "恢复操作失败，请稍后重试")
        self.status_code = status_code
        super().__init__(self.message)


@dataclass
class PreparedRestore:
    """通过校验、等待激活的恢复上下文。"""

    job_id: str
    target_space_id: str
    display_name: str
    backup_filename: str
    schema_revision: str
    pii_fingerprint: str
    shadow_links: list[tuple[int, int]] = field(default_factory=list)
    reviews: list[tuple[int, str]] = field(default_factory=list)
    backup_sha256: Optional[str] = None
    requested_by_user_id: Optional[int] = None
    requested_by_username: Optional[str] = None
    authorization_id: Optional[str] = None


def utcnow() -> datetime:
    """与数据库列一致的 naive UTC 时间。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _as_naive_utc(value: datetime) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def is_local_super_admin(user: Any) -> bool:
    """只有默认空间里启用中的 super_admin（或 is_superuser）才是本地超管。"""
    if user is None:
        return False
    if getattr(user, "is_active", True) is False:
        return False
    role = normalize_role(getattr(user, "role", None) or "")
    if role == "super_admin":
        return True
    return bool(getattr(user, "is_superuser", False))


def _require_default_space(actor_space_id: Optional[str] = None) -> None:
    try:
        sid = actor_space_id if actor_space_id is not None else get_current_space_id()
    except Exception:  # noqa: BLE001 - 上下文不可判定时按非默认空间处理  # nosec:swallow - 容错分支按设计降级，不阻断主流程
        sid = None
    if sid != DEFAULT_SPACE_ID:
        raise SpaceRestoreError(
            "RESTORE_FORBIDDEN", "仅默认数据空间会话可以执行该操作", 403
        )


def _require_local_super_admin(user: Any, actor_space_id: Optional[str] = None) -> None:
    _require_default_space(actor_space_id)
    if not is_local_super_admin(user):
        raise SpaceRestoreError("RESTORE_FORBIDDEN", None, 403)


def _validate_space_id_or_404(space_id: Any) -> str:
    try:
        return validate_space_id(space_id)
    except (InvalidSpaceId, ValueError, TypeError):
        raise SpaceRestoreError("SPACE_NOT_FOUND", "数据空间不存在", 404) from None


def clean_display_name(raw: Any) -> str:
    """规范化空间显示名（去首尾空白、折叠空白、限长）。"""
    if raw is None:
        return DEFAULT_DISPLAY_NAME
    if not isinstance(raw, str):
        raise SpaceRestoreError("RESTORE_BAD_REQUEST", "空间显示名称无效", 400)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise SpaceRestoreError("RESTORE_BAD_REQUEST", "空间显示名称包含非法字符", 400)
    cleaned = " ".join(raw.split())
    if len(cleaned) > MAX_DISPLAY_NAME_LENGTH:
        raise SpaceRestoreError("RESTORE_BAD_REQUEST", "空间显示名称过长", 400)
    return cleaned or DEFAULT_DISPLAY_NAME


def validate_backup_filename(filename: Any) -> str:
    """只接受备份目录内的纯 .zip 文件名。"""
    if not isinstance(filename, str):
        raise SpaceRestoreError("BACKUP_INVALID_NAME", None, 400)
    name = filename.strip()
    if not name or "\x00" in name or "/" in name or "\\" in name:
        raise SpaceRestoreError("BACKUP_INVALID_NAME", None, 400)
    if name in (".", "..") or Path(name).name != name:
        raise SpaceRestoreError("BACKUP_INVALID_NAME", None, 400)
    if not name.lower().endswith(".zip") or len(name) > 255:
        raise SpaceRestoreError("BACKUP_INVALID_NAME", None, 400)
    return name


def get_staging_dir(job_id: str) -> Path:
    from app.core.config import settings

    root = Path(settings.SPACES_DIR).expanduser().resolve()
    return root / ".staging" / job_id


def _spaces_root() -> Path:
    from app.core.config import settings

    root = Path(settings.SPACES_DIR).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


# ---------------------------------------------------------------------------
# 序列化（绝不返回物理路径或密钥）
# ---------------------------------------------------------------------------


def _job_to_dict(job: RestoreJob) -> dict[str, Any]:
    return {
        "id": job.id,
        "status": job.status,
        "target_space_id": job.target_space_id,
        "display_name": job.display_name,
        "backup_filename": job.backup_filename,
        "backup_sha256": job.backup_sha256,
        "requested_by_user_id": job.requested_by_user_id,
        "requested_by_username": job.requested_by_username,
        "authorization_id": job.authorization_id,
        "error_code": job.error_code,
        "error_message": job.error_message,
        "created_at": _iso(job.created_at),
        "started_at": _iso(job.started_at),
        "finished_at": _iso(job.finished_at),
        "completed_at": _iso(job.finished_at) if job.status == "completed" else None,
        "updated_at": _iso(job.updated_at),
    }


def _space_to_dict(space: Space) -> dict[str, Any]:
    return {
        "id": space.id,
        "display_name": space.display_name,
        "is_default": bool(space.is_default),
        "status": space.status,
        "schema_revision": space.schema_revision,
        "created_at": _iso(space.created_at),
        "updated_at": _iso(space.updated_at),
        "restored_from_backup_name": space.restored_from_backup_name,
    }


def _authorization_to_dict(row: RestoreAuthorization) -> dict[str, Any]:
    return {
        "id": row.id,
        "grantor_user_id": row.grantor_user_id,
        "grantor_username": row.grantor_username,
        "grantee_user_id": row.grantee_user_id,
        "grantee_username": row.grantee_username,
        "expires_at": _iso(row.expires_at),
        "revoked_at": _iso(row.revoked_at),
        "revoked_by_user_id": row.revoked_by_user_id,
        "consumed_at": _iso(row.consumed_at),
        "consumed_job_id": row.consumed_job_id,
        "created_at": _iso(row.created_at),
    }


def _review_to_dict(row: RestoredSuperadminReview) -> dict[str, Any]:
    return {
        "id": row.id,
        "space_id": row.space_id,
        "user_id": row.user_id,
        "username": row.username,
        "status": row.status,
        "reviewed_by_user_id": row.reviewed_by_user_id,
        "reviewed_at": _iso(row.reviewed_at),
        "created_at": _iso(row.created_at),
    }


# ---------------------------------------------------------------------------
# 审计（失败不影响主流程）
# ---------------------------------------------------------------------------


def write_control_audit(
    *,
    action: str,
    target_type: str,
    target_id: Optional[str] = None,
    detail: Any = None,
    actor_user_id: Optional[int] = None,
    actor_username: Optional[str] = None,
    actor_space_id: Optional[str] = None,
    ip_address: Optional[str] = None,
    db: Optional[Session] = None,
) -> None:
    """写 control_audit_logs。给了 db 就随调用方事务一起提交，否则独立提交。"""
    if detail is None:
        detail_str = "{}"
    elif isinstance(detail, str):
        detail_str = detail
    else:
        try:
            detail_str = json.dumps(detail, ensure_ascii=False, default=str)
        except Exception:  # noqa: BLE001 - 审计详情序列化失败不得阻断请求  # nosec:swallow - 容错分支按设计降级，不阻断主流程
            detail_str = "{}"
    row = ControlAuditLog(
        action=action,
        target_type=target_type,
        target_id=str(target_id) if target_id is not None else None,
        detail=detail_str,
        actor_user_id=actor_user_id,
        actor_username=actor_username,
        actor_space_id=actor_space_id,
        ip_address=ip_address,
    )
    if db is not None:
        db.add(row)
        db.flush()
        return
    try:
        with control_session() as session:
            session.add(row)
            session.commit()
    except Exception:  # noqa: BLE001 - 审计写入失败只告警
        logger.warning("写入控制面审计失败: action=%s", action, exc_info=True)


def _audit_best_effort(db: Session, **kwargs: Any) -> None:
    """同事务写控制面审计；审计通道故障只告警，不得阻断状态落库。

    审计写入失败若让整个状态事务回滚，作业会卡在 pending/activating，
    补偿清理也做不掉——这正是「审计写入失败」必须兜住的失败路径。
    """
    try:
        write_control_audit(db=db, **kwargs)
    except (SQLAlchemyError, OSError, RuntimeError, ValueError):
        logger.warning("写入控制面审计失败（不阻断状态落库: %s）", kwargs.get("action"), exc_info=True)


def _audit_space_event(
    action: str,
    *,
    user_id: Optional[int] = None,
    username: Optional[str] = None,
    resource_type: str = "space_restore",
    resource_id: Optional[Any] = None,
    details: Optional[dict[str, Any]] = None,
    space_id: Optional[str] = None,
    level: Optional[str] = None,
) -> None:
    """最佳努力写入指定空间的业务审计（默认沿用当前空间上下文）。"""
    try:
        from app.utils.audit_logger import AuditLevel, AuditLogger

        kwargs: dict[str, Any] = {
            "action": action,
            "user_id": user_id,
            "username": username,
            "resource_type": resource_type,
            "resource_id": str(resource_id) if resource_id is not None else None,
            "details": details or {},
        }
        if level is not None:
            kwargs["level"] = getattr(AuditLevel, str(level).upper(), AuditLevel.INFO)
        ctx = current_space(space_id) if space_id else nullcontext()
        with ctx:
            AuditLogger.log_safely(**kwargs)
    except Exception:  # noqa: BLE001 - 业务审计失败不得影响主流程
        logger.warning("写入数据空间审计失败: action=%s", action, exc_info=True)


# ---------------------------------------------------------------------------
# 恢复锁
# ---------------------------------------------------------------------------


def _job_is_stale(holder: RestoreJob, now: datetime) -> bool:
    reference = holder.updated_at or holder.started_at or holder.created_at
    if reference is None:
        return False
    try:
        reference = _as_naive_utc(reference)
        return (now - reference) > timedelta(hours=RESTORE_STALE_HOURS)
    except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常  # nosec:swallow - 容错分支按设计降级，不阻断主流程
        return False


def _claim_restore_lock(db: Session, job_id: str) -> bool:
    """抢占控制面恢复互斥锁；已有活跃任务时返回 False。"""
    now = utcnow()
    lock = db.get(RestoreLock, RESTORE_LOCK_NAME)
    if lock is None:
        db.add(
            RestoreLock(
                lock_name=RESTORE_LOCK_NAME,
                holder_job_id=job_id,
                acquired_at=now,
            )
        )
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            return False
        return True
    holder_id = lock.holder_job_id
    if holder_id == job_id:
        return True
    if holder_id is not None:
        holder = db.get(RestoreJob, holder_id)
        if holder is not None and holder.status in ACTIVE_JOB_STATUSES:
            if not _job_is_stale(holder, now):
                return False
            holder.status = "failed"
            holder.error_code = "RESTORE_INTERRUPTED"
            holder.error_message = "恢复任务已中断，请重新发起恢复"
            holder.finished_at = now
            db.flush()
        elif holder is None or holder.status == "failed":
            pass
    if holder_id is None:
        stmt = (
            update(RestoreLock)
            .where(
                RestoreLock.lock_name == RESTORE_LOCK_NAME,
                RestoreLock.holder_job_id.is_(None),
            )
            .values(holder_job_id=job_id, acquired_at=now)
        )
    else:
        stmt = (
            update(RestoreLock)
            .where(
                RestoreLock.lock_name == RESTORE_LOCK_NAME,
                RestoreLock.holder_job_id == holder_id,
            )
            .values(holder_job_id=job_id, acquired_at=now)
        )
    result = db.execute(stmt.execution_options(synchronize_session=False))
    if cast(Any, result).rowcount == 1:
        db.expire(lock)
        return True
    return False


def _release_restore_lock(job_id: str) -> None:
    try:
        with control_session() as db:
            db.execute(
                update(RestoreLock)
                .where(
                    RestoreLock.lock_name == RESTORE_LOCK_NAME,
                    RestoreLock.holder_job_id == job_id,
                )
                .values(holder_job_id=None, acquired_at=None)
                .execution_options(synchronize_session=False)
            )
            db.commit()
    except Exception:  # noqa: BLE001 - 释放失败只记录，锁可由过期清理
        logger.exception("释放恢复锁失败: job=%s", job_id)


def _set_job_fields(job_id: str, **fields: Any) -> None:
    with control_session() as db:
        job = db.get(RestoreJob, job_id)
        if job is None:
            return
        for key, value in fields.items():
            setattr(job, key, value)
        db.commit()


def precheck_restore_request(
    actor: Any, *, grant_id: Optional[Any] = None, actor_space_id: Optional[str] = None
) -> None:
    """只读前置校验：在写盘（上传流）或密码确认之前拒绝无权限的请求。

    不消费预授权，不写入任何记录；真正受理仍由 ``_create_job_record`` 在
    控制面事务中重新校验并原子消费。
    """
    _require_default_space(actor_space_id)
    if is_local_super_admin(actor):
        return
    normalized = "" if grant_id is None else str(grant_id).strip()
    if not normalized:
        raise SpaceRestoreError("RESTORE_FORBIDDEN", None, 403)
    with control_session() as db:
        row = db.get(RestoreAuthorization, normalized)
        now = utcnow()
        if (
            row is None
            or row.grantee_user_id != int(getattr(actor, "id", 0) or 0)
            or row.revoked_at is not None
            or row.consumed_at is not None
            or row.expires_at is None
            or _as_naive_utc(row.expires_at) <= now
        ):
            raise SpaceRestoreError("RESTORE_AUTHZ_INVALID", None, 403)


def _pii_metadata_valid(info: dict[str, Any]) -> bool:
    """备份元数据是否携带自洽的 PII 密钥（只比对指纹，不返回/记录任何密钥材料）。"""
    from app.core.pii_crypto import _fingerprint_of

    secret = info.get("pii_key_secret")
    declared = info.get("key_fingerprint")
    if not isinstance(secret, str) or not secret.strip():
        return False
    if not isinstance(declared, str) or not declared.strip():
        return False
    return _fingerprint_of(secret.strip()) == declared.strip()


def precheck_backup_file(
    actor: Any,
    backup_filename: str,
    *,
    grant_id: Optional[Any] = None,
    actor_space_id: Optional[str] = None,
) -> dict[str, Any]:
    """恢复前只读预检：仅返回布尔提示。

    安全约束（评审要求）：
    - **只读**：不写库、不建作业、不改空间/作业状态、不写审计、不落任何文件；
    - **最小信息**：只返回 ``available / encrypted / pii_key_valid`` 三个提示，
      不含指纹、路径、密钥、口令等任何材料；
    - **仅授权者**：默认空间本地超管或持有有效恢复预授权的账号（其余 403，
      不泄露备份存在与否）；
    - **不接收/不记录口令、密钥或口令比对结果**：本函数签名没有口令参数，
      也不写任何日志/审计详情。
    """
    precheck_restore_request(actor, grant_id=grant_id, actor_space_id=actor_space_id)
    from app.services.backup_origin import read_backup_info
    from app.services.backup_service import BackupService

    filename = validate_backup_filename(backup_filename)
    source = get_space_paths(DEFAULT_SPACE_ID).backups / filename
    result: dict[str, Any] = {
        "available": False,
        "encrypted": False,
        "pii_key_valid": None,
    }
    if not source.is_file():
        return result
    result["available"] = True
    result["encrypted"] = BackupService._is_encrypted(str(source))
    if result["encrypted"]:
        # 未解密无法读取元数据；预检不接收口令 → 以 null 表示"未知"
        return result
    info = read_backup_info(str(source))
    if not info:
        return result
    result["pii_key_valid"] = _pii_metadata_valid(info)
    return result


def _validate_authorization(
    db: Session, grant_id: Optional[str], user_id: int, job_id: str
) -> RestoreAuthorization:
    """校验并消费预授权（同一控制面事务内）。"""
    if grant_id is None or str(grant_id).strip() == "":
        raise SpaceRestoreError("RESTORE_AUTHZ_INVALID", None, 403)
    normalized = str(grant_id).strip()
    row = db.get(RestoreAuthorization, normalized)
    now = utcnow()
    if row is None:
        raise SpaceRestoreError("RESTORE_AUTHZ_INVALID", None, 403)
    if row.grantee_user_id != user_id:
        raise SpaceRestoreError("RESTORE_AUTHZ_INVALID", None, 403)
    if row.revoked_at is not None or row.consumed_at is not None:
        raise SpaceRestoreError("RESTORE_AUTHZ_INVALID", None, 403)
    if row.expires_at is None or _as_naive_utc(row.expires_at) <= now:
        raise SpaceRestoreError("RESTORE_AUTHZ_INVALID", None, 403)
    row.consumed_at = now
    row.consumed_job_id = job_id
    return row


# ---------------------------------------------------------------------------
# 受理：创建恢复作业
# ---------------------------------------------------------------------------


def _create_job_record(
    actor: Any,
    *,
    display_name: Optional[str],
    backup_filename: str,
    grant_id: Optional[Any],
    require_existing_file: bool,
    ip_address: Optional[str],
    actor_space_id: Optional[str],
    password: Optional[str],
    upload_path: Optional[str],
) -> dict[str, Any]:
    _require_default_space(actor_space_id)
    local_admin = is_local_super_admin(actor)
    if not local_admin and (grant_id is None or str(grant_id).strip() == ""):
        raise SpaceRestoreError("RESTORE_FORBIDDEN", None, 403)
    display = clean_display_name(display_name)
    safe_name = validate_backup_filename(backup_filename)
    job_id = uuid.uuid4().hex
    target_space_id = "sp_" + secrets.token_hex(8)

    if require_existing_file:
        backup_path = get_space_paths(DEFAULT_SPACE_ID).backups / safe_name
        if not backup_path.is_file():
            raise SpaceRestoreError("BACKUP_NOT_FOUND", None, 404)

    actor_id = int(getattr(actor, "id", 0) or 0)
    actor_username = str(getattr(actor, "username", "") or "")
    with control_session() as db:
        if not _claim_restore_lock(db, job_id):
            raise SpaceRestoreError("RESTORE_IN_PROGRESS", None, 409)
        auth_row: Optional[RestoreAuthorization] = None
        if grant_id is not None or not local_admin:
            auth_row = _validate_authorization(db, grant_id, actor_id, job_id)
        job = RestoreJob(
            id=job_id,
            target_space_id=target_space_id,
            display_name=display,
            backup_filename=safe_name,
            backup_sha256=None,
            status="pending",
            requested_by_user_id=actor_id,
            requested_by_username=actor_username,
            authorization_id=auth_row.id if auth_row is not None else None,
        )
        db.add(job)
        db.flush()
        write_control_audit(
            action="space_restore_requested",
            target_type="restore_job",
            target_id=job_id,
            detail={
                "backup_filename": safe_name,
                "target_space_id": target_space_id,
                "authorization_id": auth_row.id if auth_row is not None else None,
            },
            actor_user_id=actor_id,
            actor_username=actor_username,
            actor_space_id=DEFAULT_SPACE_ID,
            ip_address=ip_address,
            db=db,
        )
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise SpaceRestoreError("RESTORE_IN_PROGRESS", None, 409) from None
        data = _job_to_dict(job)

    _PENDING_OPTIONS[job_id] = {"password": password, "upload_path": upload_path}
    _audit_space_event(
        "space_restore_requested",
        user_id=actor_id,
        username=actor_username,
        resource_id=job_id,
        details={
            "job_id": job_id,
            "target_space_id": target_space_id,
            "backup_filename": safe_name,
        },
        space_id=DEFAULT_SPACE_ID,
    )
    return data


def create_restore_job(
    actor: Any,
    *,
    display_name: Optional[str] = None,
    backup_filename: str,
    grant_id: Optional[Any] = None,
    require_existing_file: bool = True,
    ip_address: Optional[str] = None,
    actor_space_id: Optional[str] = None,
    password: Optional[str] = None,
    upload_path: Optional[str] = None,
) -> dict[str, Any]:
    """从默认空间备份目录里的既有备份创建恢复作业（同步受理）。"""
    return _create_job_record(
        actor,
        display_name=display_name,
        backup_filename=backup_filename,
        grant_id=grant_id,
        require_existing_file=require_existing_file,
        ip_address=ip_address,
        actor_space_id=actor_space_id,
        password=password,
        upload_path=upload_path,
    )


def register_uploaded_job(
    actor: Any,
    *,
    display_name: Optional[str] = None,
    backup_filename: str,
    grant_id: Optional[Any] = None,
    ip_address: Optional[str] = None,
    actor_space_id: Optional[str] = None,
    password: Optional[str] = None,
    upload_path: Optional[str] = None,
) -> dict[str, Any]:
    """上传恢复：创建作业（不校验默认备份目录中存在该文件）。"""
    return _create_job_record(
        actor,
        display_name=display_name,
        backup_filename=backup_filename,
        grant_id=grant_id,
        require_existing_file=False,
        ip_address=ip_address,
        actor_space_id=actor_space_id,
        password=password,
        upload_path=upload_path,
    )


def fail_restore_job(
    job_id: str,
    error_code: str = "RESTORE_UPLOAD_FAILED",
    error_message: Optional[str] = None,
    *,
    cleanup_staging: bool = True,
    release_lock: bool = True,
) -> None:
    """上传失败等场景将 pending 作业置为 failed 并释放锁。"""
    message = error_message or ERROR_MESSAGES.get(error_code, "恢复任务失败")
    now = utcnow()
    try:
        with control_session() as db:
            job = db.get(RestoreJob, job_id)
            if job is not None and job.status in ACTIVE_JOB_STATUSES:
                job.status = "failed"
                job.error_code = error_code
                job.error_message = message
                job.finished_at = now
                if job.started_at is None:
                    job.started_at = now
                # 审计失败不得回滚失败状态（否则作业永久卡 pending）
                _audit_best_effort(
                    db,
                    action="space_restore_failed",
                    target_type="restore_job",
                    target_id=job_id,
                    detail={"error_code": error_code},
                    actor_user_id=job.requested_by_user_id,
                    actor_username=job.requested_by_username,
                    actor_space_id=DEFAULT_SPACE_ID,
                )
                db.commit()
    except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常
        logger.exception("标记恢复作业失败异常: job=%s", job_id)
    if cleanup_staging:
        try:
            shutil.rmtree(get_staging_dir(job_id), ignore_errors=True)
        except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常
            logger.warning("清理恢复暂存目录失败: job=%s", job_id, exc_info=True)
    if release_lock:
        _release_restore_lock(job_id)


# ---------------------------------------------------------------------------
# 备份包解压 / 校验
# ---------------------------------------------------------------------------


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_zip_member(info: zipfile.ZipInfo) -> None:
    raw_name = info.filename or ""
    name = raw_name.replace("\\", "/")
    if "\x00" in name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise SpaceRestoreError("BACKUP_ZIP_UNSAFE", None, 400)
    parts = [part for part in name.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise SpaceRestoreError("BACKUP_ZIP_UNSAFE", None, 400)
    mode = (info.external_attr >> 16) & 0o170000
    if mode == stat.S_IFLNK:
        raise SpaceRestoreError("BACKUP_ZIP_UNSAFE", None, 400)
    if mode and mode not in (stat.S_IFREG, stat.S_IFDIR):
        raise SpaceRestoreError("BACKUP_ZIP_UNSAFE", None, 400)


def _extract_backup_zip(zip_path: str, extract_dir: Path, spaces_root: Path) -> int:
    try:
        zf = zipfile.ZipFile(zip_path, "r")
    except (zipfile.BadZipFile, OSError):
        raise SpaceRestoreError("BACKUP_ZIP_INVALID", None, 400) from None
    with zf:
        total = 0
        compressed = 0
        for info in zf.infolist():
            _validate_zip_member(info)
            total += max(int(getattr(info, "file_size", 0) or 0), 0)
            compressed += max(int(getattr(info, "compress_size", 0) or 0), 0)
        if total > MAX_UNCOMPRESSED_BYTES:
            raise SpaceRestoreError("BACKUP_TOO_LARGE", None, 400)
        if total > max(COMPRESSION_RATIO_MIN_BYTES, compressed * MAX_COMPRESSION_RATIO):
            raise SpaceRestoreError("BACKUP_TOO_LARGE", None, 400)
        try:
            free = shutil.disk_usage(str(spaces_root)).free
        except OSError:
            free = None
        if free is not None and free < int(total * 1.2) + MIN_FREE_MARGIN_BYTES:
            raise SpaceRestoreError("RESTORE_DISK_FULL", None, 507)
        extract_dir.mkdir(parents=True, exist_ok=True)
        try:
            zf.extractall(extract_dir)
        except Exception:  # noqa: BLE001 - 损坏/CRC 错误统一映射
            logger.exception("解压备份包失败")
            raise SpaceRestoreError("BACKUP_ZIP_INVALID", None, 400) from None
        return total


def _check_sqlite_integrity(db_path: Path) -> None:
    try:
        conn = sqlite3.connect(str(db_path), timeout=30)
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            if not row or str(row[0]).strip().lower() != "ok":
                raise SpaceRestoreError("BACKUP_INTEGRITY_FAILED", None, 400)
            violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise SpaceRestoreError("BACKUP_INTEGRITY_FAILED", None, 400)
        finally:
            conn.close()
    except SpaceRestoreError:
        raise
    except sqlite3.Error:
        logger.exception("备份数据库完整性检查异常")
        raise SpaceRestoreError("BACKUP_INTEGRITY_FAILED", None, 400) from None


def _verify_restored_audit_v2_chain(db_path: Path) -> None:
    """恢复切换前校验新审计哈希链（流式读取，避免大表全量入内存）。

    读取/缺表等异常统一映射为 ``BACKUP_AUDIT_CHAIN_BROKEN``（fail-closed），
    不把底层数据库异常泄漏成通用 ``RESTORE_FAILED``。
    """
    from app.core.audit_v2 import verify_chain
    from app.models.audit_v2 import AuditLogV2

    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with Session(engine) as check_session:
            statement = (
                select(AuditLogV2)
                .order_by(AuditLogV2.id.asc())
                .execution_options(yield_per=500)
            )
            rows = check_session.execute(statement).scalars()
            ok, _broken_id = verify_chain(rows)
    except (SQLAlchemyError, sqlite3.DatabaseError, OSError):
        logger.warning("恢复前审计哈希链读取失败: %s", db_path, exc_info=True)
        raise SpaceRestoreError("BACKUP_AUDIT_CHAIN_BROKEN", None, 400) from None
    finally:
        engine.dispose()
    if not ok:
        raise SpaceRestoreError("BACKUP_AUDIT_CHAIN_BROKEN", None, 400)


def _read_schema_revision(db_path: Path) -> Optional[str]:
    try:
        conn = sqlite3.connect(str(db_path), timeout=30)
        try:
            rows = conn.execute("SELECT version_num FROM alembic_version").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    if not rows or rows[0][0] is None:
        return None
    return str(rows[0][0])


def _migrate_staging_database(db_path: Path) -> str:
    revision = _read_schema_revision(db_path)
    if not revision:
        raise SpaceRestoreError("BACKUP_SCHEMA_UNSUPPORTED", None, 400)
    backend_root = Path(__file__).resolve().parents[2]
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        cfg = Config(str(backend_root / "alembic.ini"))
        cfg.set_main_option("script_location", str(backend_root / "alembic"))
        script = ScriptDirectory.from_config(cfg)
        heads = script.get_heads()
        known = {rev.revision for rev in script.walk_revisions()}
    except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常
        logger.exception("读取 Alembic 版本信息失败")
        raise SpaceRestoreError("BACKUP_SCHEMA_UNSUPPORTED", None, 400) from None
    if len(heads) != 1:
        raise SpaceRestoreError("BACKUP_SCHEMA_UNSUPPORTED", None, 400)
    head = heads[0]
    if revision == head:
        return head
    if revision not in known:
        raise SpaceRestoreError("BACKUP_SCHEMA_UNSUPPORTED", None, 400)
    cfg.set_main_option("alembic.url_override", "sqlite:///" + db_path.as_posix())
    try:
        # Linux/CI 的 mypy 不把 command 识别为 alembic 包属性（Windows 本地可识别，
        # 运行时也确为可用子模块）；此处为跨平台静态检查假阳性做定向忽略。
        from alembic import command as alembic_command  # type: ignore[attr-defined]

        alembic_command.upgrade(cfg, "head")
    except Exception:  # noqa: BLE001 - 迁移失败统一映射
        logger.exception("暂存数据库版本升级失败")
        raise SpaceRestoreError("BACKUP_SCHEMA_UNSUPPORTED", None, 400) from None
    if _read_schema_revision(db_path) != head:
        raise SpaceRestoreError("BACKUP_SCHEMA_UNSUPPORTED", None, 400)
    return head


def _read_backup_info(extract_dir: Path) -> Optional[dict[str, Any]]:
    path = extract_dir / "backup_info.json"
    try:
        if not path.is_file() or path.stat().st_size > MAX_BACKUP_INFO_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 缺失/损坏统一视为无 PII 元数据  # nosec:swallow - 容错分支按设计降级，不阻断主流程
        return None
    return data if isinstance(data, dict) else None


def _install_pii_key(info: Optional[dict[str, Any]], stage_dir: Path) -> str:
    from app.core.pii_crypto import _fingerprint_of

    secret = info.get("pii_key_secret") if isinstance(info, dict) else None
    declared = info.get("key_fingerprint") if isinstance(info, dict) else None
    if (
        not isinstance(secret, str)
        or not secret.strip()
        or not isinstance(declared, str)
        or not declared.strip()
    ):
        raise SpaceRestoreError("BACKUP_PII_KEY_MISSING", None, 400)
    secret = secret.strip()
    declared = declared.strip()
    if _fingerprint_of(secret) != declared:
        raise SpaceRestoreError("BACKUP_PII_KEY_MISMATCH", None, 400)
    key_path = stage_dir / "keys" / "pii.key"
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.write_text(secret, encoding="utf-8")
    try:
        os.chmod(key_path, 0o600)
        os.chmod(key_path.parent, 0o700)
    except OSError:
        logger.warning("设置恢复空间密钥文件权限失败（继续）", exc_info=True)
    return declared


def _disable_restored_superadmins(db_path: Path) -> list[tuple[int, str]]:
    """把恢复库里的超管全部停用，并返回待复核列表。"""
    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
        if not {"id", "username", "role"}.issubset(columns):
            raise SpaceRestoreError("BACKUP_SCHEMA_UNSUPPORTED", None, 400)
        superuser_col = ", is_superuser" if "is_superuser" in columns else ", 0"
        rows = conn.execute(
            "SELECT id, username, role, is_active" + superuser_col + " FROM users"  # nosec B608 - 列名白名单二选一，无外部输入
        ).fetchall()
        flagged: list[tuple[int, str]] = []
        for user_id, username, role, is_active, is_superuser in rows:
            if normalize_role(role) == "super_admin" or bool(is_superuser):
                flagged.append((int(user_id), str(username)))
                if is_active:
                    conn.execute(
                        "UPDATE users SET is_active = 0 WHERE id = ?", (user_id,)
                    )
        conn.commit()
        return flagged
    finally:
        conn.close()


def _pick_shadow_username(db: Session, source_user_id: int) -> str:
    from app.models.user import User

    base = f"{SHADOW_PREFIX}{int(source_user_id)}"
    candidate = base
    suffix = 1
    while (
        db.query(User.id).filter(User.username == candidate).first() is not None
    ):
        suffix += 1
        candidate = f"{base}_{suffix}"
    return candidate


def _default_space_super_admins() -> list[tuple[int, str]]:
    from app.models.user import User

    result: list[tuple[int, str]] = []
    with space_session(DEFAULT_SPACE_ID) as db:
        users = db.query(User).filter(User.is_active == True).all()  # noqa: E712
        for user in users:
            if normalize_role(getattr(user, "role", None)) == "super_admin" or bool(
                getattr(user, "is_superuser", False)
            ):
                result.append((int(cast(int, user.id)), str(user.username or "")))
    return result


def _create_shadow_admins(db_path: Path) -> list[tuple[int, int]]:
    """为默认空间全部活跃超管在恢复库中建本地影子超管（随机不可知口令）。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.core.security import hash_password
    from app.services.user_service import UserService

    admins = _default_space_super_admins()
    if not admins:
        return []
    engine = create_engine(
        "sqlite:///" + db_path.as_posix(), connect_args={"check_same_thread": False}
    )
    session_factory = sessionmaker(bind=engine)
    links: list[tuple[int, int]] = []
    try:
        with session_factory() as sdb:
            svc = UserService(sdb)
            for source_id, _source_username in admins:
                username = _pick_shadow_username(sdb, source_id)
                shadow = svc.create_user_with_password_hash(
                    username,
                    hash_password(secrets.token_urlsafe(48)),
                    role="super_admin",
                    data_scope="all",
                    full_name="本地超管（恢复空间）",
                    must_change_password=False,
                    commit=False,
                )
                sdb.flush()
                if shadow is None or getattr(shadow, "id", None) is None:
                    raise SpaceRestoreError("RESTORE_FAILED", None, 500)
                links.append((int(shadow.id), int(source_id)))
            sdb.commit()
    finally:
        engine.dispose()
    return links


def _checkpoint_database(db_path: Path) -> None:
    """保证暂存库 WAL 已落盘并移除 sidecar 文件。"""
    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(db_path) + suffix)
        if sidecar.exists():
            try:
                sidecar.unlink()
            except OSError:
                logger.warning("移除暂存数据库 sidecar 失败: %s", sidecar.name,
                               exc_info=True)


# ---------------------------------------------------------------------------
# 校验流水线
# ---------------------------------------------------------------------------


def _run_validation(
    job: dict[str, Any], password: Optional[str], upload_path: Optional[str]
) -> tuple[PreparedRestore, Path]:
    from app.services.backup_service import BackupService

    job_id = str(job["id"])
    target_space_id = str(job["target_space_id"])
    spaces_root = _spaces_root()
    staging = spaces_root / ".staging" / job_id
    staging.mkdir(parents=True, exist_ok=True)
    extract = staging / "extract"
    stage_dir = staging / "stage"
    decrypted_path: Optional[str] = None

    _set_job_fields(
        job_id,
        status="staging",
        started_at=utcnow(),
        error_code=None,
        error_message=None,
    )
    if upload_path:
        source = Path(upload_path)
        if not source.is_file():
            raise SpaceRestoreError("BACKUP_NOT_FOUND", None, 404)
    else:
        source = get_space_paths(DEFAULT_SPACE_ID).backups / str(
            job["backup_filename"]
        )
        if not source.is_file():
            raise SpaceRestoreError("BACKUP_NOT_FOUND", None, 404)

    backup_sha256 = _sha256_file(source)
    _set_job_fields(job_id, backup_sha256=backup_sha256)

    try:
        zpath = str(source)
        if BackupService._is_encrypted(zpath):
            if not password:
                raise SpaceRestoreError("BACKUP_ENCRYPTED", None, 400)
            try:
                decrypted_path = BackupService._decrypt_to_temp(zpath, password)
            except Exception:  # noqa: BLE001 - 密码错误/损坏统一映射
                raise SpaceRestoreError("BACKUP_PASSWORD_INVALID", None, 400) from None
            zpath = decrypted_path

        _set_job_fields(job_id, status="validating")
        if extract.exists():
            shutil.rmtree(extract, ignore_errors=True)
        _extract_backup_zip(zpath, extract, spaces_root)

        found = BackupService._locate_backup_db(str(extract))
        if not found:
            raise SpaceRestoreError("BACKUP_INCOMPLETE", None, 400)

        if stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)
        for name in ("database", "uploads", "exports", "cache", "backups", "keys"):
            (stage_dir / name).mkdir(parents=True, exist_ok=True)
        db_path = stage_dir / "database" / "rural_revitalization.db"
        shutil.copy2(found, db_path)
        uploads_src = extract / "uploads"
        if uploads_src.is_dir():
            shutil.copytree(
                uploads_src, stage_dir / "uploads", dirs_exist_ok=True
            )

        _check_sqlite_integrity(db_path)
        schema_revision = _migrate_staging_database(db_path)
        _check_sqlite_integrity(db_path)
        _verify_restored_audit_v2_chain(db_path)

        info = _read_backup_info(extract)
        pii_fingerprint = _install_pii_key(info, stage_dir)
        reviews = _disable_restored_superadmins(db_path)
        shadow_links = _create_shadow_admins(db_path)
        _checkpoint_database(db_path)

        prepared = PreparedRestore(
            job_id=job_id,
            target_space_id=target_space_id,
            display_name=str(job.get("display_name") or DEFAULT_DISPLAY_NAME),
            backup_filename=str(job.get("backup_filename") or ""),
            schema_revision=schema_revision,
            pii_fingerprint=pii_fingerprint,
            shadow_links=shadow_links,
            reviews=reviews,
            backup_sha256=backup_sha256,
            requested_by_user_id=job.get("requested_by_user_id"),
            requested_by_username=job.get("requested_by_username"),
            authorization_id=job.get("authorization_id"),
        )
        return prepared, stage_dir
    finally:
        if decrypted_path:
            try:
                os.remove(decrypted_path)
            except OSError:
                logger.warning("清理解密临时备份失败", exc_info=True)


# ---------------------------------------------------------------------------
# 激活 / 回滚
# ---------------------------------------------------------------------------


def _control_database_path() -> Path:
    url = get_control_engine().url
    database = getattr(url, "database", None)
    if not database:
        raise SpaceRestoreError("RESTORE_ACTIVATION_FAILED", None, 500)
    return Path(database)


def _snapshot_control_database(job_id: str) -> Path:
    ctrl_path = _control_database_path()
    snapshot_dir = ctrl_path.parent / "snapshots"
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(snapshot_dir, 0o700)
    except OSError:
        pass
    snapshot_path = snapshot_dir / f"pre-restore-{job_id}.db"
    src = sqlite3.connect(str(ctrl_path), timeout=30)
    try:
        dst = sqlite3.connect(str(snapshot_path))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    try:
        os.chmod(snapshot_path, 0o600)
    except OSError:
        pass
    return snapshot_path


def _commit_activation_intent(prep: PreparedRestore) -> None:
    """先在控制面提交 activating 意图（空间、映射、复核、PII 元数据）。"""
    now = utcnow()
    with control_session() as db:
        try:
            db.add(
                Space(
                    id=prep.target_space_id,
                    display_name=prep.display_name,
                    status="activating",
                    is_default=0,
                    storage_key=prep.target_space_id,
                    schema_revision=prep.schema_revision,
                    restored_from_backup_name=prep.backup_filename,
                    restored_from_backup_sha256=prep.backup_sha256,
                    created_by_user_id=prep.requested_by_user_id,
                )
            )
            for shadow_user_id, source_user_id in prep.shadow_links:
                db.add(
                    SpaceLocalAdmin(
                        space_id=prep.target_space_id,
                        user_id=shadow_user_id,
                        source_space_id=DEFAULT_SPACE_ID,
                        source_user_id=source_user_id,
                    )
                )
            for user_id, username in prep.reviews:
                db.add(
                    RestoredSuperadminReview(
                        space_id=prep.target_space_id,
                        user_id=user_id,
                        username=username,
                        status="pending",
                    )
                )
            db.add(
                SpacePiiKey(
                    space_id=prep.target_space_id,
                    key_fingerprint=prep.pii_fingerprint,
                    key_file_relpath="keys/pii.key",
                )
            )
            job = db.get(RestoreJob, prep.job_id)
            if job is not None:
                job.status = "activating"
                job.updated_at = now
                if job.started_at is None:
                    job.started_at = now
                job.error_code = None
                job.error_message = None
            write_control_audit(
                action="space_restore_activating",
                target_type="restore_job",
                target_id=prep.job_id,
                detail={
                    "space_id": prep.target_space_id,
                    "job_id": prep.job_id,
                    "backup_filename": prep.backup_filename,
                },
                actor_user_id=prep.requested_by_user_id,
                actor_username=prep.requested_by_username,
                actor_space_id=DEFAULT_SPACE_ID,
                db=db,
            )
            db.commit()
        except Exception:
            db.rollback()
            raise


def _finalize_activation(prep: PreparedRestore) -> None:
    """启动校验通过后的最终成功事务：空间 active、作业 completed。"""
    now = utcnow()
    with control_session() as db:
        try:
            space = db.get(Space, prep.target_space_id)
            if space is None or space.status != "activating":
                raise SpaceRestoreError("RESTORE_ACTIVATION_FAILED", None, 500)
            space.status = "active"
            space.updated_at = now
            job = db.get(RestoreJob, prep.job_id)
            if job is not None:
                job.status = "completed"
                job.finished_at = now
                job.error_code = None
                job.error_message = None
                job.updated_at = now
            write_control_audit(
                action="space_restore_completed",
                target_type="restore_job",
                target_id=prep.job_id,
                detail={
                    "space_id": prep.target_space_id,
                    "job_id": prep.job_id,
                    "backup_filename": prep.backup_filename,
                },
                actor_user_id=prep.requested_by_user_id,
                actor_username=prep.requested_by_username,
                actor_space_id=DEFAULT_SPACE_ID,
                db=db,
            )
            db.commit()
        except Exception:
            db.rollback()
            raise
    invalidate_space_cache(prep.target_space_id)


def _compensate_activation(
    job_id: str,
    target_space_id: str,
    code: str,
    message: str,
    *,
    backup_filename: Optional[str] = None,
    requested_by_user_id: Optional[int] = None,
    requested_by_username: Optional[str] = None,
) -> bool:
    """定向补偿事务：删除空间关联行、隔离目录、作业标 failed（保留审计）。

    绝不覆盖在线控制面；补偿事务本身失败时保留 activating 状态，由启动对账
    在下次启动时继续处理。
    """
    from app.core.space_lifecycle import quarantine_space_directory

    now = utcnow()
    try:
        dispose_space_engine(target_space_id)
    except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常
        logger.warning("释放恢复失败空间引擎异常: space=%s", target_space_id, exc_info=True)
    try:
        invalidate_space_cache(target_space_id)
    except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常
        logger.warning("清理恢复失败空间缓存异常", exc_info=True)
    quarantine_space_directory(job_id, target_space_id)
    try:
        with control_session() as db:
            db.execute(delete(SpaceLocalAdmin).where(SpaceLocalAdmin.space_id == target_space_id))
            db.execute(
                delete(RestoredSuperadminReview).where(
                    RestoredSuperadminReview.space_id == target_space_id
                )
            )
            db.execute(delete(SpacePiiKey).where(SpacePiiKey.space_id == target_space_id))
            db.execute(delete(Space).where(Space.id == target_space_id))
            job = db.get(RestoreJob, job_id)
            if job is not None:
                backup_filename = backup_filename or job.backup_filename
                requested_by_user_id = (
                    requested_by_user_id
                    if requested_by_user_id is not None
                    else job.requested_by_user_id
                )
                requested_by_username = requested_by_username or job.requested_by_username
                job.status = "failed"
                job.error_code = code
                job.error_message = message
                job.finished_at = now
                job.updated_at = now
                if job.started_at is None:
                    job.started_at = now
            _audit_best_effort(
                db,
                action="space_restore_rolled_back",
                target_type="restore_job",
                target_id=job_id,
                detail={
                    "space_id": target_space_id,
                    "job_id": job_id,
                    "backup_filename": backup_filename,
                    "error_code": code,
                },
                actor_user_id=requested_by_user_id,
                actor_username=requested_by_username,
                actor_space_id=DEFAULT_SPACE_ID,
            )
            db.commit()
        return True
    except Exception:  # noqa: BLE001 - 对账可兜底，不能掩盖主错误
        logger.error("恢复激活补偿事务失败: job=%s", job_id, exc_info=True)
        return False


def _activate_and_start(prep: PreparedRestore, stage_dir: Path) -> None:
    job_id = prep.job_id
    target = prep.target_space_id
    _set_job_fields(job_id, status="snapshotting")
    _snapshot_control_database(job_id)

    target_dir = get_space_paths(target).root
    if target_dir.exists():
        raise SpaceRestoreError("RESTORE_CONFLICT", None, 409)
    try:
        os.rename(stage_dir, target_dir)
    except OSError:
        logger.exception("恢复空间目录激活失败: job=%s", job_id)
        raise SpaceRestoreError("RESTORE_ACTIVATION_FAILED", None, 500) from None

    try:
        _commit_activation_intent(prep)
    except Exception:  # noqa: BLE001 - 提交意图失败即补偿隔离，不返回成功
        logger.exception("恢复空间激活意图提交失败: job=%s", job_id)
        _compensate_activation(
            job_id,
            target,
            "RESTORE_ACTIVATION_FAILED",
            ERROR_MESSAGES["RESTORE_ACTIVATION_FAILED"],
            backup_filename=prep.backup_filename,
            requested_by_user_id=prep.requested_by_user_id,
            requested_by_username=prep.requested_by_username,
        )
        raise SpaceRestoreError("RESTORE_ACTIVATION_FAILED", None, 500) from None

    invalidate_space_cache(target)
    try:
        from app.core.pii_crypto import reset_key_cache

        reset_key_cache()
    except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常
        logger.warning("重置 PII 密钥缓存失败", exc_info=True)

    started = False
    try:
        from app.core.space_lifecycle import start_space

        started = bool(start_space(target, allow_activating=True))
    except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常
        logger.exception("恢复空间启动校验异常: space=%s", target)
        started = False
    if not started:
        _compensate_activation(
            job_id,
            target,
            "RESTORE_SPACE_START_FAILED",
            ERROR_MESSAGES["RESTORE_SPACE_START_FAILED"],
            backup_filename=prep.backup_filename,
            requested_by_user_id=prep.requested_by_user_id,
            requested_by_username=prep.requested_by_username,
        )
        raise SpaceRestoreError("RESTORE_SPACE_START_FAILED", None, 409)

    try:
        _finalize_activation(prep)
    except Exception:  # noqa: BLE001 - 成功事务失败不得对外显示成功
        logger.exception("恢复空间最终激活事务失败: job=%s", job_id)
        try:
            dispose_space_engine(target)
        except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常
            logger.warning("停止未确认激活空间引擎异常", exc_info=True)
        _compensate_activation(
            job_id,
            target,
            "RESTORE_ACTIVATION_FAILED",
            ERROR_MESSAGES["RESTORE_ACTIVATION_FAILED"],
            backup_filename=prep.backup_filename,
            requested_by_user_id=prep.requested_by_user_id,
            requested_by_username=prep.requested_by_username,
        )
        raise SpaceRestoreError("RESTORE_ACTIVATION_FAILED", None, 500) from None


def _finalize_failed(job_id: str, code: str, message: str) -> None:
    now = utcnow()
    try:
        with control_session() as db:
            job = db.get(RestoreJob, job_id)
            if job is None:
                return
            # 补偿事务/对账可能已把作业标为 failed；不要覆盖已完成作业或重复审计。
            if job.status not in ACTIVE_JOB_STATUSES:
                return
            job.status = "failed"
            job.error_code = code
            job.error_message = message
            job.finished_at = now
            job.updated_at = now
            if job.started_at is None:
                job.started_at = now
            _audit_best_effort(
                db,
                action="space_restore_failed",
                target_type="restore_job",
                target_id=job_id,
                detail={
                    "error_code": code,
                    "target_space_id": job.target_space_id,
                    "backup_filename": job.backup_filename,
                },
                actor_user_id=job.requested_by_user_id,
                actor_username=job.requested_by_username,
                actor_space_id=DEFAULT_SPACE_ID,
            )
            db.commit()
            _audit_space_event(
                "space_restore_failed",
                user_id=job.requested_by_user_id,
                username=job.requested_by_username,
                resource_id=job_id,
                details={"job_id": job_id, "error_code": code},
                space_id=DEFAULT_SPACE_ID,
            )
    except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常
        logger.exception("写入恢复失败状态异常: job=%s", job_id)
    finally:
        try:
            shutil.rmtree(get_staging_dir(job_id), ignore_errors=True)
        except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常
            logger.warning("清理恢复暂存目录失败: job=%s", job_id, exc_info=True)
        _release_restore_lock(job_id)


# ---------------------------------------------------------------------------
# 后台执行入口（BackgroundTasks 调用）
# ---------------------------------------------------------------------------


def run_restore_job(
    job_id: str,
    *,
    password: Optional[str] = None,
    upload_path: Optional[str] = None,
) -> None:
    """执行恢复流水线；任何失败都只落在作业记录上，不抛给调用方。"""
    options = _PENDING_OPTIONS.pop(job_id, {})
    if password is None:
        password = options.get("password")
    if upload_path is None:
        upload_path = options.get("upload_path")
    if not _WORKER_LOCK.acquire(timeout=120):
        logger.error("等待恢复执行锁超时: job=%s", job_id)
        return
    try:
        with control_session() as db:
            job = db.get(RestoreJob, job_id)
            if job is None or job.status != "pending":
                return
            job_snapshot = _job_to_dict(job)
        try:
            prepared, stage_dir = _run_validation(job_snapshot, password, upload_path)
            _activate_and_start(prepared, stage_dir)
        except SpaceRestoreError as exc:
            logger.warning("恢复为新空间失败: job=%s code=%s", job_id, exc.code)
            _finalize_failed(job_id, exc.code, exc.message)
            return
        except Exception:  # noqa: BLE001 - 不向调用方泄漏异常细节
            logger.exception("恢复为新空间异常: job=%s", job_id)
            _finalize_failed(job_id, "RESTORE_FAILED", ERROR_MESSAGES["RESTORE_FAILED"])
            return
        _audit_space_event(
            "space_restore_completed",
            user_id=prepared.requested_by_user_id,
            username=prepared.requested_by_username,
            resource_id=prepared.target_space_id,
            details={
                "job_id": job_id,
                "space_id": prepared.target_space_id,
                "backup_filename": prepared.backup_filename,
            },
            space_id=prepared.target_space_id,
        )
        try:
            shutil.rmtree(get_staging_dir(job_id), ignore_errors=True)
        except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常
            logger.warning("清理恢复暂存目录失败: job=%s", job_id, exc_info=True)
        _release_restore_lock(job_id)
    finally:
        _WORKER_LOCK.release()


# ---------------------------------------------------------------------------
# 查询：空间 / 恢复作业
# ---------------------------------------------------------------------------


def list_spaces_view(actor: Any) -> list[dict[str, Any]]:
    _require_local_super_admin(actor)
    try:
        rows = list_spaces()
    except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常
        logger.exception("读取数据空间列表失败")
        raise SpaceRestoreError("RESTORE_FAILED", "读取数据空间列表失败", 500) from None
    result: list[dict[str, Any]] = []
    for space in rows:
        item = _space_to_dict(space)
        if space.id == DEFAULT_SPACE_ID:
            item["is_default"] = True
        result.append(item)
    return result


def _query_job(job_id: str) -> Optional[RestoreJob]:
    with control_session() as db:
        return db.get(RestoreJob, str(job_id))


def list_restore_jobs(
    actor: Any,
    *,
    page: int = 1,
    page_size: int = 50,
    actor_space_id: Optional[str] = None,
) -> tuple[list[dict[str, Any]], int]:
    _require_default_space(actor_space_id)
    local_admin = is_local_super_admin(actor)
    if not local_admin and actor is None:
        raise SpaceRestoreError("RESTORE_FORBIDDEN", None, 403)
    page = max(int(page or 1), 1)
    page_size = min(max(int(page_size or 50), 1), 200)
    actor_id = int(getattr(actor, "id", 0) or 0)
    with control_session() as db:
        query = db.query(RestoreJob)
        if not local_admin:
            query = query.filter(RestoreJob.requested_by_user_id == actor_id)
        total = query.count()
        rows = (
            query.order_by(RestoreJob.created_at.desc(), RestoreJob.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        return [_job_to_dict(row) for row in rows], int(total)


def get_restore_job(
    actor: Any, job_id: str, *, actor_space_id: Optional[str] = None
) -> dict[str, Any]:
    _require_default_space(actor_space_id)
    job = _query_job(job_id)
    if job is None:
        raise SpaceRestoreError("RESTORE_NOT_FOUND", None, 404)
    if not is_local_super_admin(actor):
        actor_id = int(getattr(actor, "id", 0) or 0)
        if job.requested_by_user_id != actor_id:
            raise SpaceRestoreError("RESTORE_FORBIDDEN", "无权查看该恢复作业", 403)
    return _job_to_dict(job)


# ---------------------------------------------------------------------------
# 恢复预授权
# ---------------------------------------------------------------------------


def create_restore_authorization(
    actor: Any,
    *,
    grantee_user_id: Optional[int] = None,
    grantee_username: Optional[str] = None,
    expires_at: datetime,
    db: Optional[Session] = None,
    ip_address: Optional[str] = None,
) -> dict[str, Any]:
    from app.models.user import User

    _require_local_super_admin(actor)
    if grantee_user_id is None and not grantee_username:
        raise SpaceRestoreError("RESTORE_BAD_REQUEST", "请选择被授权用户", 400)
    if not isinstance(expires_at, datetime):
        raise SpaceRestoreError("RESTORE_BAD_REQUEST", "预授权到期时间无效", 400)
    expiry = _as_naive_utc(expires_at)
    now = utcnow()
    if expiry <= now:
        raise SpaceRestoreError("RESTORE_BAD_REQUEST", "预授权到期时间必须晚于当前时间", 400)

    grantee: Any = None
    if db is not None:
        query = db.query(User)
        if grantee_user_id is not None:
            grantee = query.filter(User.id == grantee_user_id).first()
        else:
            grantee = query.filter(User.username == str(grantee_username)).first()
        if grantee is not None and getattr(grantee, "is_active", True) is False:
            grantee = None
    else:
        with space_session(DEFAULT_SPACE_ID) as session:
            query = session.query(User)
            if grantee_user_id is not None:
                grantee = query.filter(User.id == grantee_user_id).first()
            else:
                grantee = query.filter(User.username == str(grantee_username)).first()
            if grantee is not None and getattr(grantee, "is_active", True) is False:
                grantee = None
    if grantee is None:
        raise SpaceRestoreError("RESTORE_BAD_REQUEST", "被授权用户不存在或已停用", 404)

    actor_id = int(getattr(actor, "id", 0) or 0)
    actor_username = str(getattr(actor, "username", "") or "")
    grantee_id = int(grantee.id)
    grantee_name = str(grantee.username)
    authorization = RestoreAuthorization(
        id=uuid.uuid4().hex,
        grantor_user_id=actor_id,
        grantor_username=actor_username,
        grantee_user_id=grantee_id,
        grantee_username=grantee_name,
        expires_at=expiry,
        created_at=now,
    )
    with control_session() as cdb:
        cdb.add(authorization)
        write_control_audit(
            action="restore_authorization_created",
            target_type="restore_authorization",
            target_id=authorization.id,
            detail={
                "grantee_user_id": grantee_id,
                "grantee_username": grantee_name,
                "expires_at": expiry.isoformat(),
            },
            actor_user_id=actor_id,
            actor_username=actor_username,
            actor_space_id=DEFAULT_SPACE_ID,
            ip_address=ip_address,
            db=cdb,
        )
        cdb.commit()
        data = _authorization_to_dict(authorization)

    _audit_space_event(
        "restore_authorization_created",
        user_id=actor_id,
        username=actor_username,
        resource_type="restore_authorization",
        resource_id=authorization.id,
        details={"grantee_user_id": grantee_id, "grantee_username": grantee_name},
        space_id=DEFAULT_SPACE_ID,
    )
    return data


def list_restore_authorizations(actor: Any) -> list[dict[str, Any]]:
    _require_local_super_admin(actor)
    with control_session() as db:
        rows = (
            db.query(RestoreAuthorization)
            .order_by(RestoreAuthorization.created_at.desc())
            .all()
        )
        return [_authorization_to_dict(row) for row in rows]


def revoke_restore_authorization(
    actor: Any, auth_id: str, *, ip_address: Optional[str] = None
) -> dict[str, Any]:
    _require_local_super_admin(actor)
    actor_id = int(getattr(actor, "id", 0) or 0)
    actor_username = str(getattr(actor, "username", "") or "")
    now = utcnow()
    with control_session() as db:
        row = db.get(RestoreAuthorization, str(auth_id))
        if row is None:
            raise SpaceRestoreError("RESTORE_AUTHZ_NOT_FOUND", None, 404)
        if row.revoked_at is None:
            if row.consumed_at is not None:
                raise SpaceRestoreError(
                    "RESTORE_AUTHZ_INVALID", "已使用的恢复预授权无法撤销", 409
                )
            row.revoked_at = now
            row.revoked_by_user_id = actor_id
            write_control_audit(
                action="restore_authorization_revoked",
                target_type="restore_authorization",
                target_id=row.id,
                detail={"grantee_user_id": row.grantee_user_id},
                actor_user_id=actor_id,
                actor_username=actor_username,
                actor_space_id=DEFAULT_SPACE_ID,
                ip_address=ip_address,
                db=db,
            )
            db.commit()
        data = _authorization_to_dict(row)
    _audit_space_event(
        "restore_authorization_revoked",
        user_id=actor_id,
        username=actor_username,
        resource_type="restore_authorization",
        resource_id=row.id,
        details={"grantee_user_id": row.grantee_user_id},
        space_id=DEFAULT_SPACE_ID,
    )
    return data


# ---------------------------------------------------------------------------
# 进入空间 / 本地超管影子映射
# ---------------------------------------------------------------------------


def _user_public_dict(user: Any) -> dict[str, Any]:
    return {
        "id": user.id,
        "username": user.username,
        "full_name": getattr(user, "full_name", None),
        "role": getattr(user, "role", None),
        "is_active": bool(getattr(user, "is_active", True)),
        "data_scope": getattr(user, "data_scope", None),
        "is_superuser": bool(getattr(user, "is_superuser", False)),
        "must_change_password": bool(getattr(user, "must_change_password", False)),
    }


def _find_or_create_local_admin(
    actor: Any, space_id: str
) -> tuple[Any, Optional[str], bool]:
    """返回目标空间的本地影子超管、用户名、是否新建。"""
    from app.models.user import User
    from app.services.user_service import UserService

    actor_id = int(getattr(actor, "id", 0) or 0)
    with control_session() as db:
        link = (
            db.query(SpaceLocalAdmin)
            .filter(
                SpaceLocalAdmin.space_id == space_id,
                SpaceLocalAdmin.source_space_id == DEFAULT_SPACE_ID,
                SpaceLocalAdmin.source_user_id == actor_id,
            )
            .first()
        )
        link_user_id = int(cast(int, link.user_id)) if link is not None else None

    if link_user_id is not None:
        try:
            with space_session(space_id) as sdb:
                target = sdb.query(User).filter(User.id == link_user_id).first()
                if target is not None and getattr(target, "is_active", True):
                    return target, str(target.username), False
        except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常
            logger.warning("读取本地影子超管失败: space=%s", space_id, exc_info=True)
        raise SpaceRestoreError(
            "RESTORE_FORBIDDEN", "本地超管映射异常，无法进入该数据空间", 409
        )

    created = False
    with space_session(space_id) as sdb:
        candidate = f"{SHADOW_PREFIX}{actor_id}"
        suffix = 1
        while (
            sdb.query(User.id).filter(User.username == candidate).first() is not None
        ):
            suffix += 1
            candidate = f"{SHADOW_PREFIX}{actor_id}_{suffix}"
        svc = UserService(sdb)
        target = svc.create_user_with_password_hash(
            candidate,
            _random_password_hash(),
            role="super_admin",
            data_scope="all",
            full_name="本地超管（恢复空间）",
            must_change_password=False,
            commit=True,
        )
        created = True
        try:
            with control_session() as db:
                db.add(
                    SpaceLocalAdmin(
                        space_id=space_id,
                        user_id=int(target.id),
                        source_space_id=DEFAULT_SPACE_ID,
                        source_user_id=actor_id,
                    )
                )
                db.commit()
        except IntegrityError:
            logger.info("本地超管映射已由并发请求创建: space=%s", space_id)
        except Exception:
            logger.warning("写入本地超管映射失败: space=%s", space_id, exc_info=True)
    return target, str(target.username), created


def _random_password_hash() -> str:
    from app.core.security import hash_password

    return hash_password(secrets.token_urlsafe(48))


def enter_space(
    actor: Any, space_id: str, *, ip_address: Optional[str] = None
) -> dict[str, Any]:
    """默认空间本地超管切换到目标空间（默认空间可直接进入）。"""
    from app.core.security import build_auth_claims
    from app.core.token_manager import create_token_pair

    _require_local_super_admin(actor)
    target_id = _validate_space_id_or_404(space_id)
    space = get_space(target_id)
    if space is None:
        raise SpaceRestoreError("SPACE_NOT_FOUND", None, 404)
    if space.status != "active":
        raise SpaceRestoreError("SPACE_NOT_ACTIVE", None, 409)

    actor_id = int(getattr(actor, "id", 0) or 0)
    actor_username = str(getattr(actor, "username", "") or "")
    if target_id == DEFAULT_SPACE_ID:
        target_user: Any = actor
        created = False
    else:
        target_user, _username, created = _find_or_create_local_admin(actor, target_id)

    if created:
        write_control_audit(
            action="space_local_admin_created",
            target_type="data_space",
            target_id=target_id,
            detail={"source_user_id": actor_id},
            actor_user_id=actor_id,
            actor_username=actor_username,
            actor_space_id=DEFAULT_SPACE_ID,
            ip_address=ip_address,
        )

    tokens = create_token_pair(
        str(target_user.username),
        extra_claims=build_auth_claims(target_user),
        space_id=target_id,
    )
    write_control_audit(
        action="space_enter",
        target_type="data_space",
        target_id=target_id,
        detail={"source_user_id": actor_id},
        actor_user_id=actor_id,
        actor_username=actor_username,
        actor_space_id=DEFAULT_SPACE_ID,
        ip_address=ip_address,
    )
    _audit_space_event(
        "space_enter",
        user_id=int(getattr(target_user, "id", 0) or 0),
        username=str(target_user.username),
        resource_type="data_space",
        resource_id=target_id,
        details={"source_space_id": DEFAULT_SPACE_ID},
        space_id=target_id,
    )
    return {
        **tokens,
        "space_id": target_id,
        "user": _user_public_dict(target_user),
        "must_change_password": bool(getattr(target_user, "must_change_password", False)),
    }


def leave_space(
    actor: Any, *, actor_space_id: Optional[str] = None, ip_address: Optional[str] = None
) -> dict[str, Any]:
    """从目标/影子空间返回默认空间（当前是默认空间时重签默认令牌）。"""
    from app.core.security import build_auth_claims
    from app.core.token_manager import create_token_pair

    current_id = actor_space_id if actor_space_id is not None else get_current_space_id()
    actor_id = int(getattr(actor, "id", 0) or 0)
    actor_username = str(getattr(actor, "username", "") or "")
    if current_id == DEFAULT_SPACE_ID:
        target_user: Any = actor
    else:
        _validate_space_id_or_404(current_id)
        space = get_space(current_id)
        if space is None:
            raise SpaceRestoreError("SPACE_NOT_FOUND", None, 404)
        with control_session() as db:
            link = (
                db.query(SpaceLocalAdmin)
                .filter(
                    SpaceLocalAdmin.space_id == current_id,
                    SpaceLocalAdmin.user_id == actor_id,
                    SpaceLocalAdmin.source_space_id == DEFAULT_SPACE_ID,
                )
                .first()
            )
            if link is None:
                raise SpaceRestoreError("SPACE_LEAVE_NOT_LINKED", None, 409)
            source_user_id = int(cast(int, link.source_user_id))
        with space_session(DEFAULT_SPACE_ID) as db:
            target_user = (
                db.query(User)
                .filter(User.id == source_user_id, User.is_active.is_(True))
                .first()
            )
        if target_user is None:
            raise SpaceRestoreError("SPACE_LEAVE_NOT_LINKED", None, 409)

    tokens = create_token_pair(
        str(target_user.username),
        extra_claims=build_auth_claims(target_user),
        space_id=DEFAULT_SPACE_ID,
    )
    write_control_audit(
        action="space_leave",
        target_type="data_space",
        target_id=current_id,
        detail={"from_space_id": current_id, "to_space_id": DEFAULT_SPACE_ID},
        actor_user_id=actor_id,
        actor_username=actor_username,
        actor_space_id=current_id,
        ip_address=ip_address,
    )
    _audit_space_event(
        "space_leave",
        user_id=int(getattr(target_user, "id", 0) or 0),
        username=str(target_user.username),
        resource_type="data_space",
        resource_id=current_id,
        details={"to_space_id": DEFAULT_SPACE_ID},
        space_id=current_id,
    )
    return {
        **tokens,
        "space_id": DEFAULT_SPACE_ID,
        "user": _user_public_dict(target_user),
        "must_change_password": bool(getattr(target_user, "must_change_password", False)),
    }


# ---------------------------------------------------------------------------
# 恢复出的超级管理员复核
# ---------------------------------------------------------------------------


def list_space_reviews(actor: Any, space_id: str) -> list[dict[str, Any]]:
    _require_local_super_admin(actor)
    target_id = _validate_space_id_or_404(space_id)
    if get_space(target_id) is None:
        raise SpaceRestoreError("SPACE_NOT_FOUND", None, 404)
    with control_session() as db:
        rows = (
            db.query(RestoredSuperadminReview)
            .filter(RestoredSuperadminReview.space_id == target_id)
            .order_by(RestoredSuperadminReview.id.asc())
            .all()
        )
        return [_review_to_dict(row) for row in rows]


def review_restored_superadmin(
    actor: Any,
    space_id: str,
    user_id: int,
    decision: str,
    *,
    note: Optional[str] = None,
    ip_address: Optional[str] = None,
) -> dict[str, Any]:
    from app.models.user import User

    _require_local_super_admin(actor)
    if decision not in ("approve", "deactivate"):
        raise SpaceRestoreError("RESTORE_REVIEW_INVALID", None, 400)
    target_id = _validate_space_id_or_404(space_id)
    space = get_space(target_id)
    if space is None:
        raise SpaceRestoreError("SPACE_NOT_FOUND", None, 404)
    if space.status != "active":
        raise SpaceRestoreError("SPACE_NOT_ACTIVE", None, 409)

    now = utcnow()
    actor_id = int(getattr(actor, "id", 0) or 0)
    actor_username = str(getattr(actor, "username", "") or "")
    with control_session() as db:
        review = (
            db.query(RestoredSuperadminReview)
            .filter(
                RestoredSuperadminReview.space_id == target_id,
                RestoredSuperadminReview.user_id == user_id,
            )
            .first()
        )
        if review is None:
            raise SpaceRestoreError("RESTORE_REVIEW_NOT_FOUND", None, 404)
        if review.status != "pending":
            raise SpaceRestoreError(
                "RESTORE_REVIEW_INVALID", "该超级管理员已完成复核", 409
            )

    with space_session(target_id) as sdb:
        target = sdb.query(User).filter(User.id == user_id).first()
        if target is None:
            raise SpaceRestoreError("RESTORE_REVIEW_NOT_FOUND", None, 404)
        target.is_active = decision == "approve"
        sdb.commit()

    with control_session() as db:
        review = (
            db.query(RestoredSuperadminReview)
            .filter(
                RestoredSuperadminReview.space_id == target_id,
                RestoredSuperadminReview.user_id == user_id,
            )
            .first()
        )
        if review is None:
            raise SpaceRestoreError("RESTORE_REVIEW_NOT_FOUND", None, 404)
        if review.status != "pending":
            raise SpaceRestoreError(
                "RESTORE_REVIEW_INVALID", "该超级管理员已完成复核", 409
            )
        review.status = "approved" if decision == "approve" else "deactivated"
        review.reviewed_by_user_id = actor_id
        review.reviewed_at = now
        action = (
            "restored_superadmin_review_approved"
            if decision == "approve"
            else "restored_superadmin_review_deactivated"
        )
        write_control_audit(
            action=action,
            target_type="restored_user",
            target_id=str(user_id),
            detail={
                "space_id": target_id,
                "user_id": user_id,
                "decision": decision,
                "note": (note or "")[:500],
            },
            actor_user_id=actor_id,
            actor_username=actor_username,
            actor_space_id=DEFAULT_SPACE_ID,
            ip_address=ip_address,
            db=db,
        )
        db.commit()
        data = _review_to_dict(review)

    _audit_space_event(
        action,
        user_id=actor_id,
        username=actor_username,
        resource_type="restored_user",
        resource_id=user_id,
        details={"decision": decision, "space_id": target_id},
        space_id=target_id,
    )
    return data


__all__ = [
    "ERROR_MESSAGES",
    "SPACE_COOKIE_NAME",
    "PreparedRestore",
    "SpaceRestoreError",
    "clean_display_name",
    "create_restore_authorization",
    "create_restore_job",
    "enter_space",
    "fail_restore_job",
    "get_restore_job",
    "get_staging_dir",
    "is_local_super_admin",
    "leave_space",
    "list_restore_authorizations",
    "list_restore_jobs",
    "list_space_reviews",
    "list_spaces_view",
    "precheck_backup_file",
    "precheck_restore_request",
    "register_uploaded_job",
    "review_restored_superadmin",
    "revoke_restore_authorization",
    "run_restore_job",
    "utcnow",
    "validate_backup_filename",
    "write_control_audit",
]
