"""中心/基层上报包与幂等回执模型（P1 新边界）。

``report_packages`` 保存单位导出并经中心接收的 ``.mrpack`` 元数据；包内业务
记录以原包文件为权威载体，不把未校验的 JSON 行展开写入旧业务表。
``report_receipts`` 按 ``package_id`` 唯一保存接收结果，供中心/基层对账。
旧 ``data_packages`` / ``data_reports`` 不删不改，仅保留 ``legacy_*`` 映射列。
"""

from pathlib import Path

from sqlalchemy import (
    Column,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)

from app.models.base import BaseModel, UtcDateTime

# 包状态：接收 → 已校验 → 已提交；失败拒绝、旧版归档、撤回、被新版本替代。
REPORT_PACKAGE_STATUSES = frozenset(
    {"received", "validated", "committed", "rejected", "superseded", "archived", "revoked"}
)
REPORT_RECEIPT_RESULTS = frozenset({"accepted", "archived", "revoked"})
REPORT_PACKAGE_SCHEMA_VERSION = "2.0"
REPORT_PACKAGE_TYPE = "report"


def _iso(value):
    return value.isoformat() if value else None


class ReportPackage(BaseModel):
    """一份已接收/已导出的单位上报包元数据。"""

    __tablename__ = "report_packages"
    __table_args__ = (
        UniqueConstraint("unit_id", "period", "seq", name="uq_report_package_unit_period_seq"),
    )

    package_id = Column(String(64), nullable=False, unique=True, index=True, comment="包 UUID（幂等键）")
    unit_id = Column(Integer, ForeignKey("units.id"), nullable=False, index=True, comment="单位 ID")
    unit_code = Column(String(64), nullable=False, index=True, comment="单位编码（来源时快照）")
    period = Column(String(16), nullable=False, index=True, comment="上报周期 YYYY-MM / YYYY")
    seq = Column(Integer, nullable=False, comment="同单位同周期递增序号")
    schema_version = Column(String(16), nullable=False, default="2.0", server_default="2.0")
    package_type = Column(String(16), nullable=False, default="report", server_default="report")
    file_path = Column(String(1024), nullable=False, comment="原包文件路径")
    file_size = Column(Integer, nullable=False, default=0, server_default="0")
    sha256 = Column(String(64), nullable=False, index=True, comment="原包文件 SHA-256")
    signature = Column(String(1024), nullable=False, comment="manifest Ed25519 签名 hex")
    signer_key_id = Column(String(64), nullable=False, index=True, comment="签名密钥 key_id")
    record_count = Column(Integer, nullable=False, default=0, server_default="0")
    manifest_json = Column(Text, nullable=False, default="{}", server_default="{}")
    base_package_id = Column(String(64), nullable=True, comment="增量基线 package_id")
    status = Column(String(16), nullable=False, default="received", server_default="received", index=True)
    error_summary = Column(Text, nullable=True, comment="拒绝原因")
    received_at = Column(UtcDateTime(), nullable=True, comment="中心接收时间（UTC）")
    received_by = Column(Integer, nullable=True, comment="接收操作人 ID")
    validated_at = Column(UtcDateTime(), nullable=True, comment="校验通过时间（UTC）")
    committed_at = Column(UtcDateTime(), nullable=True, comment="提交时间（UTC）")
    committed_by = Column(Integer, nullable=True, comment="提交操作人 ID")
    revoked_at = Column(UtcDateTime(), nullable=True, comment="撤回时间（UTC）")
    revoked_by = Column(Integer, nullable=True, comment="撤回操作人 ID")
    legacy_package_id = Column(Integer, nullable=True, index=True, comment="旧 data_packages.id 映射，只读兼容")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "package_id": self.package_id,
            "unit_id": self.unit_id,
            "unit_code": self.unit_code,
            "period": self.period,
            "seq": self.seq,
            "schema_version": self.schema_version,
            "package_type": self.package_type,
            # 只暴露文件名，不暴露服务端绝对路径（file_path 属内部存储信息）；
            # 原包内容通过 /packages/{id}/download 端点获取。
            "file_name": Path(self.file_path).name if self.file_path else None,
            "file_size": self.file_size,
            "sha256": self.sha256,
            "signature": self.signature,
            "signer_key_id": self.signer_key_id,
            "record_count": self.record_count,
            "base_package_id": self.base_package_id,
            "status": self.status,
            "error_summary": self.error_summary,
            "received_at": _iso(self.received_at),
            "received_by": self.received_by,
            "validated_at": _iso(self.validated_at),
            "committed_at": _iso(self.committed_at),
            "committed_by": self.committed_by,
            "revoked_at": _iso(self.revoked_at),
            "revoked_by": self.revoked_by,
            "legacy_package_id": self.legacy_package_id,
            "created_at": _iso(self.created_at),
            "updated_at": _iso(self.updated_at),
        }


class ReportReceipt(BaseModel):
    """上报包的幂等回执（package_id 唯一）。"""

    __tablename__ = "report_receipts"

    package_id = Column(String(64), nullable=False, unique=True, index=True, comment="包 UUID（幂等键）")
    unit_id = Column(Integer, ForeignKey("units.id"), nullable=False, index=True)
    unit_code = Column(String(64), nullable=False, index=True)
    period = Column(String(16), nullable=False, index=True)
    seq = Column(Integer, nullable=False)
    result = Column(String(16), nullable=False, comment="accepted / archived / revoked")
    message = Column(Text, nullable=True)
    receipt_id = Column(String(64), nullable=True, index=True, comment="回执包 receipt_id（UUID）")
    receipt_file_path = Column(String(1024), nullable=True, comment="中心签发的 .rcpt 文件路径")
    receipt_sha256 = Column(String(64), nullable=True, comment=".rcpt 文件 SHA-256")
    receipt_signer_key_id = Column(String(64), nullable=True, comment="中心回执签名 key_id")
    receipt_signer_fingerprint = Column(String(128), nullable=True, comment="中心签名公钥指纹")
    receipt_signed_at = Column(UtcDateTime(), nullable=True, comment="回执签发时间（UTC）")
    center_code = Column(String(64), nullable=True, comment="签发回执的汇总中心编码快照")
    acknowledged_at = Column(UtcDateTime(), nullable=True, comment="基层确认收到回执的时间（UTC）")
    acknowledged_by = Column(Integer, nullable=True, comment="确认回执的操作人 ID")
    legacy_report_id = Column(Integer, nullable=True, index=True, comment="旧 data_reports.id 映射，只读兼容")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "package_id": self.package_id,
            "unit_id": self.unit_id,
            "unit_code": self.unit_code,
            "period": self.period,
            "seq": self.seq,
            "result": self.result,
            "message": self.message,
            "receipt_id": self.receipt_id,
            "receipt_sha256": self.receipt_sha256,
            "receipt_signer_key_id": self.receipt_signer_key_id,
            "receipt_signer_fingerprint": self.receipt_signer_fingerprint,
            "receipt_signed_at": _iso(self.receipt_signed_at),
            "center_code": self.center_code,
            "acknowledged_at": _iso(self.acknowledged_at),
            "acknowledged_by": self.acknowledged_by,
            "legacy_report_id": self.legacy_report_id,
            "created_at": _iso(self.created_at),
            "updated_at": _iso(self.updated_at),
        }
