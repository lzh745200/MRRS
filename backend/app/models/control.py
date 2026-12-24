"""安装控制面数据模型。

控制面与业务数据空间使用**不同的 SQLite 文件**，不并入业务 ``Base.metadata``，
也不走业务 Alembic。表内只存标识、快照和状态；不建立跨库外键。

控制面保存的是安装级元数据：空间注册表、恢复作业、一次性预授权、影子本地超管
映射、恢复超管复核、空间 PII 密钥元数据和安装级审计。默认空间的数据仍完全留在
原数据库和原目录。
"""

from datetime import datetime, timezone

from sqlalchemy import (
    Column,
    DateTime,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import declarative_base

ControlBase = declarative_base()


def _utcnow() -> datetime:
    """存储无时区的 UTC 时间（SQLite DATETIME 在读取时保持稳定）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class ControlMeta(ControlBase):
    __tablename__ = "control_meta"

    key = Column(Text, primary_key=True)
    value = Column(Text, nullable=False)


class Space(ControlBase):
    __tablename__ = "spaces"

    id = Column(Text, primary_key=True)
    display_name = Column(Text, nullable=False)
    status = Column(Text, nullable=False)
    is_default = Column(Integer, nullable=False, default=0)
    storage_key = Column(Text, nullable=False, unique=True)
    schema_revision = Column(Text, nullable=True)
    restored_from_backup_name = Column(Text, nullable=True)
    restored_from_backup_sha256 = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    created_by_user_id = Column(Integer, nullable=True)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        # SQLite 支持部分索引；非法数据（两个默认空间）在数据库层直接被拒绝。
        Index(
            "uq_spaces_single_default",
            "is_default",
            unique=True,
            sqlite_where=text("is_default = 1"),
        ),
        Index("ix_spaces_status", "status"),
    )


class RestoreJob(ControlBase):
    __tablename__ = "restore_jobs"

    id = Column(Text, primary_key=True)
    target_space_id = Column(Text, nullable=True, unique=True)
    display_name = Column(Text, nullable=True)
    backup_filename = Column(Text, nullable=False)
    backup_sha256 = Column(Text, nullable=True)
    status = Column(Text, nullable=False)
    requested_by_user_id = Column(Integer, nullable=False)
    requested_by_username = Column(Text, nullable=False)
    authorization_id = Column(Text, nullable=True)
    error_code = Column(Text, nullable=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        Index("ix_restore_jobs_status", "status"),
        Index("ix_restore_jobs_requester", "requested_by_user_id", "created_at"),
    )


class RestoreLock(ControlBase):
    __tablename__ = "restore_locks"

    lock_name = Column(Text, primary_key=True)
    holder_job_id = Column(Text, nullable=True)
    acquired_at = Column(DateTime, nullable=True)


class RestoreAuthorization(ControlBase):
    __tablename__ = "restore_authorizations"

    id = Column(Text, primary_key=True)
    grantor_user_id = Column(Integer, nullable=False)
    grantor_username = Column(Text, nullable=False)
    grantee_user_id = Column(Integer, nullable=False)
    grantee_username = Column(Text, nullable=False)
    expires_at = Column(DateTime, nullable=False)
    revoked_at = Column(DateTime, nullable=True)
    revoked_by_user_id = Column(Integer, nullable=True)
    consumed_at = Column(DateTime, nullable=True)
    consumed_job_id = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=_utcnow)

    __table_args__ = (Index("ix_restore_auth_grantee", "grantee_user_id", "expires_at"),)


class SpaceLocalAdmin(ControlBase):
    __tablename__ = "space_local_admins"

    space_id = Column(Text, primary_key=True)
    user_id = Column(Integer, primary_key=True)
    source_space_id = Column(Text, nullable=False)
    source_user_id = Column(Integer, nullable=False)
    created_at = Column(DateTime, nullable=False, default=_utcnow)

    __table_args__ = (
        UniqueConstraint("space_id", "source_user_id", name="uq_local_admin_source"),
    )


class RestoredSuperadminReview(ControlBase):
    __tablename__ = "restored_superadmin_reviews"

    id = Column(Integer, primary_key=True, autoincrement=True)
    space_id = Column(Text, nullable=False)
    user_id = Column(Integer, nullable=False)
    username = Column(Text, nullable=False)
    status = Column(Text, nullable=False, default="pending")
    reviewed_by_user_id = Column(Integer, nullable=True)
    reviewed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=_utcnow)

    __table_args__ = (
        UniqueConstraint("space_id", "user_id", name="uq_restored_review_user"),
    )


class SpacePiiKey(ControlBase):
    __tablename__ = "space_pii_keys"

    space_id = Column(Text, primary_key=True)
    key_fingerprint = Column(Text, nullable=False)
    key_file_relpath = Column(Text, nullable=False)
    created_at = Column(DateTime, nullable=False, default=_utcnow)


class ControlAuditLog(ControlBase):
    __tablename__ = "control_audit_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    occurred_at = Column(DateTime, nullable=False, default=_utcnow)
    actor_user_id = Column(Integer, nullable=True)
    actor_username = Column(Text, nullable=True)
    actor_space_id = Column(Text, nullable=True)
    action = Column(Text, nullable=False)
    target_type = Column(Text, nullable=False)
    target_id = Column(Text, nullable=True)
    detail = Column(Text, nullable=False)
    ip_address = Column(Text, nullable=True)

    __table_args__ = (
        Index("ix_control_audit_time", "occurred_at"),
        Index("ix_control_audit_action", "action"),
    )


__all__ = [
    "ControlBase",
    "ControlMeta",
    "Space",
    "RestoreJob",
    "RestoreLock",
    "RestoreAuthorization",
    "SpaceLocalAdmin",
    "RestoredSuperadminReview",
    "SpacePiiKey",
    "ControlAuditLog",
]
