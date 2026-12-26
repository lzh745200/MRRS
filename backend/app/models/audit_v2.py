"""审计日志 v2（只追加 + 哈希链）。

与旧 ``audit_logs`` 并行存在：旧表保留兼容读取；新表由 ``audit_logs_v2`` 承担
只追加、默认开链、保留 ≥3 年的审计记录。数据库触发器禁止 UPDATE/DELETE。
"""

from sqlalchemy import JSON, Column, Index, Integer, String, Text

from app.models.base import Base, UtcDateTime
from sqlalchemy.sql import func


class AuditLogV2(Base):
    __tablename__ = "audit_logs_v2"

    __table_args__ = (
        Index("ix_audit_logs_v2_action", "action"),
        Index("ix_audit_logs_v2_created_at", "created_at"),
        Index("ix_audit_logs_v2_username", "username"),
        Index("ix_audit_logs_v2_unit_code", "unit_code"),
    )

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    user_id = Column(Integer, nullable=True, index=True)
    username = Column(String(100), nullable=True)
    principal_type = Column(String(32), nullable=True)
    unit_code = Column(String(32), nullable=True)

    action = Column(String(64), nullable=False)
    resource_type = Column(String(100), nullable=True)
    resource_id = Column(String(100), nullable=True)
    details = Column(JSON, nullable=True)
    status = Column(String(20), nullable=False, default="success")
    level = Column(String(20), nullable=False, default="info")

    ip_address = Column(String(45), nullable=True)
    user_agent = Column(Text, nullable=True)
    trace_id = Column(String(100), nullable=True)

    prev_hash = Column(String(64), nullable=True, comment="链上前一条 payload_hash")
    payload_hash = Column(String(64), nullable=True, comment="本条内容哈希")
    created_at = Column(UtcDateTime(), server_default=func.now(), nullable=False)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "user_id": self.user_id,
            "username": self.username,
            "principal_type": self.principal_type,
            "unit_code": self.unit_code,
            "action": self.action,
            "resource_type": self.resource_type,
            "resource_id": self.resource_id,
            "details": self.details,
            "status": self.status,
            "level": self.level,
            "ip_address": self.ip_address,
            "user_agent": self.user_agent,
            "trace_id": self.trace_id,
            "prev_hash": self.prev_hash,
            "payload_hash": self.payload_hash,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


# 跨进程并发兜底：链尾（prev_hash，首条以 <root> 归一）必须唯一，防两条记录指向同一前驱分叉。
Index(
    "ux_audit_logs_v2_chain_prev",
    func.coalesce(AuditLogV2.prev_hash, "<root>"),
    unique=True,
)
