"""
报表导出API路由
提供报表导出和订阅管理接口
Feature: data - analytics - enhancement
Requirements: 19.3 - 19.5, 3.1, 3.5
"""
import io
import json
import logging
from datetime import datetime
from typing import List, Optional, cast
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.utils.helpers import safe_json_loads
from app.utils.time_utils import utcnow

from app.core.database import get_db
from app.core.response import ok_list, success_response
from app.core.security import get_current_user
from app.models.supported_village import ReportSubscription
from app.schemas.supported_village import (
    DrillDownQuery,
    ExportQuery,
    ReportSubscriptionCreate,
    ReportSubscriptionResponse,
    ReportSubscriptionUpdate,
)
from app.services.analytics_service import AnalyticsService
from app.services.report_service import ReportService
# B1 下沉（架构评估）：数据域过滤经服务层统一入口，不再直接调用核心原语
from app.services.data_scope_query import scoped_filter
from app.core.transaction import safe_commit

logger = logging.getLogger(__name__)


def _safe_output_dir(raw: Optional[str]) -> Optional[str]:
    """订阅输出目录限制（2026-11-07 深度审计 P1）。

    原实现把用户可控的 ``output_dir`` 直接落库，调度任务 ``mkdir(parents=True)``
    后写文件，可指向任意本机目录甚至 UNC 共享。这里强制 realpath 必须落在
    系统上传目录内；空值保持 None（调度侧回退默认目录）。
    """
    if not raw:
        return None
    import os

    from app.utils.paths import get_runtime_uploads_path

    base = os.path.realpath(str(get_runtime_uploads_path()))
    target = os.path.realpath(os.path.expanduser(str(raw)))
    try:
        common = os.path.commonpath([base, target])
    except ValueError:
        common = ""
    if common != base:
        raise HTTPException(status_code=400, detail="订阅输出目录必须位于系统上传目录内")
    return target


router = APIRouter(prefix="/reports", tags=["报表管理"])


def get_report_service(db: Session = Depends(get_db)) -> ReportService:
    """获取报表服务实例"""
    return ReportService(db)


def get_analytics_service(db: Session = Depends(get_db)) -> AnalyticsService:
    """获取分析服务实例"""
    return AnalyticsService(db)


# ==================== 报表导出接口 ====================


@router.post("/export/excel")
async def export_excel(
    query: ExportQuery, current_user=Depends(get_current_user), service: ReportService = Depends(get_report_service)
):
    """
    导出Excel报表

    Args:
        query: 导出查询参数
            - year: 导出年份
            - village_ids: 帮扶村ID列表（可选）
            - include_sections: 包含的数据板块

    Returns:
        Excel文件流
    """
    try:
        # ReportService methods are async (return coroutines) and expect a plain
        # dict — previously the ExportQuery pydantic model was passed without
        # ``await``, which would crash with TypeError at runtime.
        query_params = query.model_dump()
        excel_bytes = await service.export_to_excel(query_params, user=current_user)
        filename = await service.get_export_filename(query_params)

        return StreamingResponse(
            io.BytesIO(excel_bytes),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
        )
    except Exception as e:
        logger.error("导出Excel失败: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="导出失败，请稍后重试或联系管理员")


@router.post("/export/pdf")
async def export_pdf(
    query: ExportQuery, current_user=Depends(get_current_user), service: ReportService = Depends(get_report_service)
):
    """
    导出PDF报表

    Args:
        query: 导出查询参数

    Returns:
        PDF文件流
    """
    try:
        # 强制设置格式为PDF
        query.format = "pdf"
        query_params = query.model_dump()
        pdf_bytes = await service.export_to_pdf(query_params, user=current_user)
        filename = await service.get_export_filename(query_params)

        return StreamingResponse(
            io.BytesIO(pdf_bytes),
            media_type="application/pdf",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
        )
    except ImportError:  # pragma: no cover - 可选依赖未安装时的功能降级分支
        raise HTTPException(status_code=501, detail="PDF导出功能未启用，请安装reportlab库")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error("导出PDF失败: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="导出失败，请稍后重试或联系管理员")


@router.get("/export/comprehensive/{year}")
async def export_comprehensive_report(
    year: int,
    village_ids: Optional[str] = Query(None, description="帮扶村ID列表，逗号分隔"),
    current_user=Depends(get_current_user),
    service: ReportService = Depends(get_report_service),
):
    """
    导出综合报表

    Args:
        year: 报表年份
        village_ids: 帮扶村ID列表（逗号分隔）

    Returns:
        Excel文件流
    """
    try:
        ids = None
        if village_ids:
            ids = [int(id.strip()) for id in village_ids.split(",") if id.strip()]

        # export_comprehensive_report is async — must be awaited
        excel_bytes = await service.export_comprehensive_report(year, ids, user=current_user)
        filename = f"帮扶村综合报表_{year}年_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"

        return StreamingResponse(
            io.BytesIO(excel_bytes),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
        )
    except Exception as e:
        logger.error("导出Excel失败: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="导出失败，请稍后重试或联系管理员")


# ==================== 数据分析接口 ====================


@router.get("/analytics/filter-options")
async def get_filter_options(
    current_user=Depends(get_current_user), service: AnalyticsService = Depends(get_analytics_service)
):
    """获取所有可用的筛选选项（按调用者数据域收敛）"""
    try:
        return service.get_filter_options(current_user)
    except Exception as e:
        logger.error("获取筛选选项失败: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="获取筛选选项失败，请稍后重试或联系管理员")


@router.post("/analytics/filter")
async def filter_villages(
    filters: dict,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    current_user=Depends(get_current_user),
    service: AnalyticsService = Depends(get_analytics_service),
):
    """
    多维度筛选帮扶村

    Args:
        filters: 筛选条件
        page: 页码
        page_size: 每页数量

    Returns:
        筛选结果
    """
    try:
        # filter_villages 返回元组 (items, total)：items 为 ORM 对象列表，
        # total 为总记录数。由路由层负责字段序列化。
        villages, total = service.filter_villages(filters, page, page_size, user=current_user)
        pages = (total + page_size - 1) // page_size

        return ok_list(
            items=[
                {
                    "id": v.id,
                    "sequence_no": v.sequence_no,
                    "department": v.department,
                    "support_unit": v.support_unit,
                    "village_name": v.village_name,
                    "region_scope": v.region_scope,
                    "is_three_regions": v.is_three_regions,
                    "is_key_county": v.is_key_county,
                    "is_provincial_demo": v.is_provincial_demo,
                }
                for v in villages
            ],
            total=total,
            page=page,
            page_size=page_size,
            pages=pages,
        )
    except Exception as e:
        logger.error("帮扶村筛选查询失败: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="查询失败，请稍后重试或联系管理员")


@router.post("/analytics/drill-down")
async def drill_down(
    query: DrillDownQuery,
    current_user=Depends(get_current_user),
    service: AnalyticsService = Depends(get_analytics_service),
):
    """
    数据钻取查询

    Args:
        query: 钻取查询参数

    Returns:
        钻取结果
    """
    try:
        # drill_down expects a plain dict, not a pydantic model
        return service.drill_down(query.model_dump(), current_user)
    except Exception as e:
        logger.error("数据钻取查询失败: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="查询失败，请稍后重试或联系管理员")


@router.post("/analytics/compare-villages")
async def compare_villages(
    village_ids: List[int],
    year: int = Query(..., ge=2020, le=2030),
    metrics: Optional[List[str]] = None,
    current_user=Depends(get_current_user),
    service: AnalyticsService = Depends(get_analytics_service),
):
    """
    对比多个帮扶村的数据

    Args:
        village_ids: 帮扶村ID列表
        year: 对比年份
        metrics: 对比指标列表

    Returns:
        对比结果
    """
    try:
        return service.compare_villages(village_ids, year, metrics, current_user)
    except Exception as e:
        logger.error("帮扶村对比查询失败: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="查询失败，请稍后重试或联系管理员")


@router.get("/analytics/compare-years/{village_id}")
async def compare_years(
    village_id: int,
    years: str = Query(..., description="年份列表，逗号分隔"),
    metrics: Optional[str] = Query(None, description="指标列表，逗号分隔"),
    current_user=Depends(get_current_user),
    service: AnalyticsService = Depends(get_analytics_service),
):
    """
    对比同一帮扶村不同年份的数据

    Args:
        village_id: 帮扶村ID
        years: 年份列表（逗号分隔）
        metrics: 指标列表（逗号分隔）

    Returns:
        对比结果
    """
    try:
        year_list = [int(y.strip()) for y in years.split(",") if y.strip()]
        metric_list = None
        if metrics:
            metric_list = [m.strip() for m in metrics.split(",") if m.strip()]

        return service.compare_years(village_id, year_list, metric_list, current_user)
    except ValueError:
        raise HTTPException(status_code=400, detail="参数格式错误，请稍后重试或联系管理员")
    except Exception as e:
        logger.error("年份对比查询失败: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="查询失败，请稍后重试或联系管理员")


@router.get("/analytics/summary")
async def get_summary_statistics(
    year: Optional[int] = Query(None, ge=2020, le=2030),
    department: Optional[str] = None,
    is_three_regions: Optional[bool] = None,
    is_key_county: Optional[bool] = None,
    current_user=Depends(get_current_user),
    service: AnalyticsService = Depends(get_analytics_service),
):
    """
    获取汇总统计数据

    Args:
        year: 统计年份
        department: 部门筛选
        is_three_regions: 三区三州筛选
        is_key_county: 重点帮扶县筛选

    Returns:
        汇总统计结果
    """
    try:
        # Explicit ``dict`` annotation so mypy accepts both str and bool values
        filters: dict = {}
        if department:
            filters["department"] = department
        if is_three_regions is not None:
            filters["is_three_regions"] = is_three_regions
        if is_key_county is not None:
            filters["is_key_county"] = is_key_county

        return service.get_summary_statistics(filters, year, current_user)
    except Exception as e:
        logger.error("汇总统计查询失败: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="查询失败，请稍后重试或联系管理员")


# ==================== 报表订阅接口 ====================


def _normalize_subscription_format(value: Optional[str]) -> str:
    """归一导出格式字面量（excel -> xlsx；空值回退 xlsx）。"""
    text = (value or "xlsx").strip().lower()
    if text == "excel":
        return "xlsx"
    return text


def _create_subscription_format(subscription: ReportSubscriptionCreate) -> str:
    """按调用方显式传入的字段确定导出格式（format 优先，其次 output_format，缺省 xlsx）。"""
    fields_set = subscription.model_fields_set
    if "format" in fields_set:
        return _normalize_subscription_format(subscription.format)
    if "output_format" in fields_set:
        return _normalize_subscription_format(subscription.output_format)
    return "xlsx"


@router.post("/subscriptions", response_model=ReportSubscriptionResponse)
async def create_subscription(
    subscription: ReportSubscriptionCreate, current_user=Depends(get_current_user), db: Session = Depends(get_db)
):
    """
    创建报表订阅

    Args:
        subscription: 订阅配置

    Returns:
        创建的订阅信息
    """
    try:
        # 创建订阅记录（format 为调度唯一读取列；output_format 保持同值镜像）
        export_format = _create_subscription_format(subscription)
        db_subscription = ReportSubscription(
            user_id=current_user.id,
            name=subscription.name,
            report_type=subscription.report_type,
            format=export_format,
            year=subscription.year,
            village_ids=json.dumps(subscription.village_ids) if subscription.village_ids else None,
            include_sections=json.dumps(subscription.include_sections) if subscription.include_sections else None,
            frequency=subscription.frequency,
            send_day=subscription.send_day,
            send_time=subscription.send_time,
            email=subscription.email,
            output_dir=_safe_output_dir(subscription.output_dir),
            output_format=export_format,
            is_active=True,
        )

        db.add(db_subscription)
        safe_commit(db)
        db.refresh(db_subscription)

        # 转换响应
        return _subscription_to_response(db_subscription)
    except Exception as e:
        logger.error("创建报表订阅失败: %s", e, exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="创建订阅失败，请稍后重试或联系管理员")


@router.get("/subscriptions")
async def list_subscriptions(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    is_active: Optional[bool] = None,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    获取当前用户的报表订阅列表

    Args:
        page: 页码
        page_size: 每页数量
        is_active: 是否只显示启用的订阅

    Returns:
        订阅列表
    """
    try:
        query = db.query(ReportSubscription).filter(ReportSubscription.user_id == current_user.id)

        if is_active is not None:
            query = query.filter(ReportSubscription.is_active == is_active)

        total = query.count()
        subscriptions = (
            query.order_by(ReportSubscription.created_at.desc()).offset((page - 1) * page_size).limit(page_size).all()
        )

        pages = (total + page_size - 1) // page_size

        return ok_list(
            items=[_subscription_to_response(s) for s in subscriptions],
            total=total,
            page=page,
            page_size=page_size,
            pages=pages,
        )
    except Exception as e:
        logger.error("获取订阅列表失败: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="获取订阅列表失败，请稍后重试或联系管理员")


@router.get("/subscriptions/{subscription_id}", response_model=ReportSubscriptionResponse)
async def get_subscription(subscription_id: int, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    """
    获取订阅详情

    Args:
        subscription_id: 订阅ID

    Returns:
        订阅详情
    """
    try:
        subscription = (
            db.query(ReportSubscription)
            .filter(ReportSubscription.id == subscription_id, ReportSubscription.user_id == current_user.id)
            .first()
        )

        if not subscription:
            raise HTTPException(status_code=404, detail="订阅不存在")

        return _subscription_to_response(subscription)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("获取订阅详情失败: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="获取订阅失败，请稍后重试或联系管理员")


def _clean_subscription_update(update_data: ReportSubscriptionUpdate) -> dict:
    """提取订阅更新字典：剔除不可空列上的显式 null。

    ``name``/``report_type``/``frequency`` 为 None 会突破 ``response_model`` 的非空 ``str``
    声明；``format`` 为 None 同样会让详情接口序列化失败；``format``/``output_format``
    若需保留原值直接忽略即可。``year``/``village_ids`` 等字段的 None 仍表示“清空”。
    """
    ignored = ("name", "report_type", "frequency", "format", "output_format")
    return {
        k: v
        for k, v in update_data.model_dump(exclude_unset=True).items()
        if k not in ignored or v is not None
    }


@router.put("/subscriptions/{subscription_id}", response_model=ReportSubscriptionResponse)
async def update_subscription(
    subscription_id: int,
    update_data: ReportSubscriptionUpdate,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    更新订阅配置

    Args:
        subscription_id: 订阅ID
        update_data: 更新数据

    Returns:
        更新后的订阅信息
    """
    try:
        subscription = (
            db.query(ReportSubscription)
            .filter(ReportSubscription.id == subscription_id, ReportSubscription.user_id == current_user.id)
            .first()
        )

        if not subscription:
            raise HTTPException(status_code=404, detail="订阅不存在")

        # 更新字段（显式 null 的非空列已在 _clean_subscription_update 中剔除）
        update_dict = _clean_subscription_update(update_data)

        # 输出目录限制（2026-11-07 审计 P1：禁止任意路径/UNC 写入）
        if "output_dir" in update_dict:
            update_dict["output_dir"] = _safe_output_dir(update_dict["output_dir"])

        # 导出格式：调度读取 sub.format，故 format / output_format 任一更新都必须同步两列，
        # 否则调用方传 output_format='pdf' 后响应变了、生成的文件仍是旧 format。
        # （显式 null 的 format/output_format/name/report_type/frequency 已在上方清洗掉。）
        if "format" in update_dict:
            fmt = _normalize_subscription_format(update_dict["format"])
            update_dict["format"] = fmt
            update_dict["output_format"] = fmt
        elif "output_format" in update_dict:
            fmt = _normalize_subscription_format(update_dict["output_format"])
            update_dict["output_format"] = fmt
            update_dict["format"] = fmt

        # 处理JSON字段（ReportSubscriptionUpdate 已显式暴露 village_ids / include_sections）
        if "village_ids" in update_dict:
            update_dict["village_ids"] = json.dumps(update_dict["village_ids"]) if update_dict["village_ids"] else None
        if "include_sections" in update_dict:
            update_dict["include_sections"] = (
                json.dumps(update_dict["include_sections"]) if update_dict["include_sections"] else None
            )

        for key, value in update_dict.items():
            setattr(subscription, key, value)

        safe_commit(db)
        db.refresh(subscription)

        return _subscription_to_response(subscription)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("更新订阅配置失败: %s", e, exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="更新订阅失败，请稍后重试或联系管理员")


@router.delete("/subscriptions/{subscription_id}")
async def delete_subscription(
    subscription_id: int, current_user=Depends(get_current_user), db: Session = Depends(get_db)
):
    """
    删除订阅

    Args:
        subscription_id: 订阅ID

    Returns:
        删除结果
    """
    try:
        subscription = (
            db.query(ReportSubscription)
            .filter(ReportSubscription.id == subscription_id, ReportSubscription.user_id == current_user.id)
            .first()
        )

        if not subscription:
            raise HTTPException(status_code=404, detail="订阅不存在")

        db.delete(subscription)
        safe_commit(db)

        return success_response(data={"message": "订阅已删除", "id": subscription_id}, message="订阅已删除")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("删除订阅失败: %s", e, exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="删除订阅失败，请稍后重试或联系管理员")


@router.post("/subscriptions/{subscription_id}/toggle")
async def toggle_subscription(
    subscription_id: int, current_user=Depends(get_current_user), db: Session = Depends(get_db)
):
    """
    切换订阅启用状态

    Args:
        subscription_id: 订阅ID

    Returns:
        更新后的状态
    """
    try:
        subscription = (
            db.query(ReportSubscription)
            .filter(ReportSubscription.id == subscription_id, ReportSubscription.user_id == current_user.id)
            .first()
        )

        if not subscription:
            raise HTTPException(status_code=404, detail="订阅不存在")

        subscription.is_active = not subscription.is_active  # type: ignore[assignment]
        safe_commit(db)

        return success_response(data={
            "id": subscription_id,
            "is_active": subscription.is_active,
            "message": "订阅已启用" if subscription.is_active else "订阅已禁用",
        }, message="订阅已启用" if subscription.is_active else "订阅已禁用")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("切换订阅状态失败: %s", e, exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="切换订阅状态失败，请稍后重试或联系管理员")


@router.post("/subscriptions/{subscription_id}/generate-now")
async def generate_subscription_now(
    subscription_id: int, current_user=Depends(get_current_user), db: Session = Depends(get_db)
):
    """立即生成订阅报表（工单 003 方案 B：手动触发，不等调度周期）。

    权限：仅订阅属主或管理员。生成逻辑与调度分发共用
    SubscriptionDispatchService.generate_for_subscription（落盘 + 站内通知
    + last_sent_at 更新，两条路径行为一致）。
    """
    from app.core.constants import normalize_role
    from app.core.permission_utils import is_superuser
    from app.services.subscription_dispatch_service import SubscriptionDispatchService

    try:
        query = db.query(ReportSubscription).filter(ReportSubscription.id == subscription_id)
        if not (
            is_superuser(current_user)
            or normalize_role(getattr(current_user, "role", "")) in ("admin", "super_admin")
        ):
            query = query.filter(ReportSubscription.user_id == current_user.id)
        subscription = query.first()

        if not subscription:
            raise HTTPException(status_code=404, detail="订阅不存在")

        if not subscription.is_active:
            raise HTTPException(status_code=400, detail="订阅已禁用，请先启用后再生成")

        result = await SubscriptionDispatchService().generate_for_subscription(
            db, subscription, current_user, utcnow()
        )
        return success_response(
            data={
                "id": subscription_id,
                "file_name": result["file_name"],
                "file_path": result["file_path"],
                "size": result["size"],
                "message": "报表已生成并送达站内消息",
            },
            message="报表已生成",
        )
    except HTTPException:
        raise
    except Exception as e:  # pragma: no cover — 并行会话在途(工单003)
        logger.error("立即生成订阅报表失败: %s", e, exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="生成报表失败，请稍后重试或联系管理员")


def _subscription_to_response(subscription: ReportSubscription) -> dict:
    """将订阅模型转换为响应格式。

    ``next_send_at`` 为 **aware UTC**：调度规则（send_day/send_time）按用户直觉的
    **本地**时区解释，再换算成 UTC 瞬时输出，前端按本地渲染即为用户配置的时刻。
    历史缺陷（2026-10-02 修复）：此前直接以 naive-UTC 的基准做日历运算并输出 naive 值，
    前端按本地解析 → UTC+8 上显示早 8 小时，且可能落在**过去**（本地 08:00–16:00 窗口内
    稳定复现，故长期只在特定时段暴露）。

    容错：**展示侧必须容忍脏数据**——频率非法或基准缺失时 `next_send_at` 置 None，
    绝不让单行异常把整个列表/更新接口打成 500。派发侧（dispatcher）仍保持 fail-loud，
    把非法频率计入 failed 并 rollback，两处口径不同是刻意的。
    """
    from app.services.subscription_dispatch_service import next_send_at_utc

    next_send_at = None
    base = subscription.last_sent_at or subscription.created_at
    if subscription.is_active and base is not None:
        try:
            next_send_at = next_send_at_utc(
                cast(str, subscription.frequency),
                subscription.send_day,
                subscription.send_time,
                base,
            )
        except ValueError:
            next_send_at = None
    return {
        "id": subscription.id,
        "user_id": subscription.user_id,
        "name": subscription.name,
        "report_type": subscription.report_type,
        "format": subscription.format,
        "year": subscription.year,
        "village_ids": safe_json_loads(subscription.village_ids, default=None),
        "include_sections": safe_json_loads(subscription.include_sections, default=None),
        "frequency": subscription.frequency,
        "send_day": subscription.send_day,
        "send_time": subscription.send_time,
        "email": subscription.email,
        "output_dir": subscription.output_dir,
        "output_format": subscription.output_format,
        "is_active": subscription.is_active,
        "last_sent_at": subscription.last_sent_at,
        "next_send_at": next_send_at,
        "created_at": subscription.created_at,
        "updated_at": subscription.updated_at,
    }


# ==================== 报表生成接口 ====================


class ReportGenerateRequest(BaseModel):
    """报表生成请求"""
    report_type: str = "summary"  # comprehensive/summary/statistics（缺省 summary）
    subscription_id: Optional[int] = None  # 报表订阅场景：从订阅读取报表类型与参数
    year: Optional[int] = None
    village_ids: Optional[List[int]] = None
    include_sections: Optional[List[str]] = None
    format: str = "excel"  # excel/pdf/json


@router.post("/generate")
async def generate_report(
    request: ReportGenerateRequest,
    current_user=Depends(get_current_user),
    service: ReportService = Depends(get_report_service),
):
    """
    生成报表

    根据指定参数生成报表数据，返回报表内容（JSON格式）或文件下载链接。
    """
    try:
        from app.models.supported_village import ReportSubscription, SupportedVillage

        # 订阅场景：从订阅读取报表类型/年份/格式
        if request.subscription_id and request.report_type == "summary":
            from app.core.constants import normalize_role as _nr
            from app.core.permission_utils import is_superuser as _isu

            _sub_q = service.db.query(ReportSubscription).filter(
                ReportSubscription.id == request.subscription_id
            )
            if not (
                _isu(current_user)
                or _nr(getattr(current_user, "role", "")) in ("admin", "super_admin")
            ):
                _sub_q = _sub_q.filter(ReportSubscription.user_id == current_user.id)
            sub = _sub_q.first()
            if sub is not None:
                request.report_type = sub.report_type or "summary"
                if request.year is None:
                    request.year = sub.year
                if not request.village_ids and sub.village_ids:
                    try:
                        import json as _json
                        parsed = _json.loads(sub.village_ids)
                        if isinstance(parsed, list):
                            request.village_ids = [int(x) for x in parsed]
                    except Exception as exc:  # noqa: BLE001 - 旧数据里 village_ids 千奇百怪
                        # 历史提交里 village_ids 可能是非法 JSON，退回'不筛村'即可，
                        # 但要在日志里留下是哪条记录、什么错，便于后续数据修复。
                        logger.debug(
                            "解析历史 village_ids 失败，忽略该筛选: %s", exc
                        )

        # 构建报表数据
        report_data = {
            "report_type": request.report_type,
            "generated_at": datetime.now().isoformat(),
            "generated_by": getattr(current_user, "full_name", None) or current_user.username,
            "parameters": {
                "year": request.year,
                "village_ids": request.village_ids,
                "include_sections": request.include_sections,
                "format": request.format,
            },
        }

        # 如果是综合报表，查询帮扶村汇总数据（软删村排除）
        if request.report_type == "comprehensive":
            villages_query = service.db.query(SupportedVillage).filter(
                SupportedVillage.is_active.is_(True)
            )
            if request.village_ids:
                villages_query = villages_query.filter(SupportedVillage.id.in_(request.village_ids))
            # R26-D10 + B1 下沉：报表数据须按数据权限隔离，防止跨组织村数据进入报表
            # （语义不变：super_admin→全量 / admin→仅本组织 / 用户→仅本人，S2 红线）
            villages_query = scoped_filter(
                villages_query, SupportedVillage, current_user
            )
            # W18 P1：总数必须用 count()，不能用明细截断后的 len()——
            # 原实现 villages 被 limit(100) 截断后 len() 当总数，村数 >100 的报表
            # 永远显示 100（拿去汇报就是错数）。
            total_villages = villages_query.count()
            villages = villages_query.limit(100).all()
            report_data["villages"] = [
                {
                    "id": v.id,
                    "village_name": v.village_name,
                    "department": v.department,
                    "support_unit": v.support_unit,
                    "region_scope": v.region_scope,
                }
                for v in villages
            ]
            report_data["total_villages"] = total_villages
            # 明细是否被截断（如实标注，避免"总数 500 但只列 100 条"的困惑）
            report_data["villages_truncated"] = total_villages > len(villages)

        # 如果是汇总统计报表
        if request.report_type == "statistics":
            # R26-D10 + B1 下沉：计数查询同样按数据权限隔离
            stats_query = scoped_filter(
                service.db.query(SupportedVillage).filter(SupportedVillage.is_active.is_(True)),
                SupportedVillage, current_user,
            )
            report_data["statistics"] = {"total_villages": stats_query.count()}

        return success_response(data=report_data, message="报表生成成功")

    except Exception as e:
        logger.error("报表生成失败: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="报表生成失败，请稍后重试或联系管理员")


@router.get("/{report_id}/download")
async def download_generated_report(
    report_id: int,
    format: str = Query("excel", description="下载格式: excel/pdf/json"),
    current_user=Depends(get_current_user),
    service: ReportService = Depends(get_report_service),
):
    """
    下载已生成的报表文件

    根据报表类型和格式返回对应的文件流。
    """
    try:
        # 尝试从订阅记录中查找（权限：仅订阅属主或管理员，与其余订阅端点一致）
        from app.core.constants import normalize_role as _normalize_role
        from app.core.permission_utils import is_superuser as _is_superuser

        sub_query = service.db.query(ReportSubscription).filter(ReportSubscription.id == report_id)
        if not (
            _is_superuser(current_user)
            or _normalize_role(getattr(current_user, "role", "")) in ("admin", "super_admin")
        ):
            sub_query = sub_query.filter(ReportSubscription.user_id == current_user.id)
        subscription = sub_query.first()

        if subscription:
            # 根据订阅配置重新生成报表
            if format == "json":
                report_json = json.dumps(
                    {
                        "subscription_id": subscription.id,
                        "name": subscription.name,
                        "report_type": subscription.report_type,
                        "year": subscription.year,
                        "generated_at": datetime.now().isoformat(),
                    },
                    ensure_ascii=False,
                    indent=2,
                ).encode("utf-8")
                filename = f"report_{subscription.name}_{datetime.now().strftime('%Y%m%d')}.json"
                return StreamingResponse(
                    io.BytesIO(report_json),
                    media_type="application/json",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
                )
            elif format == "excel":
                # 生成Excel报表 (async service call — must be awaited)
                excel_bytes = await service.export_comprehensive_report(
                    subscription.year or datetime.now().year, None, user=current_user
                )
                filename = f"report_{subscription.name}_{datetime.now().strftime('%Y%m%d')}.xlsx"
                return StreamingResponse(
                    io.BytesIO(excel_bytes),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
                )

        # 如果没有订阅记录，返回基本JSON
        report_json = json.dumps(
            {"report_id": report_id, "message": "报表数据", "generated_at": datetime.now().isoformat()},
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")
        filename = f"report_{report_id}_{datetime.now().strftime('%Y%m%d')}.json"
        return StreamingResponse(
            io.BytesIO(report_json),
            media_type="application/json",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
        )

    except Exception as e:
        logger.error("报表下载失败: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="报表下载失败，请稍后重试或联系管理员")
