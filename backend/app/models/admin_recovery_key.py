"""per-admin 离线恢复密钥模型。

管理员在登录态本机生成一次性离线恢复密钥（明文只返回一次、由管理员离线保管），
数据库只保存不可逆哈希与末 4 位提示；用于忘记口令时在本机一次性重置该管理员口令。
"""

from sqlalchemy import Column, ForeignKey, Integer, String

from app.models.base import BaseModel, UtcDateTime

RECOVERY_KEY_STATUSES = frozenset({"active", "used", "revoked"})
RECOVERY_KEY_ACTIVE = "active"
RECOVERY_KEY_USED = "used"
RECOVERY_KEY_REVOKED = "revoked"


def _iso(value):
    return value.isoformat() if value else None


class AdminRecoveryKey(BaseModel):
    """某个管理员账号的离线恢复密钥记录（同一账号同一时刻最多一个 active）。"""

    __tablename__ = "admin_recovery_keys"

    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    username = Column(String(64), nullable=False, index=True, comment="用户名快照")
    key_hash = Column(String(128), nullable=False, comment="恢复密钥 bcrypt 哈希（不存明文）")
    key_hint = Column(String(16), nullable=False, default="", server_default="", comment="末 4 位提示")
    status = Column(
        String(16),
        nullable=False,
        default=RECOVERY_KEY_ACTIVE,
        server_default=RECOVERY_KEY_ACTIVE,
        index=True,
        comment="active / used / revoked",
    )
    failed_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    used_at = Column(UtcDateTime(), nullable=True, comment="一次性使用时间（UTC）")
    revoked_at = Column(UtcDateTime(), nullable=True, comment="吊销/失效时间（UTC）")

    def to_dict(self) -> dict:
        """对外只暴露状态与提示，绝不返回哈希。"""
        return {
            "id": self.id,
            "user_id": self.user_id,
            "username": self.username,
            "key_hint": self.key_hint,
            "status": self.status,
            "used_at": _iso(self.used_at),
            "revoked_at": _iso(self.revoked_at),
            "created_at": _iso(self.created_at),
        }
