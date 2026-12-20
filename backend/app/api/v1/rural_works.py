"""
乡村工作API路由
Rural Work API Routes
"""

import logging
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.api.v1.deps import require_action
from app.core.database import get_db
from app.core.exceptions import NotFoundException
from app.core.response import ok_list
from app.core.security import get_current_user
from app.interfaces.schemas.responses import ResponseModel
from app.models.rural_work import RuralWork
from app.models.user import User
from app.schemas.rural_work import (
    RuralWorkCreate,
    RuralWorkUpdate,
)
from app.services.approval_gate import (
    DELETED_KEY,
    apply_field_changes,
    is_delete_marker,
    open_change_approval,
    requires_approval,
)
from app.services.approval_workflow_service import (
    ApprovalWorkflowService,
    submit_entity_change_approval,
)
from app.services.rural_work_service import RuralWorkService

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/rural-works", tags=["乡村工作"])


def _apply_rural_work_approval_result(db, task) -> None:
    """审批终态**真正回写**乡村工作（W27 真门禁，注册到 ApprovalWorkflowService）。

    历史缺陷：本处理器是空实现 ``_ = (db, task)``，而变更在提交时已即时落库 ——
    审批「通过/驳回」对乡村工作零效果（W26 检测 C2「审批伪闭环」）。现语义：

    * 仅 ``approved`` 终态回写；驳回不做任何事（实体保持原值）；
    * ``change_data`` 带删除标记（``__deleted__``）→ 按 ``ids``（批量）或
      ``entity_id``（单条）物理删除（模型无软删列）；
    * 否则把 ``change_data`` 中的可写字段写入实体（日期字符串转回 datetime）。

    实体不存在（并发删除）→ 记 WARNING 放弃，不抛错。
    """
    if getattr(task, "status", None) != "approved":
        return
    data = getattr(task, "change_data", None) or {}
    entity_id = getattr(task, "entity_id", None)

    if is_delete_marker(data):
        raw_ids = data.get("ids") or ([entity_id] if entity_id else [])
        ids = []
        for raw in raw_ids:
            try:
                ids.append(int(raw))
            except (TypeError, ValueError):
                continue
        if not ids:
            logger.warning(
                "乡村工作审批回写：删除任务缺少有效 id（task=%s）",
                getattr(task, "id", None),
            )
            return
        db.query(RuralWork).filter(RuralWork.id.in_(ids)).delete(synchronize_session=False)
        db.flush()
        return

    if not entity_id:
        logger.warning(
            "乡村工作审批回写：任务缺少 entity_id（task=%s）", getattr(task, "id", None)
        )
        return
    work = db.query(RuralWork).filter(RuralWork.id == entity_id).first()
    if work is None:
        logger.warning(
            "乡村工作审批回写：记录不存在，放弃（work_id=%s task=%s）",
            entity_id,
            getattr(task, "id", None),
        )
        return
    changes = dict(data)
    for field in ("start_date", "end_date"):
        value = changes.get(field)
        if isinstance(value, str):
            try:
                changes[field] = datetime.fromisoformat(value)
            except ValueError:
                # 非法日期不写入（保留原值），避免审批回写把库内日期清空
                changes.pop(field, None)
    applied = apply_field_changes(work, changes)
    if applied == 0:
        logger.info(
            "乡村工作审批回写：无字段需要应用（work_id=%s task=%s）",
            entity_id,
            getattr(task, "id", None),
        )
    db.flush()


def _approval_change_data(data) -> dict:
    """把更新入参转为审批 ``change_data``（JSON 列可序列化）。"""
    if hasattr(data, "model_dump"):
        payload = data.model_dump(exclude_unset=True)
    else:
        payload = dict(data or {})
    for key in ("start_date", "end_date"):
        value = payload.get(key)
        if isinstance(value, datetime):
            payload[key] = value.isoformat()
    return payload


ApprovalWorkflowService.register_entity_apply_handler("rural_work", _apply_rural_work_approval_result)


def _parse_query_date(val: Optional[str]) -> Optional[datetime]:
    """将查询参数中的日期字符串安全转换为 datetime"""
    if not val or not val.strip():
        return None
    val = val.strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(val, fmt)
        except ValueError:
            continue
    return None


@router.get("")
async def list_rural_works(
    skip: int = Query(0, ge=0, description="跳过记录数"),
    limit: int = Query(10, ge=1, le=500, description="每页记录数"),
    status: Optional[str] = Query(None, description="状态筛选"),
    type: Optional[str] = Query(None, description="类型筛选"),
    village_id: Optional[int] = Query(None, description="村庄ID筛选"),
    search: Optional[str] = Query(None, description="搜索关键词"),
    start_date: Optional[str] = Query(None, description="开始日期筛选 (YYYY-MM-DD)"),
    end_date: Optional[str] = Query(None, description="结束日期筛选 (YYYY-MM-DD)"),
    year: Optional[int] = Query(None, description="年度筛选"),
    order_by: str = Query("created_at", description="排序字段"),
    order_desc: bool = Query(True, description="是否降序"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """获取乡村工作列表"""
    service = RuralWorkService(db)
    works, total = service.get_rural_works(
        skip=skip,
        limit=limit,
        status=status,
        type=type,
        village_id=village_id,
        search=search,
        # 服务层自行解析 ISO 字符串（datetime 传进 fromisoformat 会抛 TypeError），这里保持原始查询串
        start_date=start_date,
        end_date=end_date,
        year=year,
        order_by=order_by,
        order_desc=order_desc,
        current_user=current_user,
    )
    page = (skip // limit + 1) if limit > 0 else 1
    return ok_list(items=works, total=total, page=page, page_size=limit)


@router.get("/statistics/summary", response_model=ResponseModel)
async def get_statistics(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """获取乡村工作统计数据"""
    service = RuralWorkService(db)
    stats = service.get_statistics(current_user=current_user)
    return ResponseModel(code=200, data=stats.model_dump(), message="success")


@router.get("/villages", response_model=ResponseModel)
async def get_villages_for_select(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """获取村庄列表（用于下拉选择）"""
    service = RuralWorkService(db)
    villages = service.get_villages_for_select(current_user=current_user)
    return ResponseModel(code=200, data=villages, message="success")


@router.get("/report/generate", response_model=ResponseModel)
async def generate_work_report(
    year: Optional[int] = Query(None, description="年度"),
    start_date: Optional[str] = Query(None, description="开始日期 (YYYY-MM-DD)"),
    end_date: Optional[str] = Query(None, description="结束日期 (YYYY-MM-DD)"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """生成工作报告汇总数据"""
    service = RuralWorkService(db)
    report = service.generate_work_report(
        year=year,
        start_date=_parse_query_date(start_date),
        end_date=_parse_query_date(end_date),
        current_user=current_user,
    )
    return ResponseModel(code=200, data=report, message="success")


@router.get("/years", response_model=ResponseModel)
async def get_available_years(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """获取可用年份列表"""
    service = RuralWorkService(db)
    years = service.get_available_years()
    return ResponseModel(code=200, data=years, message="success")


@router.get("/{work_id}", response_model=ResponseModel)
async def get_rural_work(
    work_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """获取单个乡村工作详情"""
    service = RuralWorkService(db)
    work = service.get_rural_work_by_id(work_id, current_user=current_user)
    if not work:
        raise NotFoundException("工作不存在")
    return ResponseModel(code=200, data=work, message="success")


@router.post(
    "",
    response_model=ResponseModel,
    dependencies=[Depends(require_action("rural-works:write", module="rural-works"))],
)
async def create_rural_work(
    data: RuralWorkCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """创建乡村工作"""
    service = RuralWorkService(db)
    try:
        work = service.create_rural_work(
            data, current_user.id,
            organization_id=getattr(current_user, "organization_id", None),
        )
    except ValueError as e:
        # 悬挂 village_id 等 业务校验失败 → 400（避免 IntegrityError 裸 500）
        raise HTTPException(status_code=400, detail=str(e))
    # 数据变更自动创建审批任务（Requirement 3.2）：乡村工作新增进入待审批板块
    work_id = work.get("id")
    approval_task_id = None
    if work_id:
        approval_task_id = submit_entity_change_approval(
            db,
            entity_type="rural_work",
            entity_id=work_id,
            submitter_id=current_user.id,
            title=f"乡村工作新增：{work.get('name') or f'#{work_id}'}",
            change_data=work,
        )
    work["approval_task_id"] = approval_task_id
    return ResponseModel(code=200, data=work, message="创建成功")


@router.put(
    "/{work_id}",
    response_model=ResponseModel,
    dependencies=[Depends(require_action("rural-works:write", module="rural-works"))],
)
async def update_rural_work(
    work_id: int,
    data: RuralWorkUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """更新乡村工作

    W27 真门禁：非管理员的变更**不落库**，只登记待审批任务，审批通过后由
    ``_apply_rural_work_approval_result`` 写入；管理员直通（单机运维闭环）。
    """
    service = RuralWorkService(db)
    old = service.get_rural_work_by_id(work_id, current_user=current_user)
    if not old:
        raise NotFoundException("工作不存在")

    # ── W27 真门禁：非管理员不落库，只登记待审批变更 ──
    if requires_approval(current_user):
        pending_task_id = open_change_approval(
            db,
            current_user=current_user,
            entity_type="rural_work",
            entity_id=work_id,
            title=f"乡村工作变更：{old.get('name') or f'#{work_id}'}",
            change_data=_approval_change_data(data),
            original_data=old,
        )
        return ResponseModel(
            code=200,
            data={
                "id": work_id,
                "approval_task_id": pending_task_id,
                "pending_approval": True,
            },
            message="变更已提交审批，审批通过后生效",
        )

    try:
        work = service.update_rural_work(work_id, data, current_user.id, current_user=current_user)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not work:
        raise NotFoundException("工作不存在")
    # W27：管理员直通路径不再创建审批任务 —— 变更已生效，再建任务只会产生
    # 「已通过但无事可做」的伪任务（W26 检测 C2）。
    return ResponseModel(code=200, data=work, message="更新成功")


@router.delete(
    "/{work_id}",
    response_model=ResponseModel,
    dependencies=[Depends(require_action("rural-works:write", module="rural-works"))],
)
async def delete_rural_work(
    work_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """删除乡村工作

    W27 真门禁：非管理员的删除**不落库**，只登记待审批任务，审批通过后由
    ``_apply_rural_work_approval_result`` 物理删除；管理员直通。
    """
    service = RuralWorkService(db)
    old = service.get_rural_work_by_id(work_id, current_user=current_user)
    if not old:
        raise NotFoundException("工作不存在")

    if requires_approval(current_user):
        pending_task_id = open_change_approval(
            db,
            current_user=current_user,
            entity_type="rural_work",
            entity_id=work_id,
            title=f"乡村工作删除：{old.get('name') or f'#{work_id}'}",
            change_data={DELETED_KEY: True, "name": old.get("name")},
            original_data=old,
        )
        return ResponseModel(
            code=200,
            data={
                "id": work_id,
                "approval_task_id": pending_task_id,
                "pending_approval": True,
            },
            message="删除已提交审批，审批通过后生效",
        )

    result = service.delete_rural_work(work_id, current_user.id, current_user=current_user)
    if not result:
        raise NotFoundException("工作不存在")
    # W27：管理员直通不建伪任务；审计由 service 内的 write_work_log 承担。
    return ResponseModel(code=200, message="删除成功")


@router.post(
    "/batch-delete",
    response_model=ResponseModel,
    dependencies=[Depends(require_action("rural-works:write", module="rural-works"))],
)
async def batch_delete_rural_works(
    payload: dict,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """批量删除乡村工作

    前端发送 ``{"ids": [1, 2, 3]}``，此处兼容该格式。
    """
    ids: List[int] = payload.get("ids", []) if isinstance(payload, dict) else []
    if not ids:
        return ResponseModel(code=200, data={"deleted": 0}, message="无待删除记录")

    # W27 真门禁：非管理员不落库，只登记一条待审批批量删除任务
    if requires_approval(current_user):
        pending_task_id = open_change_approval(
            db,
            current_user=current_user,
            entity_type="rural_work",
            entity_id=0,
            title=f"乡村工作批量删除：{len(ids)} 条",
            change_data={
                DELETED_KEY: True,
                "ids": ids,
                "deleted_count": len(ids),
            },
        )
        return ResponseModel(
            code=200,
            data={
                "deleted": 0,
                "approval_task_id": pending_task_id,
                "pending_approval": True,
            },
            message="批量删除已提交审批，审批通过后生效",
        )

    service = RuralWorkService(db)
    deleted = service.batch_delete(ids, current_user=current_user)

    # 批量记录工作日志
    try:
        from app.services.work_log_service import write_work_log

        write_work_log(
            db, "rural_work", "batch_delete", 0, f"批量删除{deleted}条",
            user_id=current_user.id,
            detail=f"批量删除乡村工作: ids={ids}",
        )
    except Exception:
        logger.debug("记录工作日志失败")

    # W27：管理员直通不建伪任务；审计由上方 write_work_log 承担。
    return ResponseModel(
        code=200, data={"deleted": deleted}, message=f"成功删除{deleted}条记录"
    )
