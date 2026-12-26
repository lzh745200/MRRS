"""中心/基层扁平单位模型（B4 新边界）。

- ``units``：新边界的唯一单位主档（center 汇总中心 / grassroots 基层单位），
  ``unit_code`` 唯一且不可变；``legacy_organization_id`` 保留与旧 ``organizations`` 的
  映射线索，旧组织表本身不动。
- ``unit_legacy_map``：旧组织 → 新单位的显式映射（一旧组织至多映射一个单位）。
- ``unit_grants``：单位 × 表单 三态授权（edit/view/none，无继承布尔）。

新边界只读 ``units``；旧接口继续读 ``organizations``。
"""

from sqlalchemy import (
    Column,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)

from app.models.base import BaseModel

# 单位类型：汇总中心 / 基层单位
UNIT_TYPES = frozenset({"center", "grassroots"})

# 单位状态：在用 / 停用
UNIT_STATUSES = frozenset({"active", "inactive"})

# 表单授权三态（无继承；旧 org_grants 的 inherit_from_parent 不迁移）
VALID_UNIT_GRANT_LEVELS = frozenset({"view", "edit", "none"})

DEFAULT_UNIT_GRANT_LEVEL = "none"


def _iso(value):
    return value.isoformat() if value else None


class Unit(BaseModel):
    """中心/基层扁平单位主档。"""

    __tablename__ = "units"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    unit_code = Column(String(64), nullable=False, unique=True, index=True, comment="单位编码（唯一、不可变）")
    name = Column(String(200), nullable=False, comment="单位名称")
    unit_type = Column(
        String(16),
        nullable=False,
        default="grassroots",
        server_default="grassroots",
        index=True,
        comment="单位类型: center-汇总中心, grassroots-基层单位",
    )
    parent_id = Column(
        Integer,
        ForeignKey("units.id"),
        nullable=True,
        index=True,
        comment="上级单位 ID（仅基层单位可挂到汇总中心）",
    )
    status = Column(
        String(16),
        nullable=False,
        default="active",
        server_default="active",
        index=True,
        comment="状态: active-在用, inactive-停用",
    )
    legacy_organization_id = Column(Integer, nullable=True, index=True, comment="来源旧组织 ID（organizations.id）")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "unit_code": self.unit_code,
            "name": self.name,
            "unit_type": self.unit_type,
            "parent_id": self.parent_id,
            "status": self.status,
            "legacy_organization_id": self.legacy_organization_id,
            "created_at": _iso(self.created_at),
            "updated_at": _iso(self.updated_at),
        }


class UnitLegacyMap(BaseModel):
    """旧组织 → 新单位映射（迁移对账用；旧 organizations 不动）。"""

    __tablename__ = "unit_legacy_map"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    unit_id = Column(
        Integer,
        ForeignKey("units.id"),
        nullable=False,
        index=True,
        comment="新单位 ID（units.id）",
    )
    legacy_organization_id = Column(
        Integer, nullable=False, unique=True, index=True, comment="旧组织 ID（organizations.id）"
    )
    legacy_org_name = Column(String(200), nullable=True, comment="旧组织名称快照")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "unit_id": self.unit_id,
            "legacy_organization_id": self.legacy_organization_id,
            "legacy_org_name": self.legacy_org_name,
            "created_at": _iso(self.created_at),
        }


class UnitGrant(BaseModel):
    """单位 × 表单 三态授权（新边界；无继承布尔）。"""

    __tablename__ = "unit_grants"
    __table_args__ = (
        UniqueConstraint("unit_id", "form_code", name="uq_unit_grant_unit_form"),
    )

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    unit_id = Column(
        Integer,
        ForeignKey("units.id"),
        nullable=False,
        index=True,
        comment="单位 ID（units.id）",
    )
    form_code = Column(String(64), nullable=False, index=True, comment="表单编码")
    grant_level = Column(
        String(16),
        nullable=False,
        default=DEFAULT_UNIT_GRANT_LEVEL,
        server_default=DEFAULT_UNIT_GRANT_LEVEL,
        comment="授权级别: edit-可写, view-只读, none-不可见",
    )
    updated_by = Column(Integer, nullable=True, comment="最近修改人 ID")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "unit_id": self.unit_id,
            "form_code": self.form_code,
            "grant_level": self.grant_level,
            "updated_by": self.updated_by,
            "updated_at": _iso(self.updated_at),
        }
