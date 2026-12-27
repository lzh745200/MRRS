"""单位上报包签名密钥（P1 新边界）。

- 一行 = 某单位的一把 Ed25519 签名公钥及其生命周期（active / retired / revoked）；
- **私钥不入库**：只存本机 ``runtime_secrets.json``（键 ``UNIT_PACKAGE_SIGNING_KEY_<key_id>``），
  与冻结的账号包签发密钥（``ACCOUNT_PACKAGE_SIGNING_KEY``）同一保管方式；
- 验签按「签名时间 + 当时有效密钥指纹」判定：吊销只影响吊销时刻之后签发的包，
  历史包在签名时刻密钥有效即仍可验签（见 ``app/services/unit_key_service.py``）。
"""

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String

from app.models.base import BaseModel

# 密钥状态：启用 / 已轮换（历史密钥，仅验签）/ 已吊销
UNIT_PACKAGE_KEY_STATUSES = frozenset({"active", "retired", "revoked"})

# 签名算法（与冻结模块 app.core.grant_signing 一致，仅调用不修改）
UNIT_PACKAGE_KEY_ALGORITHM = "ed25519"

# 密钥状态常量（供服务层与接口层引用，避免散落字面量）
KEY_STATUS_ACTIVE = "active"
KEY_STATUS_RETIRED = "retired"
KEY_STATUS_REVOKED = "revoked"


def _iso(value):
    return value.isoformat() if value else None


class UnitPackageKey(BaseModel):
    """单位签名密钥主档（公钥 + 生命周期；私钥只在本机密钥文件）。"""

    __tablename__ = "unit_package_keys"

    unit_id = Column(
        Integer,
        ForeignKey("units.id"),
        nullable=False,
        index=True,
        comment="单位 ID（units.id）",
    )
    key_id = Column(
        String(64),
        nullable=False,
        unique=True,
        index=True,
        comment="密钥标识（随包下发，用于定位公钥）",
    )
    algorithm = Column(
        String(16),
        nullable=False,
        default=UNIT_PACKAGE_KEY_ALGORITHM,
        server_default=UNIT_PACKAGE_KEY_ALGORITHM,
        comment="签名算法",
    )
    public_key = Column(String(64), nullable=False, comment="Ed25519 公钥（32 字节 hex）")
    fingerprint = Column(
        String(64),
        nullable=False,
        index=True,
        comment="公钥指纹（带外核对用）",
    )
    status = Column(
        String(16),
        nullable=False,
        default=KEY_STATUS_ACTIVE,
        server_default=KEY_STATUS_ACTIVE,
        index=True,
        comment="状态: active-启用, retired-已轮换, revoked-已吊销",
    )
    not_before = Column(DateTime, nullable=False, comment="生效时间（UTC，含）")
    expires_at = Column(DateTime, nullable=True, comment="到期时间（UTC，不含；空=不过期）")
    revoked_at = Column(
        DateTime,
        nullable=True,
        comment="吊销时间（UTC）；仅影响该时刻及之后签发的包",
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "unit_id": self.unit_id,
            "key_id": self.key_id,
            "algorithm": self.algorithm,
            "public_key": self.public_key,
            "fingerprint": self.fingerprint,
            "status": self.status,
            "not_before": _iso(self.not_before),
            "expires_at": _iso(self.expires_at),
            "revoked_at": _iso(self.revoked_at),
            "created_at": _iso(self.created_at),
            "updated_at": _iso(self.updated_at),
        }
