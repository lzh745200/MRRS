"""数据上报 Schema"""

import enum
from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ReviewActionEnum(str, enum.Enum):
    """审核动作"""

    APPROVE = "approve"
    REJECT = "reject"


class DataReportCreate(BaseModel):
    """创建数据上报"""

    title: str
    report_type: str
    package_id: int = Field(..., description="上报的数据包ID")
    data: Optional[Dict[str, Any]] = None
    target_org_id: Optional[int] = None
    description: Optional[str] = None
    deadline: Optional[datetime] = None


class DataReportResponse(BaseModel):
    """数据上报响应

    2026-12-30 对齐模型列与前端 `DataReport`：此前只声明 8 个字段，经 response_model
    序列化后连 `report_code` / `package_id` / `submitted_at` 都被剥掉，前端列表只能
    显示占位符且无法定位关联数据包。关联展示字段允许为 None（详情/旧调用未 JOIN 时）。
    """

    id: int
    report_code: str = ""
    package_id: Optional[int] = None
    title: str = ""
    report_type: str = ""
    status: str = "draft"
    source_org_id: Optional[int] = None
    target_org_id: Optional[int] = None
    description: Optional[str] = None
    comment: Optional[str] = None
    rejection_reason: Optional[str] = None
    deadline: Optional[datetime] = None
    submitted_at: Optional[datetime] = None
    submitted_by: Optional[int] = None
    reviewed_at: Optional[datetime] = None
    reviewed_by: Optional[int] = None
    created_by: Optional[int] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    source_org_name: Optional[str] = None
    target_org_name: Optional[str] = None
    package_code: Optional[str] = None
    data_types: Optional[List[str]] = None
    record_count: Optional[int] = None

    model_config = ConfigDict(from_attributes=True)

    @field_validator("title", "report_type", mode="before")
    @classmethod
    def _none_to_empty(cls, v):
        """模型 title / report_type 列允许 NULL：历史空值行归一为空串，避免 response_model 校验失败。"""
        if v is None:
            return ""
        return v


class DataReportListResponse(BaseModel):
    """数据上报列表响应"""

    total: int = 0
    page: int = 1
    page_size: int = 20
    items: List[DataReportResponse] = Field(default_factory=list)


class DataReportReview(BaseModel):
    """数据上报状态审核（POST /{report_id}/review）

    服务层读取 action/rejection_reason；兼容旧客户端只传 status 的写法
    （status="approve"/"reject" 自动映射为 action）。
    边界说明：本模型用于状态审核；批准并导入数据包请用 /{report_id}/approve。
    """

    action: Optional[ReviewActionEnum] = None
    status: Optional[str] = None
    comment: Optional[str] = None
    rejection_reason: Optional[str] = None

    @model_validator(mode="after")
    def _derive_action(self):
        if self.action is None and self.status:
            normalized = self.status.strip().lower()
            if normalized in ("approve", "approved", "通过"):
                self.action = ReviewActionEnum.APPROVE
            elif normalized in ("reject", "rejected", "驳回"):
                self.action = ReviewActionEnum.REJECT
        if self.action is None:
            raise ValueError("action 不能为空（或由 status 映射：approve/reject）")
        return self


class DataReportStatistics(BaseModel):
    """数据上报统计

    深审 #6：service 曾传入 draft/cancelled/overdue/pending_review/approval_rate/
    by_source_org/by_month 七个字段，但 schema 未声明 —— Pydantic 默认 extra=ignore
    会**静默丢弃**，调用方拿不到这些统计。此处补齐为显式字段（全部带默认值，向后兼容）。
    """

    total: int = 0
    submitted: int = 0
    approved: int = 0
    rejected: int = 0
    pending: int = 0
    # 以下为补齐字段
    draft: int = 0
    cancelled: int = 0
    overdue: int = 0
    pending_review: int = 0
    approval_rate: float = 0.0
    by_source_org: Dict[str, int] = Field(default_factory=dict)
    by_month: Dict[str, int] = Field(default_factory=dict)


class SubordinateReportSummary(BaseModel):
    """下级单位上报摘要"""

    org_id: int
    org_name: str = ""
    org_code: str = ""
    total_reports: int = 0
    pending_reports: int = 0
    approved_reports: int = 0
    rejected_reports: int = 0
    latest_report_date: Optional[datetime] = None
    has_overdue: bool = False


class SubordinateReportDashboard(BaseModel):
    """下级单位上报仪表板

    R35 三层对齐：service（data_report_service.get_subordinate_dashboard）实际返回的
    是 not_reported_count / pending_review_count / overdue_count / report_rate 这一套，
    而本 schema 原先声明成 unreported_count / statistics —— Pydantic 默认 extra=ignore
    会把 service 传入的这四个字段**静默丢弃**，前端拿到的字段名与声明不一致。
    此处按 service 的真实返回修正声明（不改变真机行为，只让契约与实际一致）。
    """

    total_subordinates: int = 0
    reported_count: int = 0
    not_reported_count: int = 0
    pending_review_count: int = 0
    overdue_count: int = 0
    report_rate: float = 0.0
    subordinates: List[SubordinateReportSummary] = Field(default_factory=list)
