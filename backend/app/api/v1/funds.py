"""
经费管理 API 路由 (最终优化版)

离线桌面管理系统 - 经费全流程管理
重构亮点：
1. 全面拥抱 SQLAlchemy 2.0 (select 语法)
2. 修复状态流转中的字段映射 Bug (allocated_at -> allocation_date 等)
3. 引入严格的状态机校验，防止非法状态流转
4. 统计接口性能极致优化 (单次聚合、消灭 strftime 全表扫描)
5. 集成 DataScope 数据权限隔离
6. 修复 list_funds 中 status 参数名覆盖 fastapi.status 模块的致命隐患
"""

# 数据权限过滤已迁移到 app.core.data_scope_adapter.apply_scope_filter()
# 支持组织树展开（org_children 含下级组织），与 school.py 行为一致

import io
import json
import logging
import mimetypes
from datetime import date, datetime, timezone
from decimal import Decimal
from app.core.money import MoneyField
from app.utils.helpers import FUND_MONEY_FIELDS, quantize_money
from typing import Annotated, Any, Dict, List, Optional, cast

from fastapi import APIRouter, Body, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import JSONResponse
from PIL import Image
from pydantic import AfterValidator, BaseModel, Field
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.api.v1.deps import (
    authenticated_user_id,
    authenticated_username,
    build_viewable_because,
    enforce_admin_include_deleted,
    require_action,
    require_funds_operator_role,
)
from app.core.database import get_db
from app.core.async_utils import run_in_thread
from app.core.config import settings
from app.core.response import ok_list, success_response
from app.core.security import get_current_user
from app.core.transaction import safe_commit
from app.utils.pagination import keyset_paginate
from app.core.data_permission import apply_scope_filter
from app.services import ocr_service
from app.services.approval_gate import requires_approval
from app.services.work_log_service import write_work_log
from app.utils.upload_helper import (
    delete_attachment_file,
    get_attachment_response,
    read_upload_with_limit,
    save_upload_file,
)

from app.models.fund import Fund, FundAttachment
from app.models.fund_history import FundFieldChange, FundStatusHistory, FundOperationLog
from app.models.user import User
from app.services.approval_workflow_service import ApprovalWorkflowService

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/funds", tags=["经费管理"])


# ============================================================================
# 审批闭环集成：经费操作自动创建审批任务；审批终态回写经费状态
# ============================================================================

# 审批任务中需要保存的经费摘要字段（供待审批板块展示经费信息）
_FUND_SUMMARY_FIELDS = (
    "name", "code", "amount", "planned_amount", "approved_amount",
    "fund_type", "type", "fund_source", "purpose", "status",
    "applicant", "project_name", "village_id", "school_id", "date",
)


def _fund_summary(fund: Fund, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """从经费对象提取摘要（JSON 可序列化），供审批任务 change_data 使用"""
    summary = {}
    for field in _FUND_SUMMARY_FIELDS:
        val = getattr(fund, field, None)
        if val is None:
            continue
        summary[field] = _safe_val(val)
    if extra:
        summary.update({k: _safe_val(v) for k, v in extra.items() if v is not None})
    return summary


# ── R2：审批中的经费关键字段冻结 ──
# 待审批任务的 change_data 是提交瞬间的快照。若允许在审批期间经通用 PUT
# 直接改写金额/资金归属，审批人批准的是 A 而落库的是 B（申请人可先提交 1 万
# 再改成 100 万绕过审批）。存在 pending 审批任务时以下字段冻结；管理员与
# W27 真门禁一致直通（单机运维闭环）。
_FUND_FROZEN_WHILE_PENDING = frozenset({
    "amount", "planned_amount", "approved_amount", "allocated_amount",
    "used_amount", "remaining_amount",
    "fund_type", "fund_source", "type", "project_id", "project_name",
    "village_id", "school_id", "applicant",
})


def _has_pending_fund_approval(db: Session, fund_id: int) -> bool:
    """该经费是否存在待审批（pending）任务。"""
    from app.models.approval import ApprovalStatus as _AS
    from app.models.approval import ApprovalTask as _AT

    return (
        db.query(_AT)
        .filter(
            _AT.entity_type == "fund",
            _AT.entity_id == fund_id,
            _AT.status == _AS.PENDING.value,
        )
        .first()
        is not None
    )


def _submit_fund_approval_task(
    db: Session,
    fund: Fund,
    user: User,
    *,
    change_data: Optional[Dict[str, Any]] = None,
    original_data: Optional[Dict[str, Any]] = None,
    title: Optional[str] = None,
) -> Optional[int]:
    """创建经费审批任务（非致命：失败不阻断经费业务，仅记录日志）

    返回审批任务ID；无活跃工作流时自动创建默认单节点流程（单机版）。
    """
    try:
        service = ApprovalWorkflowService(db)
        task = service.submit_approval(
            entity_type="fund",
            entity_id=cast(int, fund.id),
            submitter_id=cast(int, user.id),
            change_data=change_data if change_data is not None else _fund_summary(fund),
            original_data=original_data,
            title=title or f"经费申请：{fund.name or fund.code or f'#{fund.id}'}",
        )
        if not task:
            service.ensure_default_workflow("fund", user_id=user.id)
            task = service.submit_approval(
                entity_type="fund",
                entity_id=cast(int, fund.id),
                submitter_id=cast(int, user.id),
                change_data=change_data if change_data is not None else _fund_summary(fund),
                original_data=original_data,
                title=title or f"经费申请：{fund.name or fund.code or f'#{fund.id}'}",
            )
        return task.id if task else None
    except Exception:  # pragma: no cover - 防御分支
        logger.warning("创建经费审批任务失败 fund_id=%s", fund.id, exc_info=True)
        return None


def _resolve_fund_approval_tasks(
    db: Session,
    fund: Fund,
    action: str,
    operator: User,
    reason: Optional[str] = None,
) -> int:
    """在经费板块直接审批时，同步完结关联的审批任务（闭环另一方向）。

    返回完结的任务数；失败仅记录日志，不影响经费状态流转。
    """
    from app.models.approval import ApprovalStatus as _AS
    from app.models.approval import ApprovalTask as _AT

    try:
        tasks = (
            db.query(_AT)
            .filter(
                _AT.entity_type == "fund",
                _AT.entity_id == fund.id,
                _AT.status == _AS.PENDING.value,
            )
            .all()
        )
        service = ApprovalWorkflowService(db)
        count = 0
        for task in tasks:
            if action == "approve":
                # 单机版：直接通过所有级别
                current: Any = task
                while current and current.status == _AS.PENDING.value:
                    current = service.approve_task(
                        cast(int, current.id),
                        cast(int, operator.id),
                        "经费板块直接审批通过",
                        standalone=True,
                    )
                if current and current.status == _AS.APPROVED.value:
                    count += 1
            else:
                rejected = service.reject_task(
                    cast(int, task.id),
                    cast(int, operator.id),
                    f"经费板块直接驳回：{reason}" if reason else "经费板块直接驳回",
                    standalone=True,
                )
                if rejected and rejected.status == _AS.REJECTED.value:
                    count += 1
        return count
    except Exception:  # pragma: no cover - 防御分支
        logger.warning("同步经费审批任务失败 fund_id=%s action=%s", fund.id, action, exc_info=True)
        return 0


# 审批任务状态 + 经费当前状态 → 经费目标状态。
# 键是 (task.status, fund.status)；不在表内表示无需流转（含幂等重复回写）。
# rejected → approved 是「驳回后重新提交再通过」的必经一步（R23 修复）。
_FUND_APPROVAL_TARGETS = {
    ("approved", "pending"): "approved",
    ("approved", "rejected"): "approved",
    ("rejected", "pending"): "rejected",
    ("pending", "rejected"): "pending",
}

# 状态历史备注（按审批任务状态取词；缺省回落到状态名本身）
_FUND_APPROVAL_REMARKS = {
    "approved": "审批任务 #{task_id} 通过",
    "rejected": "审批任务 #{task_id} 驳回",
    "pending": "审批任务 #{task_id} 重新提交",
}

# 只有这三种任务状态会触发经费回写；其余（withdrawn 等）直接跳过，
# 连经费查询都不做（R22 前的语义保留）。
_FUND_APPROVAL_TASKS_HANDLED = frozenset(_FUND_APPROVAL_REMARKS)


def _apply_fund_approval_result(db: Session, task) -> None:
    """审批终态回写经费状态（注册到 ApprovalWorkflowService）

    - 通过：pending / rejected → approved（记录审批人/审批时间/状态历史）
    - 驳回：pending → rejected
    - 重新提交（任务回到 pending）：rejected → pending

    「驳回 → 重新提交 → 审批通过」是正常可达路径。历史缺陷：本函数要求
    ``fund.status == "pending"`` 才回写，而重新提交只改任务不改经费（经费仍是
    rejected），于是最终的审批通过被静默忽略 —— 审批记录显示已通过、经费却永远
    停在「已驳回」（R23 探针实测：task=approved / fund=rejected / 状态历史无
    approved 行）。修复分两处：重新提交时同步回写（服务层调用
    apply_entity_change），以及本函数接受 rejected → approved。
    """
    fund = None
    if task.status in _FUND_APPROVAL_TASKS_HANDLED:
        fund = db.query(Fund).filter(Fund.id == task.entity_id).first()
    if not fund:
        return

    from_status = fund.status
    target_status = _FUND_APPROVAL_TARGETS.get((cast(str, task.status), cast(str, from_status)))
    if target_status is None or target_status == from_status:
        return

    fund.status = target_status
    if target_status == "approved":
        fund.approval_date = datetime.now(timezone.utc)
        approver_name = None
        if getattr(task, "current_approver", None):
            approver_name = (
                task.current_approver.full_name or task.current_approver.username
            )
        if not approver_name and getattr(task, "current_approver_id", None):
            approver = db.query(User).filter(User.id == task.current_approver_id).first()
            if approver:
                approver_name = approver.full_name or approver.username
        fund.approved_by = approver_name

    # 状态变更历史落库（与审批记录同事务提交，保证审计闭环）
    db.add(FundStatusHistory(
        fund_id=fund.id,
        from_status=from_status,
        to_status=target_status,
        operator_id=getattr(task, "current_approver_id", None),
        operator_name=getattr(fund, "approved_by", None),
        remark=_FUND_APPROVAL_REMARKS.get(task.status, task.status).format(task_id=task.id),
        operation_time=datetime.now(timezone.utc),
    ))


ApprovalWorkflowService.register_entity_apply_handler("fund", _apply_fund_approval_result)


# ============================================================================
# Pydantic Schemas（契约对齐 app/schemas/fund.py；勿与 schemas 包同名类遮蔽）
# R4-F1（真实 HTTP 探测 2026-09-13）：局部 FundCreate 曾把 name 设为可空、
# 金额无 ge=0 约束 → 空名经费与负金额均可入库（财务数据完整性缺陷）。
# R4-F2：局部 FundUpdate 缺 usage_description/receiver 等字段，而前端
# Partial<Fund> 会携带且本类 extra=forbid → 更新必 422。
# ============================================================================


def _reject_negative_money(v: float) -> float:
    """金额非负校验（R4-F1）。"""
    if v is not None and v < 0:
        raise ValueError("金额不能为负数")
    return v


Money0 = Annotated[MoneyField, AfterValidator(_reject_negative_money)]


class FundCreate(BaseModel):
    """创建经费记录"""
    name: str = Field(..., min_length=1, max_length=200)
    amount: Money0 = 0
    planned_amount: Money0 = 0
    approved_amount: Optional[Money0] = None
    allocated_amount: Optional[Money0] = None
    used_amount: Optional[Money0] = None
    remaining_amount: Optional[Money0] = None
    code: Optional[str] = Field(None, max_length=50)
    type: Optional[str] = Field(None, max_length=50)
    fund_type: Optional[str] = None
    fund_source: Optional[str] = None
    project_id: Optional[int] = None
    project_name: Optional[str] = None
    village_id: Optional[int] = None
    school_id: Optional[int] = None
    purpose: Optional[str] = Field(None, max_length=2000)
    source: Optional[str] = Field(None, max_length=200)
    operator: Optional[str] = Field(None, max_length=100)
    receiver: Optional[str] = Field(None, max_length=100)
    usage_description: Optional[str] = Field(None, max_length=2000)
    status: str = "pending"
    applicant: Optional[str] = Field(None, max_length=100)
    remarks: Optional[str] = None
    date: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    application_date: Optional[str] = None
    approved_by: Optional[str] = Field(None, max_length=100)
    approval_date: Optional[str] = None
    allocation_date: Optional[str] = None

    model_config = {"extra": "ignore"}


class FundUpdate(BaseModel):
    """更新经费记录（字段与前端 Partial<Fund> 契约对齐）"""
    name: Optional[str] = Field(None, min_length=1, max_length=200)
    amount: Optional[Money0] = None
    planned_amount: Optional[Money0] = None
    approved_amount: Optional[Money0] = None
    allocated_amount: Optional[Money0] = None
    used_amount: Optional[Money0] = None
    remaining_amount: Optional[Money0] = None
    code: Optional[str] = Field(None, max_length=50)
    type: Optional[str] = Field(None, max_length=50)
    fund_type: Optional[str] = None
    fund_source: Optional[str] = None
    project_id: Optional[int] = None
    project_name: Optional[str] = None
    village_id: Optional[int] = None
    school_id: Optional[int] = None
    purpose: Optional[str] = Field(None, max_length=2000)
    source: Optional[str] = Field(None, max_length=200)
    operator: Optional[str] = Field(None, max_length=100)
    receiver: Optional[str] = Field(None, max_length=100)
    usage_description: Optional[str] = Field(None, max_length=2000)
    status: Optional[str] = None
    applicant: Optional[str] = Field(None, max_length=100)
    remarks: Optional[str] = None
    date: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    approved_by: Optional[str] = None
    approval_date: Optional[str] = None
    allocation_method: Optional[str] = Field(None, max_length=50)
    application_date: Optional[str] = None
    allocation_date: Optional[str] = None

    model_config = {"extra": "forbid"}


# ============================================================================
# 辅助工具与序列化
# ============================================================================

def _safe_val(val: Any) -> Any:
    """安全转换数据库值为 JSON 可序列化类型"""
    if val is None:
        return None
    if isinstance(val, Decimal):
        return float(val)
    if isinstance(val, datetime):
        return val.isoformat()
    if hasattr(val, "isoformat"):  # 兼容 date 类型
        return val.isoformat()
    return val


# 需要解析为 date/datetime 的字段集合
_DATE_FIELDS = {"date", "start_date", "end_date", "approval_date", "application_date", "allocation_date", "audit_date"}


def _parse_date_value(key: str, value: Any) -> Any:
    """将日期字符串解析为 Python date/datetime 对象。

    SQLite Date/DateTime 列只接受 Python date/datetime 对象，
    前端发来的 JSON 日期是字符串（如 '2026-07-21'），必须转换。
    """
    if value is None or key not in _DATE_FIELDS:
        return value
    if isinstance(value, (date, datetime)):
        return value
    if isinstance(value, str):
        value_str = value.strip()
        if not value_str:
            return None
        # 尝试解析 datetime（含时间部分）
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f"):
            try:
                return datetime.strptime(value_str, fmt)
            except ValueError:
                continue
        # 尝试解析纯日期
        try:
            return date.fromisoformat(value_str)
        except ValueError:
            pass
        # 无法解析则原样返回（让 SQLAlchemy 报错而非静默丢失）
        logger.warning("无法解析日期字段 %s='%s'，原样传递", key, value_str)
    return value


def _fund_to_dict(f: Fund) -> Dict[str, Any]:
    """将 Fund ORM 对象转为字典（snake_case 键名，与前端字段名一致）"""
    result = {}
    for col in Fund.__table__.columns:
        result[col.name] = _safe_val(getattr(f, col.name, None))

    # 补充关联数据（如果使用了 joinedload 预加载）
    project: Any = getattr(f, "project", None)
    if project:
        result["project_name"] = project.name
    village: Any = getattr(f, "village", None)
    if village:
        result["village_name"] = village.village_name
    school: Any = getattr(f, "school", None)
    if school:
        result["school_name"] = school.name
    organization: Any = getattr(f, "organization", None)
    if organization is not None:
        result["organization_name"] = organization.name

    return result


def _get_fund_or_404(db: Session, fund_id: int, current_user: User) -> Fund:
    """通用：获取经费并校验权限，不存在（或已软删）则抛出 404。

    软删（is_active=False）的经费不得再被详情/流转/附件等任何路径访问，
    否则删除只是列表里看不见，记录仍可被继续审批与拨付（深审 LIVE）。
    """
    stmt = select(Fund).where(Fund.id == fund_id, Fund.is_active.is_(True))
    stmt = apply_scope_filter(stmt, current_user, Fund, db=db)
    fund = db.execute(stmt).scalar_one_or_none()
    if not fund:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="经费记录不存在或无权访问")
    return fund


# ============================================================================
# 1. 基础 CRUD 操作
# ============================================================================


@router.get("")
def list_funds(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    keyword: Optional[str] = None,
    # 🚨 修复：使用 status_filter 避免覆盖 fastapi.status 模块，通过 alias 保持 API 契约
    status_filter: Optional[str] = Query(None, alias="status"),
    fund_type: Optional[str] = None,
    fund_source: Optional[str] = None,
    project_id: Optional[int] = None,
    village_id: Optional[int] = None,
    school_id: Optional[int] = None,
    cursor: Optional[str] = Query(None, description="Keyset分页游标"),
    pagination: str = Query("offset", description="分页方式: 'offset' | 'keyset'"),
    include_deleted: bool = Depends(enforce_admin_include_deleted),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """查询经费列表（支持OFFSET和Keyset两种分页）"""
    # 1. 构建基础查询 (SQLAlchemy 2.0)
    stmt = select(Fund).options(
        selectinload(Fund.project),
        selectinload(Fund.village),
        selectinload(Fund.school),
        # _fund_to_dict 每行读取 organization.name, 缺此预加载会按行触发 N+1 查询
        selectinload(Fund.organization),
    )

    # 2. 数据权限隔离（统一使用 data_scope_adapter，支持 org_children 含下级组织）
    stmt = apply_scope_filter(stmt, current_user, Fund, db=db)

    # include_deleted 已由 enforce_admin_include_deleted 依赖收敛：非管理员自动降级为 False

    # 2.5 软删过滤：默认隐藏 is_active=False 的记录
    if not include_deleted:
        stmt = stmt.where(Fund.is_active == True)  # noqa: E712

    # 3. 动态过滤
    if keyword:
        kw = f"%{keyword}%"
        stmt = stmt.where(
            (Fund.name.ilike(kw)) | (Fund.code.ilike(kw)) | (Fund.purpose.ilike(kw))
        )
    if status_filter:
        stmt = stmt.where(Fund.status == status_filter)
    if fund_type:
        stmt = stmt.where(Fund.fund_type == fund_type)
    if fund_source:
        stmt = stmt.where(Fund.fund_source == fund_source)
    if project_id:
        stmt = stmt.where(Fund.project_id == project_id)
    if village_id:
        stmt = stmt.where(Fund.village_id == village_id)
    if school_id:
        stmt = stmt.where(Fund.school_id == school_id)

    # 4. 分页执行
    if pagination == "keyset":
        result = keyset_paginate(
            stmt, order_column=Fund.id, page_size=page_size, cursor=cursor, desc=True, db=db
        )
        # 统一 envelope：{code:200, data:{items,total,page_size,page,next_cursor,has_more}, message}
        return ok_list(
            items=[_fund_to_dict(f) for f in result["items"]],
            total=result["total"],
            page=page,
            page_size=result["page_size"],
            next_cursor=result["next_cursor"],
            has_more=result["has_more"],
            pagination="keyset",
        )

    # 传统 OFFSET 分页 (手动构建以完美兼容 apply_scope_filter 和 joinedload)
    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = db.execute(count_stmt).scalar_one()

    items_stmt = stmt.order_by(Fund.id.desc()).offset((page - 1) * page_size).limit(page_size)
    items = db.execute(items_stmt).scalars().unique().all()

    return ok_list(
        items=[_fund_to_dict(f) for f in items],
        total=total,
        page=page,
        page_size=page_size,
        pagination="offset",
    )


@router.get("/{fund_id}")
def get_fund(
    fund_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """查询经费详情。

    跨组织访问时返回明确 403，避免用户误以为记录不存在。
    管理员查看已软删记录时附带 viewableBecause="admin" 元数据。
    """
    # 先不带数据权限查一次，区分"不存在"和"无权访问"
    exists = db.execute(select(Fund.id).where(Fund.id == fund_id)).scalar_one_or_none()
    if not exists:
        raise HTTPException(status_code=404, detail="经费记录不存在")

    stmt = (
        select(Fund)
        .where(Fund.id == fund_id)
        .options(
            joinedload(Fund.project), joinedload(Fund.village),
            joinedload(Fund.school), selectinload(Fund.organization),
        )
    )
    stmt = apply_scope_filter(stmt, current_user, Fund, db=db)
    fund = db.execute(stmt).scalar_one_or_none()

    if not fund:
        # 记录存在但数据权限过滤后为空 → 跨组织访问
        raise HTTPException(status_code=403, detail="无权访问该组织数据")
    data = _fund_to_dict(fund)
    data["viewableBecause"] = build_viewable_because(current_user, fund)
    return success_response(data=data)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_action("funds:write", module="funds"))],
)
def create_fund(
    data: FundCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """创建经费记录（需管理员权限）"""
    require_funds_operator_role(current_user)
    from app.services.fund_service import FundService
    # 本文件 FundCreate 是 API 契约（extra=ignore，含 type/status 等前端字段），
    # 而 FundService 只消费 model_dump()（鸭子类型）；两者字段集合故意不同，这里按实际传入对象取类型。
    fund = FundService(db).create_fund_for_user(
        cast(Any, data), authenticated_user_id(current_user), current_user.organization_id,
    )
    # 数据变更自动创建审批任务（Requirement 3.2）：经费新增进入待审批板块
    approval_task_id = _submit_fund_approval_task(
        db, fund, current_user,
        change_data=_fund_summary(fund, {"created_by": authenticated_user_id(current_user)}),
        title=f"经费新增：{fund.name or fund.code or f'#{fund.id}'}",
    )
    return success_response(
        data={"id": fund.id, "approval_task_id": approval_task_id},
        message="创建成功",
    )


@router.post(
    "/apply",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_action("funds:write", module="funds"))],
)
def apply_fund(
    data: FundCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """用户经费申请 — 无需管理员权限，所有登录用户均可提交"""
    from app.services.fund_service import FundService
    fund = FundService(db).create_fund_for_user(
        cast(Any, data), authenticated_user_id(current_user), current_user.organization_id,
        status="pending",
        applicant=current_user.full_name or authenticated_username(current_user),
    )
    # 经费申请自动创建审批任务：待审批板块立即可见该经费
    applicant_name = current_user.full_name or authenticated_username(current_user)
    approval_task_id = _submit_fund_approval_task(
        db, fund, current_user,
        change_data=_fund_summary(fund, {"applicant": applicant_name}),
        title=f"经费申请：{fund.name or fund.code or f'#{fund.id}'}（{applicant_name}）",
    )
    return success_response(
        data={"id": fund.id, "approval_task_id": approval_task_id},
        message="申请已提交，等待审批",
    )


@router.put(
    "/{fund_id}",
    dependencies=[Depends(require_action("funds:write", module="funds"))],
)
def update_fund(
    fund_id: int,
    data: FundUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """更新经费记录"""
    require_funds_operator_role(current_user)
    fund = _get_fund_or_404(db, fund_id, current_user)

    # 业务校验：已审批或已拨付的经费不允许随意修改核心字段
    if fund.status not in ["pending", "planned", "rejected"]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="当前状态不允许修改")

    # 变更前快照（用于审批任务变更对比 original_data）
    original_snapshot = _fund_to_dict(fund)

    # exclude_unset: 仅排除客户端未发送的字段，显式传 null 的字段会设为 None（清空）
    changed_by_name = getattr(current_user, "full_name", None) or authenticated_username(current_user)
    changed_fields: Dict[str, Any] = {}

    # 状态机红线：status 不得经通用更新接口写入（否则可绕过审批/附件/里程碑校验直达 approved）
    payload = data.model_dump(exclude_unset=True)
    if "status" in payload:
        requested_status = payload.pop("status")
        if requested_status is not None and requested_status != fund.status:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="经费状态不能直接修改，请使用审批/拨付等专用端点",
            )

    # R2：审批中的经费关键字段冻结 —— 非管理员不得绕过待审批任务改写
    if requires_approval(current_user) and any(
        key in _FUND_FROZEN_WHILE_PENDING for key in payload
    ):
        frozen_changes = []
        for key in payload:
            if key not in _FUND_FROZEN_WHILE_PENDING or not hasattr(fund, key):
                continue
            new_value = _parse_date_value(key, payload[key])
            if key in FUND_MONEY_FIELDS and new_value is not None:
                new_value = quantize_money(new_value)
            if _safe_val(getattr(fund, key)) != _safe_val(new_value):
                frozen_changes.append(key)
        if frozen_changes and _has_pending_fund_approval(db, fund_id):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="经费正在审批中，金额、归属等关键字段已冻结，请等待审批完成或先撤回申请",
            )

    for key, value in payload.items():
        if hasattr(fund, key):
            new_value = _parse_date_value(key, value)
            if key in FUND_MONEY_FIELDS and new_value is not None:
                new_value = quantize_money(new_value)
            old_value = getattr(fund, key)
            # 字段级变更留痕：仅在实际值发生变化时记录
            if _safe_val(old_value) != _safe_val(new_value):
                db.add(FundFieldChange(
                    fund_id=fund.id,
                    field_name=key,
                    old_value=json.dumps(_safe_val(old_value), ensure_ascii=False, default=str),
                    new_value=json.dumps(_safe_val(new_value), ensure_ascii=False, default=str),
                    changed_by=authenticated_user_id(current_user),
                    changed_by_name=changed_by_name,
                ))
                changed_fields[key] = new_value
            setattr(fund, key, new_value)
        else:  # pragma: no cover —— FundUpdate schema 字段在 Fund 模型上全部存在，防御分支不可达
            logger.warning("update_fund: skipping unknown field '%s' on Fund(id=%d)", key, fund_id)

    # 数据变更自动创建审批任务（Requirement 3.2）：经费修改进入待审批板块（含变更对比）
    if changed_fields:
        # 无实际变更时既不落库也不提交（请求体与现值完全一致属幂等 no-op）
        safe_commit(db)
        approval_task_id = _submit_fund_approval_task(
            db, fund, current_user,
            change_data=_fund_summary(fund, changed_fields),
            original_data=original_snapshot,
            title=f"经费变更：{fund.name or fund.code or f'#{fund.id}'}",
        )
        return success_response(
            data={"id": fund.id, "approval_task_id": approval_task_id},
            message="更新成功",
        )
    return success_response(message="更新成功")


@router.delete(
    "/{fund_id}",
    dependencies=[Depends(require_action("funds:write", module="funds"))],
)
def delete_fund(
    fund_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """软删经费记录（置 is_active=False，保留数据以便恢复/审计）"""
    require_funds_operator_role(current_user)
    fund = _get_fund_or_404(db, fund_id, current_user)

    if fund.status != "pending":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="仅允许删除待审批(pending)状态的经费")

    fund.is_active = False
    fund.deleted_at = datetime.now(timezone.utc)
    safe_commit(db)
    return success_response(message="删除成功")


# ============================================================================
# 2. 资金统计 (极致性能优化)
# ============================================================================


@router.get("/statistics/overview")
def fund_statistics_overview(
    year: Optional[int] = Query(None, description="年度（按 Fund.year 过滤，默认全部）"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """经费统计概览 (单次聚合查询，排除软删记录)

    支持按年度统计：预算总额/已执行（fund_budgets）、申请/批准/拨付/使用情况（funds）
    """
    from app.models.fund_budget import FundBudget

    stmt = select(
        func.count(Fund.id).label("total_count"),
        func.coalesce(func.sum(Fund.amount), 0).label("total_amount"),
        # planned 是 FundStatus 的合法取值（规划中），此前统计口径漏了这一档，
        # 前端「规划中」卡片只能恒显 0（与列表里筛得出数据的现象自相矛盾）。
        func.sum(case((Fund.status == "planned", 1), else_=0)).label("planned_count"),
        func.sum(case((Fund.status == "pending", 1), else_=0)).label("pending_count"),
        func.sum(case((Fund.status == "approved", 1), else_=0)).label("approved_count"),
        func.sum(case((Fund.status == "allocated", 1), else_=0)).label("allocated_count"),
        func.sum(case((Fund.status == "in_use", 1), else_=0)).label("in_use_count"),
        func.sum(case((Fund.status == "completed", 1), else_=0)).label("completed_count"),
        func.coalesce(func.sum(Fund.used_amount), 0).label("used_amount"),
        func.coalesce(func.sum(Fund.allocated_amount), 0).label("allocated_amount"),
    ).where(Fund.is_active == True)  # noqa: E712
    if year:
        stmt = stmt.where(Fund.year == year)
    stmt = apply_scope_filter(stmt, current_user, Fund, db=db)

    row = db.execute(stmt).one()

    # 年度预算统计（fund_budgets）
    budget_stmt = db.query(
        func.coalesce(func.sum(FundBudget.budget_amount), 0),
        func.coalesce(func.sum(FundBudget.executed_amount), 0),
    )
    if year:
        budget_stmt = budget_stmt.filter(FundBudget.year == year)
    budget_row = budget_stmt.first()
    budget_total = float(budget_row[0] or 0) if budget_row else 0
    budget_executed = float(budget_row[1] or 0) if budget_row else 0

    budget_total = float(budget_total or 0)
    budget_executed = float(budget_executed or 0)
    total_amount = float(row.total_amount)

    return success_response(data={
        "year": year,
        "total_count": row.total_count,
        "total_amount": total_amount,
        "planned_count": row.planned_count,
        "pending_count": row.pending_count,
        "approved_count": row.approved_count,
        "allocated_count": row.allocated_count,
        "in_use_count": row.in_use_count,
        "completed_count": row.completed_count,
        "used_amount": float(row.used_amount or 0),
        "allocated_amount": float(row.allocated_amount or 0),
        "budget_total": budget_total,
        "budget_executed": budget_executed,
        "budget_remaining": round(budget_total - budget_executed, 4),
        "usage_rate": round((budget_executed / budget_total * 100), 1) if budget_total > 0 else 0,
    })


@router.get("/statistics/multi-dimension")
def fund_statistics_multi_dimension(
    group_by: str = Query("type", description="分组维度: period, type, source, status"),
    fund_type: Optional[str] = Query(None, description="经费类型筛选（与分组维度正交）"),
    start_date: str = Query(None, description="起始日期 YYYY-MM-DD"),
    end_date: str = Query(None, description="结束日期 YYYY-MM-DD"),
    period_type: str = Query("monthly", description="时间粒度: monthly, quarterly, yearly"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """经费多维度统计分析 (利用冗余字段消灭全表扫描，排除软删记录)"""
    stmt = select(Fund).where(Fund.is_active == True)  # noqa: E712
    stmt = apply_scope_filter(stmt, current_user, Fund, db=db)

    try:
        if start_date:
            stmt = stmt.where(Fund.date >= datetime.strptime(start_date, "%Y-%m-%d").date())
        if end_date:
            stmt = stmt.where(Fund.date <= datetime.strptime(end_date, "%Y-%m-%d").date())
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="日期格式错误，请使用 YYYY-MM-DD 格式")

    # 类型筛选：此前前端把类型塞进 `type` 参数，FastAPI 忽略未知 query →
    # 报表页按类型筛选时图形不跟着变（只有表格变），图形与表格口径不一致。
    if fund_type:
        stmt = stmt.where(Fund.fund_type == fund_type)

    agg_cols = [
        func.count(Fund.id).label("count"),
        func.coalesce(func.sum(Fund.amount), 0).label("total_amount"),
        func.coalesce(func.sum(Fund.allocated_amount), 0).label("total_allocated"),
        func.coalesce(func.sum(Fund.used_amount), 0).label("total_used"),
    ]

    if group_by == "period":
        group_col: Any
        if period_type == "quarterly":
            group_col = Fund.year_quarter
        elif period_type == "yearly":
            group_col = Fund.year
        else:
            group_col = Fund.year_month

        stmt = stmt.with_only_columns(
            group_col.label("group_key"), *agg_cols
        ).group_by(group_col).order_by(group_col)

    elif group_by in ("type", "source", "status"):
        col_map = {"type": Fund.fund_type, "source": Fund.fund_source, "status": Fund.status}
        group_col = col_map[group_by]
        stmt = stmt.with_only_columns(group_col.label("group_key"), *agg_cols).group_by(group_col)
    else:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"不支持的分组维度: {group_by}")

    rows = db.execute(stmt).all()

    label_maps = {
        "source": {"military": "专项投资", "government": "政府拨款", "donation": "社会捐赠", "enterprise": "企业投资", "other": "其他"},
        "status": {
            "pending": "待审批", "planned": "规划中", "approved": "已批准",
            "allocated": "已拨付", "in_use": "使用中", "completed": "已完成", "audited": "已审计",
        },
        "type": {
            "project": "项目经费", "operation": "运营经费", "education": "教育帮扶",
            "infrastructure": "基础设施", "emergency": "应急经费", "other": "其他",
        }
    }
    current_map = label_maps.get(group_by, {})

    result = []
    for r in rows:
        key = r.group_key or "未知"
        if not key:  # pragma: no cover —— 上行 or "未知" 保证 key 永非空，防御分支不可达
            continue

        label = str(key) if group_by == "period" else current_map.get(key, key)
        total_amt = float(r.total_amount or 0)
        used_amt = float(r.total_used or 0)

        result.append({
            "label": label,
            "count": r.count,
            "total_amount": round(total_amt, 4),
            "total_allocated": round(float(r.total_allocated or 0), 4),
            "total_used": round(used_amt, 4),
            "utilization_rate": round((used_amt / total_amt * 100), 1) if total_amt > 0 else 0,
        })

    return success_response(data=result)


# ============================================================================
# 3. 资金审批流程 (严格状态机校验)
# ============================================================================


def _transition_status(
    db: Session,
    fund: Fund,
    target_status: str,
    allowed_statuses: List[str],
    *,
    required_attachments: Optional[List[str]] = None,
    operator: Optional[User] = None,
    remark: Optional[str] = None,
    **kwargs,
):
    """内部辅助：状态流转核心逻辑。

    每次合法流转都会落库一条 FundStatusHistory（经费详情-状态变更日志）。

    Args:
        required_attachments: 必需的附件类别列表（如 ["contract", "allocation_order"]）。
            传 None 表示不检查附件；传空列表 [] 表示至少需要一个附件（任意类别）。
        operator: 执行流转的当前用户（记录 operator_id/operator_name）。
        remark: 操作备注/原因（可选）。
    """
    if fund.status not in allowed_statuses:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"状态流转非法：当前状态为 '{fund.status}'，不允许变更为 '{target_status}'"
        )

    # ── 文档强制上传检查 ──
    if required_attachments is not None:
        existing = db.query(FundAttachment).filter(
            FundAttachment.fund_id == fund.id
        ).all()
        existing_categories = {a.category for a in existing if a.category}

        if len(required_attachments) == 0:
            # 空列表 → 至少需要 1 个附件
            if not existing:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="该操作需要至少上传一个附件文档",
                )
        else:
            missing = [c for c in required_attachments if c not in existing_categories]
            if missing:
                labels = {"contract": "合同", "allocation_order": "分配令",
                          "invoice": "发票", "receipt": "收据", "report": "报告"}
                missing_labels = [labels.get(m, m) for m in missing]
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"缺少必需文档: {', '.join(missing_labels)}",
                )

    from_status = fund.status
    fund.status = target_status
    for k, v in kwargs.items():
        if hasattr(fund, k):
            setattr(fund, k, v)
        else:  # noqa: E501 —— 全部调用方仅传 Fund 已有字段（approved_by/allocation_date/start_date/end_date/audit_date），防御分支不可达
            logger.warning("_transition_status: skipping unknown field '%s' on Fund(id=%d)", k, fund.id)

    # 状态变更历史落库（与本次流转同事务提交）
    db.add(FundStatusHistory(
        fund_id=fund.id,
        from_status=from_status,
        to_status=target_status,
        operator_id=getattr(operator, "id", None),
        operator_name=(
            (getattr(operator, "full_name", None) or getattr(operator, "username", None))
            if operator
            else None
        ),
        remark=remark,
        operation_time=datetime.now(timezone.utc),
    ))
    safe_commit(db)

    # T048：状态流转同步写入操作日志（此前仅附件增删两类事件入日志，导致详情页操作日志稀疏）
    try:
        db.add(
            FundOperationLog(
                fund_id=fund.id,
                operation_type=f"status_{target_status}",
                operation_detail=(
                    f"状态流转 -> {target_status}"
                    + (f"；备注: {remark}" if remark else "")
                ),
                operator_id=getattr(operator, "id", None),
                operator_name=getattr(operator, "full_name", None) or getattr(operator, "username", ""),
            )
        )
        safe_commit(db)
    except Exception:  # 日志失败不阻断主流程
        logger.debug("写入状态流转操作日志失败", exc_info=True)


def _assert_can_approve_fund(fund, current_user) -> None:
    """经费「不能自批」守卫（W27 P1，财务内控 / 审计要求）。

    ## 缺陷
    ``approve_fund`` 原先只校验操作角色与数据域，**不校验创建人** ——
    录入人（或其同账号）可以直接审批自己创建的经费记录，"录入—审批"合一，
    资金类数据失去双人复核的意义。

    ## 语义
    * ``FUND_ALLOW_SELF_APPROVAL=True`` → 放行（单操作员部署的显式例外）；
    * 超级管理员 → 放行（单机部署的最终审核人，避免自我死锁）；
    * 其余情况创建人 == 审批人 → 403。

    驳回**不受限**：驳回自己的提交不会让资金流出，且现场常需要自行撤回。
    """
    if getattr(settings, "FUND_ALLOW_SELF_APPROVAL", False):
        return
    if getattr(current_user, "is_superuser", False):
        return
    creator = getattr(fund, "created_by", None)
    if creator is not None and creator == getattr(current_user, "id", None):
        raise HTTPException(
            status_code=403,
            detail="不能审批自己创建的经费记录，请由其他有审批权限的同事复核",
        )


@router.post(
    "/{fund_id}/approve",
    dependencies=[Depends(require_action("funds:write", module="funds"))],
)
def approve_fund(fund_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_funds_operator_role(current_user)
    fund = _get_fund_or_404(db, fund_id, current_user)
    _assert_can_approve_fund(fund, current_user)
    _transition_status(db, fund, "approved", ["pending", "planned"],
                       required_attachments=[],  # 至少需要 1 个附件
                       operator=current_user,
                       approved_by=current_user.full_name or authenticated_username(current_user),
                       approval_date=datetime.now(timezone.utc))
    # 同步完结待审批板块中的关联审批任务（闭环）
    resolved = _resolve_fund_approval_tasks(db, fund, "approve", current_user)
    return success_response(data={"fund_id": fund.id, "resolved_tasks": resolved}, message="审批通过")


@router.post(
    "/{fund_id}/reject",
    dependencies=[Depends(require_action("funds:write", module="funds"))],
)
def reject_fund(
    fund_id: int,
    opinion: Optional[str] = Body(None, embed=True),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_funds_operator_role(current_user)
    fund = _get_fund_or_404(db, fund_id, current_user)
    reason = (opinion or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="驳回原因不能为空")
    _transition_status(db, fund, "rejected", ["pending", "planned"],
                       operator=current_user,
                       remark=reason,
                       approved_by=current_user.full_name or authenticated_username(current_user))
    # 同步驳回待审批板块中的关联审批任务（闭环）
    resolved = _resolve_fund_approval_tasks(db, fund, "reject", current_user, reason=reason)
    return success_response(data={"fund_id": fund.id, "resolved_tasks": resolved}, message="审批驳回")


@router.post(
    "/{fund_id}/allocate",
    dependencies=[Depends(require_action("funds:write", module="funds"))],
)
def allocate_fund(
    fund_id: int,
    milestone_id: Optional[int] = Query(None, description="关联里程碑ID（可选，传入则校验完成状态）"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_funds_operator_role(current_user)
    fund = _get_fund_or_404(db, fund_id, current_user)

    # ── 里程碑-经费绑定检查 ──
    if milestone_id is not None:
        if not fund.project_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="该经费未关联项目，无法绑定里程碑",
            )
        from app.models.project_milestone import ProjectMilestone
        milestone = db.query(ProjectMilestone).filter(
            ProjectMilestone.id == milestone_id,
            ProjectMilestone.project_id == fund.project_id,
        ).first()
        if not milestone:
            raise HTTPException(status_code=404, detail="里程碑不存在或不属于该项目")
        if milestone.status != "completed":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"里程碑未完成（当前状态: {milestone.status}），无法拨付经费",
            )

    _transition_status(db, fund, "allocated", ["approved"],
                       required_attachments=["contract", "allocation_order"],
                       operator=current_user,
                       allocation_date=datetime.now(timezone.utc))
    return success_response(message="经费已拨付")


@router.post(
    "/{fund_id}/start-use",
    dependencies=[Depends(require_action("funds:write", module="funds"))],
)
def start_use_fund(fund_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_funds_operator_role(current_user)
    fund = _get_fund_or_404(db, fund_id, current_user)
    _transition_status(db, fund, "in_use", ["allocated"],
                       operator=current_user,
                       start_date=datetime.now(timezone.utc))
    return success_response(message="经费已开始使用")


@router.post(
    "/{fund_id}/complete",
    dependencies=[Depends(require_action("funds:write", module="funds"))],
)
def complete_fund(fund_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_funds_operator_role(current_user)
    fund = _get_fund_or_404(db, fund_id, current_user)
    _transition_status(db, fund, "completed", ["in_use"],
                       operator=current_user,
                       end_date=datetime.now(timezone.utc))
    return success_response(message="经费使用完成")


@router.post(
    "/{fund_id}/audit",
    dependencies=[Depends(require_action("funds:write", module="funds"))],
)
def audit_fund(fund_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    require_funds_operator_role(current_user)
    fund = _get_fund_or_404(db, fund_id, current_user)
    _transition_status(db, fund, "audited", ["completed"],
                       operator=current_user,
                       audit_date=datetime.now(timezone.utc))
    return success_response(message="经费审计完成")


# ============================================================================
# 4. 帮扶村资金统计 & 历史
# ============================================================================


def _apply_fund_stats_filters(
    stmt,
    *,
    year_start: Optional[int] = None,
    year_end: Optional[int] = None,
    year: Optional[int] = None,
    village_id: Optional[int] = None,
):
    """四个经费统计端点共用的筛选条件（单一口径，避免参数收了不用）。"""
    if year_start:
        stmt = stmt.where(Fund.year >= year_start)
    if year_end:
        stmt = stmt.where(Fund.year <= year_end)
    if year is not None:
        stmt = stmt.where(Fund.year == year)
    if village_id is not None:
        stmt = stmt.where(Fund.village_id == village_id)
    return stmt


@router.get("/supported-village/statistics/by-type")
def fund_stats_by_type(
    year_start: Optional[int] = Query(None),
    year_end: Optional[int] = Query(None),
    year: Optional[int] = Query(None),
    village_id: Optional[int] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    stmt = select(
        Fund.fund_type,
        func.count(Fund.id).label("count"),
        func.coalesce(func.sum(Fund.amount), 0).label("amount")
    ).group_by(Fund.fund_type)
    stmt = _apply_fund_stats_filters(stmt, year_start=year_start, year_end=year_end, year=year, village_id=village_id)
    stmt = stmt.where(Fund.is_active == True)  # noqa: E712
    stmt = apply_scope_filter(stmt, current_user, Fund, db=db)
    rows = db.execute(stmt).all()
    type_labels = {"project": "项目经费", "operation": "运营经费", "education": "教育帮扶",
                   "infrastructure": "基础设施", "emergency": "应急经费", "other": "其他"}
    result = {}
    for r in rows:
        key = r.fund_type or "other"
        result[key] = {
            "fund_type": key,
            "fund_type_label": type_labels.get(key, key),
            "total_investment": float(r.amount),
            "count": r.count,
        }
    return success_response(data=result)


@router.get("/supported-village/statistics/yearly-comparison")
def fund_stats_yearly_comparison(
    year_start: Optional[int] = Query(None),
    year_end: Optional[int] = Query(None),
    year: Optional[int] = Query(None),
    village_id: Optional[int] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    stmt = select(
        Fund.year,
        func.count(Fund.id).label("count"),
        func.coalesce(func.sum(Fund.amount), 0).label("amount"),
        func.coalesce(func.sum(Fund.allocated_amount), 0).label("allocated"),
    ).group_by(Fund.year).order_by(Fund.year)
    stmt = _apply_fund_stats_filters(stmt, year_start=year_start, year_end=year_end, year=year, village_id=village_id)
    stmt = stmt.where(Fund.is_active == True)  # noqa: E712
    stmt = apply_scope_filter(stmt, current_user, Fund, db=db)
    rows = db.execute(stmt).all()
    return success_response(data=[
        {"year": r.year or 0, "total_actual": float(r.amount),
         "total_planned": float(r.allocated), "count": r.count} for r in rows
    ])


@router.get("/supported-village/statistics/utilization-rate")
def fund_stats_utilization(
    year_start: Optional[int] = Query(None),
    year_end: Optional[int] = Query(None),
    year: Optional[int] = Query(None),
    village_id: Optional[int] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    stmt = select(
        func.coalesce(func.sum(Fund.allocated_amount), 0).label("planned"),
        func.coalesce(func.sum(Fund.used_amount), 0).label("actual"),
    ).where(Fund.is_active == True)  # noqa: E712
    stmt = _apply_fund_stats_filters(stmt, year_start=year_start, year_end=year_end, year=year, village_id=village_id)
    stmt = apply_scope_filter(stmt, current_user, Fund, db=db)
    row = db.execute(stmt).one()
    planned = float(row.planned)
    actual = float(row.actual)
    rate = round((actual / planned * 100), 1) if planned > 0 else 0
    return success_response(
        data={
            "overall_utilization_rate": rate,
            "total_actual_investment": actual,
            "total_planned_investment": planned,
        }
    )


@router.get("/supported-village/statistics/summary")
def fund_stats_summary(
    year_start: Optional[int] = Query(None),
    year_end: Optional[int] = Query(None),
    year: Optional[int] = Query(None),
    village_id: Optional[int] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    stmt = select(
        func.count(Fund.id).label("total_count"),
        func.coalesce(func.sum(Fund.amount), 0).label("total_amount"),
        func.coalesce(func.sum(Fund.allocated_amount), 0).label("total_allocated"),
        func.coalesce(func.sum(Fund.used_amount), 0).label("total_used"),
    ).where(Fund.is_active == True)  # noqa: E712
    stmt = _apply_fund_stats_filters(stmt, year_start=year_start, year_end=year_end, year=year, village_id=village_id)
    stmt = apply_scope_filter(stmt, current_user, Fund, db=db)
    row = db.execute(stmt).one()
    return success_response(data={
        "total_count": row.total_count, "total_amount": float(row.total_amount),
        "total_allocated": float(row.total_allocated), "total_used": float(row.total_used),
    })


@router.get("/village/{village_id}/summary")
def village_fund_summary(
    village_id: int,
    year: int = Query(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """帮扶村经费汇总：按年度统计该村所有经费的申请/批准/拨付/使用金额"""
    stmt = select(
        func.count(Fund.id).label("count"),
        func.coalesce(func.sum(Fund.planned_amount), 0).label("planned"),
        func.coalesce(func.sum(Fund.approved_amount), 0).label("approved"),
        func.coalesce(func.sum(Fund.allocated_amount), 0).label("allocated"),
        func.coalesce(func.sum(Fund.used_amount), 0).label("used"),
    ).where(Fund.village_id == village_id, Fund.is_active == True)  # noqa: E712
    if year:
        stmt = stmt.where(Fund.year == year)
    stmt = apply_scope_filter(stmt, current_user, Fund, db=db)
    row = db.execute(stmt).one()
    return success_response(data={
        "village_id": village_id,
        "year": year,
        "fund_count": row.count,
        "planned_amount": float(row.planned),
        "approved_amount": float(row.approved),
        "allocated_amount": float(row.allocated),
        "used_amount": float(row.used),
        "remaining_amount": float(row.approved) - float(row.used),
    })


@router.get("/school/{school_id}/summary")
def school_fund_summary(
    school_id: int,
    year: int = Query(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """帮扶学校经费汇总：按年度统计该校所有经费的申请/批准/拨付/使用金额"""
    stmt = select(
        func.count(Fund.id).label("count"),
        func.coalesce(func.sum(Fund.planned_amount), 0).label("planned"),
        func.coalesce(func.sum(Fund.approved_amount), 0).label("approved"),
        func.coalesce(func.sum(Fund.allocated_amount), 0).label("allocated"),
        func.coalesce(func.sum(Fund.used_amount), 0).label("used"),
    ).where(Fund.school_id == school_id, Fund.is_active == True)  # noqa: E712
    if year:
        stmt = stmt.where(Fund.year == year)
    stmt = apply_scope_filter(stmt, current_user, Fund, db=db)
    row = db.execute(stmt).one()
    return success_response(data={
        "school_id": school_id,
        "year": year,
        "fund_count": row.count,
        "planned_amount": float(row.planned),
        "approved_amount": float(row.approved),
        "allocated_amount": float(row.allocated),
        "used_amount": float(row.used),
        "remaining_amount": float(row.approved) - float(row.used),
    })


@router.get("/{fund_id}/history/status")
def fund_history_status(fund_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """获取经费状态变更历史"""
    _get_fund_or_404(db, fund_id, current_user)
    rows = (
        db.query(FundStatusHistory)
        .filter(FundStatusHistory.fund_id == fund_id)
        .order_by(FundStatusHistory.operation_time.desc())
        .limit(100).all()
    )
    return success_response(data=[{
        "id": r.id, "from_status": r.from_status, "to_status": r.to_status,
        "operator_id": r.operator_id, "operator_name": r.operator_name,
        "operation_time": r.operation_time.isoformat() if r.operation_time else None,
        "remark": r.remark,
    } for r in rows])


@router.get("/{fund_id}/approval-flow")
def fund_approval_flow(fund_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """获取经费审批流程：当前节点 + 状态流转节点列表

    审批流程节点按经费状态机推导：申请(pending) → 审批(approved) → 拨付(allocated)
    → 使用(in_use) → 完成(completed) → 审计(audited)，结合状态日志标注已到达节点。
    """
    fund = _get_fund_or_404(db, fund_id, current_user)
    # 状态机顺序（用于节点排序与高亮）
    flow_order = ["pending", "planned", "approved", "allocated", "in_use", "completed", "audited"]
    nodes = [
        {"status": "pending", "label": "经费申请", "description": "提交经费申请"},
        {"status": "approved", "label": "审批通过", "description": "审核通过待拨付"},
        {"status": "allocated", "label": "拨付", "description": "经费拨付到账"},
        {"status": "in_use", "label": "使用执行", "description": "经费投入使用"},
        {"status": "completed", "label": "完成", "description": "经费使用完成"},
        {"status": "audited", "label": "审计归档", "description": "审计通过归档"},
    ]
    # 已到达节点：状态日志中出现过该状态，或当前状态已超越该节点
    reached = {r.to_status for r in db.query(FundStatusHistory).filter(FundStatusHistory.fund_id == fund_id).all()}
    current_idx = flow_order.index(fund.status) if fund.status in flow_order else -1
    nodes_out = []
    for i, n in enumerate(nodes):
        nodes_out.append({
            **n,
            "reached": n["status"] in reached or (current_idx >= 0 and i <= current_idx),
            "current": fund.status == n["status"],
        })
    return success_response(data={
        "fund_id": fund_id,
        "current_status": fund.status,
        "current_approver": fund.approved_by,
        "approval_date": fund.approval_date.isoformat() if fund.approval_date else None,
        "nodes": nodes_out,
    })


@router.get("/{fund_id}/history/fields")
def fund_history_fields(fund_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """获取经费字段变更历史"""
    _get_fund_or_404(db, fund_id, current_user)
    from app.models.fund_history import FundFieldChange
    rows = (
        db.query(FundFieldChange)
        .filter(FundFieldChange.fund_id == fund_id)
        .order_by(FundFieldChange.changed_at.desc())
        .limit(100).all()
    )
    items = [{
        "id": r.id, "field_name": r.field_name, "old_value": r.old_value,
        "new_value": r.new_value, "changed_by": r.changed_by,
        "changed_by_name": r.changed_by_name,
        "changed_at": r.changed_at.isoformat() if r.changed_at else None,
    } for r in rows]
    return ok_list(items, len(items))


@router.get("/{fund_id}/history/operations")
def fund_history_operations(
    fund_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """获取经费操作日志"""
    _get_fund_or_404(db, fund_id, current_user)
    rows = (
        db.query(FundOperationLog)
        .filter(FundOperationLog.fund_id == fund_id)
        .order_by(FundOperationLog.created_at.desc())
        .limit(100).all()
    )
    items = [{
        "id": r.id, "operation_type": r.operation_type,
        "operation_detail": r.operation_detail, "operator_name": r.operator_name,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    } for r in rows]
    return ok_list(items, len(items))


# ============================================================================
# 5. 附件管理 (静态路由放在动态 /{fund_id}/* 之前以提高匹配优先级)
# ============================================================================


@router.get("/attachments/{attachment_id}/download")
async def download_fund_attachment(
    attachment_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """下载经费附件"""
    att = db.query(FundAttachment).filter(FundAttachment.id == attachment_id).first()
    if not att:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="附件不存在")

    # 数据隔离：校验附件所属经费的访问权限（防止跨组织下载）
    _get_fund_or_404(db, cast(int, att.fund_id), current_user)

    return get_attachment_response(
        file_path=cast(str, att.file_path),
        filename=cast(str, att.file_name),
        media_type=att.file_type or "application/octet-stream",
    )


@router.get("/attachments/{attachment_id}/preview")
async def preview_fund_attachment(
    attachment_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """预览经费附件（支持图片/PDF/文本等常见格式）"""
    att = db.query(FundAttachment).filter(FundAttachment.id == attachment_id).first()
    if not att:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="附件不存在")

    # 数据隔离：校验附件所属经费的访问权限（防止跨组织预览）
    _get_fund_or_404(db, cast(int, att.fund_id), current_user)

    # 推断 MIME 类型以决定是否内联显示
    mime_type, _ = mimetypes.guess_type(cast(str, att.file_path))
    if not mime_type:
        mime_type = att.file_type or "application/octet-stream"

    # 2026-11-07 深审 P1：只允许安全的二进制类型内联；text/html、image/svg+xml
    # 等可执行类型一律走下载（同源 /uploads + 无 sandbox iframe 会形成存储型 XSS）。
    inline_types = (
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    use_inline = any(mime_type.startswith(t) for t in inline_types)

    return get_attachment_response(
        file_path=cast(str, att.file_path),
        filename=cast(str, att.file_name),
        media_type=mime_type,
        inline=use_inline,
    )


@router.delete(
    "/attachments/{attachment_id}",
    dependencies=[Depends(require_action("funds:write", module="funds"))],
)
async def delete_fund_attachment(
    attachment_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """删除经费附件

    自动记录 FundOperationLog + write_work_log
    """
    att = db.query(FundAttachment).filter(FundAttachment.id == attachment_id).first()
    if not att:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="附件不存在")

    # 数据隔离：校验附件所属经费的访问权限（防止跨组织删除）
    _get_fund_or_404(db, cast(int, att.fund_id), current_user)

    fund_id = att.fund_id
    file_name = getattr(att, "file_name", "unknown")
    file_path = cast(str, att.file_path)

    # 删除数据库记录
    db.delete(att)

    # 记录操作日志
    op_log = FundOperationLog(
        fund_id=fund_id,
        operation_type="attachment_delete",
        operation_detail=f"删除附件: {file_name}",
        operator_id=authenticated_user_id(current_user),
        operator_name=getattr(current_user, "full_name", None) or authenticated_username(current_user),
    )
    db.add(op_log)
    safe_commit(db)

    # 删除磁盘文件（使用统一工具，放在 commit 之后；传 db 启用引用计数：
    # 仍有其它业务引用同一内容时仅递减计数、保留物理文件）
    delete_attachment_file(file_path, db=db)

    write_work_log(
        db, "fund", "delete_attachment", fund_id, file_name,
        user_id=authenticated_user_id(current_user), username=getattr(current_user, "username", "系统"),
    )
    return success_response(message="删除成功")


@router.get("/{fund_id}/attachments")
async def list_fund_attachments(
    fund_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """获取经费附件列表"""
    _get_fund_or_404(db, fund_id, current_user)

    attachments = (
        db.query(FundAttachment)
        .filter(FundAttachment.fund_id == fund_id)
        .order_by(FundAttachment.created_at.desc())
        .all()
    )
    items = [a.to_dict() for a in attachments]
    return ok_list(items, len(items))


@router.post(
    "/{fund_id}/attachments",
    dependencies=[Depends(require_action("funds:write", module="funds"))],
)
async def upload_fund_attachment(
    fund_id: int,
    file: UploadFile = File(...),
    category: Optional[str] = "other",
    description: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """上传经费附件"""
    _get_fund_or_404(db, fund_id, current_user)

    # 使用统一上传工具（传 db 启用内容 hash 去重 / FileBlob 引用计数登记）
    file_info = await save_upload_file(
        file=file,
        sub_dir=f"funds/{fund_id}",
        db=db,
    )

    # 保存数据库记录
    uploaded_by = getattr(current_user, "full_name", None) or authenticated_username(current_user)
    attachment = FundAttachment(
        fund_id=fund_id,
        file_name=file_info["file_name"],
        file_path=file_info["file_path"],
        file_size=file_info["file_size"],
        file_type=file_info["file_type"],
        category=category or "other",
        description=description or "",
        uploaded_by=uploaded_by,
    )
    db.add(attachment)

    # 记录操作日志
    op_log = FundOperationLog(
        fund_id=fund_id,
        operation_type="attachment_upload",
        operation_detail=f"上传附件: {file_info['file_name']} (分类: {category or 'other'})",
        operator_id=authenticated_user_id(current_user),
        operator_name=uploaded_by,
    )
    db.add(op_log)

    safe_commit(db)
    db.refresh(attachment)

    write_work_log(
        db, "fund", "upload_attachment", fund_id,
        file_info["file_name"],
        user_id=authenticated_user_id(current_user), username=getattr(current_user, "username", "系统"),
        detail=f"分类: {category or 'other'}",
    )
    return success_response(data=attachment.to_dict(), message="上传成功")

# ── 回收站：恢复 / 彻底删除（通用工厂挂载） ──
from app.api.v1.recycle_bin import (  # noqa: E402 —— 路由尾部挂载
    register_recycle_bin_routes as _register_rb_fund)

_register_rb_fund(
    router, model=Fund, resource="经费",
)


# ============================================================================
# 经费凭证 OCR（W22 · 契约 §2 / §4）
# ============================================================================

# 凭证图片上限：10MB（带长度分块读，超限 413；与全库上传限长口径一致）
_OCR_VOUCHER_MAX_BYTES = 10 * 1024 * 1024


def _ocr_unavailable_response() -> JSONResponse:
    """OCR 引擎不可用时的 503 降级响应（前端提示手工录入，不阻断业务）"""
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "success": False,
            "code": 503,
            "message": "OCR 引擎不可用，请手工录入金额与日期",
        },
    )


@router.post(
    "/ocr-voucher",
    summary="经费凭证 OCR 识别",
    dependencies=[Depends(require_action("funds:write", module="funds"))],
)
async def ocr_voucher(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    """识别经费凭证图片 → ``{text, amount, date, confidence, engine}``

    - 引擎不可用：503 降级（前端提示手工录入，不阻断经费业务）；
    - 图片为空 / 非图片 / 识别失败：400；
    - 依赖懒加载，首次调用初始化约 1~2s，之后复用引擎实例。
    """
    if not ocr_service.available():
        return _ocr_unavailable_response()
    content = await read_upload_with_limit(
        file,
        _OCR_VOUCHER_MAX_BYTES,
        limit_label="凭证图片",
    )
    if not content:
        raise HTTPException(status_code=400, detail="凭证图片内容为空")
    try:
        with Image.open(io.BytesIO(content)) as image:
            image.verify()
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="不是有效的图片文件") from exc
    try:
        # OCR 是 CPU/模型推理，必须离开事件循环；否则单次识别会阻塞健康检查、
        # 登录和其他并发请求（首次加载模型还需 1~2 秒）。
        result = await run_in_thread(ocr_service.recognize, content)
    except ocr_service.OCRUnavailableError:
        return _ocr_unavailable_response()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info(
        "经费凭证 OCR 识别成功: user=%s, amount=%s, date=%s",
        getattr(current_user, "username", "unknown"),
        result.get("amount"),
        result.get("date"),
    )
    return success_response(data=result, message="识别成功")
