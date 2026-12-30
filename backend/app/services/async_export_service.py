"""异步导出服务 — 大文件后台导出 + 进度追踪.

修复记录（2026-08-14，此前三个问题导致"导出不可用"）：
1. 异步任务只创建 ExportTask 记录、从不提交任务队列 → 任务永远 pending，
   下载永远报"导出任务正在处理中"；
2. 同步导出依赖调用方预置 query_params["items"]，但 API 从不传 → 导出空工作簿；
3. /async-export/reports 同样依赖 items → 报表导出为空文件。

现在：服务按实体类型真实查库（与 /export/* 端点同口径），
异步任务经 ``app.services.task_queue.task_queue`` 后台执行，
由独立数据库会话生成 Excel 文件、落盘并更新
ExportTask 状态（pending → processing → completed/failed）。
"""

import logging
import os
import uuid as _uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, cast

from sqlalchemy.orm import Session

from app.core.transaction import safe_commit
from app.models.export_task import ExportStatus, ExportTask
from app.services.export_service import ExcelExportService
from app.services.task_queue import task_queue
from app.utils.time_utils import as_utc

logger = logging.getLogger(__name__)

ASYNC_THRESHOLD = 5000  # 超过此记录数使用异步导出
MAX_EXPORT_ROWS = 10000

_ENTITY_MODELS = {
    "supported_villages": ("app.models.supported_village", "SupportedVillage"),
    "supported_village": ("app.models.supported_village", "SupportedVillage"),
    "projects": ("app.models.project", "Project"),
    "funds": ("app.models.fund", "Fund"),
    "schools": ("app.models.school", "School"),
    "policies": ("app.models.policy", "Policy"),
}

# 报表类型 → 导出实体（与 /export/report-word 的报表类型命名兼容）
_REPORT_TYPE_TO_ENTITY = {
    "village_summary": "supported_villages",
    "fund_analysis": "funds",
    "project_progress": "projects",
    "school_statistics": "schools",
    "annual_summary": "comprehensive",
    "comprehensive": "comprehensive",
    # 兼容旧别名
    "supported_villages": "supported_villages",
    "funds": "funds",
    "projects": "projects",
    "schools": "schools",
}


def _format_datetime(value: Any) -> str:
    """将日期/时间值格式化为字符串（导出用）。

    库中时间为 **aware UTC**（models.base.UtcDateTime）；导出件面向用户，
    故先换算到本地墙钟再格式化 —— 否则导出里出现的是 UTC 时刻，比本地早一个时区差。
    """
    if value is None:
        return ""
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone().replace(tzinfo=None)
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value)


def _get_export_dir() -> Path:
    """获取导出文件目录（不存在则创建）。"""
    from app.utils.paths import get_runtime_exports_path

    export_dir = Path(get_runtime_exports_path())
    export_dir.mkdir(parents=True, exist_ok=True)
    return export_dir


def _load_user(db: Session, user_id: Optional[int]):
    """按 user_id 加载用户（用于数据权限过滤；失败返回 None）。"""
    if not user_id:
        return None
    from app.models.user import User

    return db.query(User).filter(User.id == user_id).first()


def _fetch_village_records(db: Session, user: Any, params: Dict) -> List[Dict[str, Any]]:
    """真实查询帮扶村数据（与 /export/villages 同口径）。"""
    from app.services.data_scope_query import scoped_filter  # B1 下沉：服务层统一入口
    from app.models.supported_village import SupportedVillage

    query = db.query(SupportedVillage).filter(SupportedVillage.is_active.is_(True))
    if user is not None:
        query = scoped_filter(query, SupportedVillage, user)

    if params.get("keyword"):
        query = query.filter(SupportedVillage.village_name.contains(params["keyword"]))
    if params.get("status"):
        query = query.filter(SupportedVillage.transition_status == params["status"])
    if params.get("department"):
        query = query.filter(SupportedVillage.department == params["department"])
    if params.get("support_unit"):
        query = query.filter(SupportedVillage.support_unit == params["support_unit"])
    if params.get("village_name"):
        query = query.filter(SupportedVillage.village_name.contains(params["village_name"]))
    if params.get("region_scope"):
        query = query.filter(SupportedVillage.region_scope == params["region_scope"])
    if params.get("is_three_regions") is not None:
        query = query.filter(SupportedVillage.is_three_regions.is_(bool(params["is_three_regions"])))
    if params.get("is_border_area") is not None:
        query = query.filter(SupportedVillage.is_border_area.is_(bool(params["is_border_area"])))
    if params.get("is_revitalization_tier") is not None:
        query = query.filter(
            SupportedVillage.is_revitalization_tier.is_(bool(params["is_revitalization_tier"]))
        )

    villages = query.order_by(SupportedVillage.id).limit(MAX_EXPORT_ROWS).all()
    return [
        {
            "ID": v.id,
            "名称": v.name,
            "编码": v.sequence_no or "",
            "省份": v.province or "",
            "城市": v.city or "",
            "区县": v.county or "",
            "部门": v.department or "",
            "帮扶单位": v.support_unit or "",
            "状态": v.transition_status or "",
            "创建时间": _format_datetime(v.created_at),
        }
        for v in villages
    ]


def _fetch_fund_records(db: Session, user: Any, params: Dict) -> List[Dict[str, Any]]:
    """真实查询经费数据（与 /export/funds 同口径）。"""
    from app.services.data_scope_query import scoped_filter  # B1 下沉：服务层统一入口
    from app.models.fund import Fund

    query = db.query(Fund).filter(Fund.is_active == True)  # noqa: E712
    if user is not None:
        query = scoped_filter(query, Fund, user)

    if params.get("keyword"):
        query = query.filter(Fund.name.contains(params["keyword"]))
    if params.get("fund_type"):
        query = query.filter(Fund.type == params["fund_type"])
    if params.get("status"):
        query = query.filter(Fund.status == params["status"])

    funds = query.order_by(Fund.id.desc()).limit(MAX_EXPORT_ROWS).all()
    return [
        {
            "ID": f.id,
            "名称": f.name,
            "类型": f.type or "",
            "金额": f.amount,
            "来源": f.source or "",
            "用途": f.purpose or "",
            "状态": f.status,
            "经办人": f.operator or "",
            "使用日期": _format_datetime(f.date),
        }
        for f in funds
    ]


def _fetch_project_records(db: Session, user: Any, params: Dict) -> List[Dict[str, Any]]:
    """真实查询项目数据（与 /export/projects 同口径）。"""
    from app.services.data_scope_query import scoped_filter  # B1 下沉：服务层统一入口
    from app.models.project import Project

    query = db.query(Project).filter(Project.is_active == True)  # noqa: E712
    if user is not None:
        query = scoped_filter(query, Project, user)

    if params.get("keyword"):
        query = query.filter(Project.name.contains(params["keyword"]))
    if params.get("project_type"):
        query = query.filter(Project.type == params["project_type"])
    if params.get("status"):
        query = query.filter(Project.status == params["status"])

    projects = query.order_by(Project.id).limit(MAX_EXPORT_ROWS).all()
    return [
        {
            "ID": p.id,
            "名称": p.name,
            "编码": p.code,
            "类型": p.type or "",
            "状态": p.status,
            "预算": p.budget or 0,
            "进度": f"{p.progress or 0}%",
            "开始日期": _format_datetime(p.start_date),
            "结束日期": _format_datetime(p.end_date),
        }
        for p in projects
    ]


def _fetch_school_records(db: Session, user: Any, params: Dict) -> List[Dict[str, Any]]:
    """真实查询学校数据（与 /export/schools 同口径）。"""
    from app.services.data_scope_query import scoped_filter  # B1 下沉：服务层统一入口
    from app.models.school import School

    query = db.query(School).filter(School.is_active == True)  # noqa: E712
    if user is not None:
        query = scoped_filter(query, School, user)

    if params.get("keyword"):
        query = query.filter(School.name.contains(params["keyword"]))
    if params.get("school_type"):
        query = query.filter(School.type == params["school_type"])

    schools = query.order_by(School.id).limit(MAX_EXPORT_ROWS).all()
    return [
        {
            "ID": s.id,
            "名称": s.name,
            "编码": s.code,
            "类型": s.type or "",
            "城市": s.city or "",
            "学生数": s.student_count or 0,
            "教师数": s.teacher_count or 0,
            "状态": s.support_status.value if s.support_status else "",
        }
        for s in schools
    ]


_FETCHERS = {
    "supported_villages": "_fetch_village_records",
    "supported_village": "_fetch_village_records",
    "funds": "_fetch_fund_records",
    "projects": "_fetch_project_records",
    "schools": "_fetch_school_records",
}


def _get_fetcher(entity_type: str):
    """按实体类型获取记录查询函数（动态解析，便于测试替换）。"""
    name = _FETCHERS.get(entity_type, "_fetch_village_records")
    return globals()[name]


def _build_comprehensive_workbook(db: Session, user: Any) -> bytes:
    """生成综合报表工作簿（与 /export/comprehensive 同口径）。"""
    from sqlalchemy import func as sql_func

    from app.services.data_scope_query import scoped_filter  # B1 下沉：服务层统一入口
    from app.models.fund import Fund
    from app.models.project import Project
    from app.models.school import School
    from app.models.supported_village import SupportedVillage
    from app.models.user import User

    # 用户数也属于业务聚合：漏掉它会让部门级 admin 从综合报表读出全局账号规模
    # （S2 导出隔离红线，与下方 _scoped_count 同口径）。
    users_q = db.query(User)
    if user is not None:
        users_q = scoped_filter(users_q, User, user)
    users_count = users_q.count()
    village_q = db.query(SupportedVillage).filter(SupportedVillage.is_active.is_(True))
    if user is not None:
        village_q = scoped_filter(village_q, SupportedVillage, user)
    villages_count = village_q.count()

    # 全部聚合都必须过数据域过滤（S2 导出隔离红线）：历史实现只过滤了村庄，
    # 学校/项目/经费计数与金额是全局口径 → 部门级非管理员可读出跨组织总量。
    def _scoped_count(model):
        q = db.query(model).filter(model.is_active.is_(True))
        return scoped_filter(q, model, user).count() if user is not None else q.count()

    schools_count = _scoped_count(School)
    projects_count = _scoped_count(Project)
    funds_count = _scoped_count(Fund)
    fund_sum_q = db.query(sql_func.coalesce(sql_func.sum(Fund.amount), 0)).filter(
        Fund.is_active.is_(True)
    )
    if user is not None:
        fund_sum_q = scoped_filter(fund_sum_q, Fund, user)
    funds_sum = fund_sum_q.scalar()

    summary = {
        "用户总数": users_count,
        "村庄总数": villages_count,
        "学校总数": schools_count,
        "项目总数": projects_count,
        "经费记录数": funds_count,
        "经费总金额": f"{float(funds_sum or 0):.2f}元",
        "生成时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }

    village_data = [
        {
            "ID": v.id,
            "名称": v.name,
            "人口": 0,
            "项目数": 0,
            "产业数": 0,
        }
        for v in village_q.order_by(SupportedVillage.id).limit(100).all()
    ]
    # R20 复审(高)：明细此前未过数据域，跨组织项目/经费随综合报表外泄
    _pq = db.query(Project).filter(Project.is_active == True)  # noqa: E712
    if user is not None:
        from app.services.data_scope_query import scoped_filter
        _pq = scoped_filter(_pq, Project, user)
    project_data = [
        {
            "ID": p.id,
            "名称": p.name,
            "状态": p.status,
            "预算": p.budget or 0,
            "进度": f"{p.progress or 0}%",
        }
        for p in _pq.order_by(Project.id).limit(100).all()
    ]
    _fq = db.query(Fund).filter(Fund.is_active == True)  # noqa: E712
    if user is not None:
        from app.services.data_scope_query import scoped_filter
        _fq = scoped_filter(_fq, Fund, user)
    fund_data = [
        {
            "ID": f.id,
            "名称": f.name,
            "金额": f.amount,
            "状态": f.status,
            "使用日期": _format_datetime(f.date),
        }
        for f in _fq.order_by(Fund.id).limit(100).all()
    ]

    return ExcelExportService().export_comprehensive_report(
        summary, village_data, project_data, fund_data
    )


def _build_workbook(entity_type: str, records: List[Dict[str, Any]], db: Session) -> bytes:
    """按实体类型生成对应 Excel 工作簿。"""
    excel = ExcelExportService()
    if entity_type in ("supported_villages", "supported_village"):
        return excel.export_village_list(records)
    if entity_type == "funds":
        return excel.export_fund_list(records)
    if entity_type == "projects":
        return excel.export_project_list(records)
    if entity_type == "schools":
        return excel.export_school_list(records)
    # 未知类型回退为村庄列表格式（与旧行为一致）
    return excel.export_village_list(records)


def _run_export_task(task_id: str) -> None:
    """后台导出执行体：独立会话查数据、生成文件、落盘并更新任务状态。

    该函数在任务队列的工作线程中运行（同步函数，由 run_in_executor 调度）。
    """
    from app.core.space_registry import new_space_session

    # 任务由 LocalTaskQueue 在提交时的空间上下文中启动；new_space_session()
    # 按当前 ContextVar 选择默认库或恢复空间库，不能写死 SessionLocal。
    db = new_space_session()
    try:
        task = db.query(ExportTask).filter(ExportTask.task_id == task_id).first()
        if not task:
            logger.warning("异步导出任务不存在 task_id=%s", task_id)
            return

        task.status = ExportStatus.PROCESSING.value
        task.started_at = datetime.now(timezone.utc)
        safe_commit(db)

        user = _load_user(db, task.user_id)
        params = task.query_params or {}
        export_type = cast(str, task.export_type)
        entity_type = _REPORT_TYPE_TO_ENTITY.get(export_type, export_type)

        if entity_type == "comprehensive":
            content = _build_comprehensive_workbook(db, user)
            record_count = 0  # 综合报表按"摘要+明细"计，记录数不适用
        else:
            fetcher = _get_fetcher(entity_type)
            records = fetcher(db, user, params)
            content = _build_workbook(entity_type, records, db)
            record_count = len(records)

        export_dir = _get_export_dir()
        file_name = task.file_name or f"{task.export_type}_{task_id}.xlsx"
        file_path = export_dir / f"{task_id}_{file_name}"
        # 原子落盘（架构评估 A2）：先写 .part 临时文件再 replace——进程在写入
        # 中途被杀时不会留下半截 xlsx 被下载端当作完整文件消费。
        tmp_path = file_path.with_name(file_path.name + ".part")
        tmp_path.write_bytes(content)
        os.replace(tmp_path, file_path)

        task.file_path = str(file_path)
        task.file_name = file_name
        task.file_size = len(content)
        task.record_count = record_count
        task.status = ExportStatus.COMPLETED.value
        task.completed_at = datetime.now(timezone.utc)
        task.error_message = None
        safe_commit(db)
        logger.info("异步导出完成 task_id=%s file=%s size=%d", task_id, file_path, len(content))
    except Exception as exc:  # noqa: BLE001 — 任务级兜底，必须回写失败状态
        logger.exception("异步导出任务执行失败 task_id=%s", task_id)
        try:
            # 失败事务必须先回滚：否则后续查询/更新在同一失败事务上继续，
            # 状态回写本身会抛错，任务永远停在 processing（深审 LIVE）。
            db.rollback()
            task = db.query(ExportTask).filter(ExportTask.task_id == task_id).first()
            if task:
                task.status = ExportStatus.FAILED.value
                task.error_message = str(exc)
                task.completed_at = datetime.now(timezone.utc)
                safe_commit(db)
        except Exception:
            logger.exception("异步导出任务失败状态回写失败 task_id=%s", task_id)
    finally:
        db.close()


def recover_stale_export_tasks(db: Session) -> int:
    """启动时恢复中断的异步导出任务（架构评估 A1）。

    任务队列是进程内存态（见 task_queue 模块 docstring），应用重启后队列
    清空，export_tasks 中仍处于 pending/processing 的行将永远无人推进：
    前端轮询陷入永久等待，且无任何提示。此处统一回写为 failed 并注明
    原因，让用户可重新发起导出，而不是面对僵尸任务。

    由 app.main lifespan 在启动阶段调用（异常不阻断启动）。

    Returns:
        回写的任务数量（0 表示无中断任务）。
    """
    stale = (
        db.query(ExportTask)
        .filter(
            ExportTask.status.in_(
                [ExportStatus.PENDING.value, ExportStatus.PROCESSING.value]
            )
        )
        .all()
    )
    if not stale:
        return 0
    now = datetime.now(timezone.utc)
    for task in stale:
        task.status = ExportStatus.FAILED.value
        task.error_message = "应用重启导致导出任务中断，请重新发起导出"
        task.completed_at = now
    safe_commit(db)
    logger.warning(
        "已恢复 %d 个中断的异步导出任务（pending/processing → failed）", len(stale)
    )
    return len(stale)


# ── R5：过期导出文件与残留 .part 回收 ──

_PART_STALE_SECONDS = 24 * 3600  # *.part 存活上限：超过即视为强杀残留（正常导出分钟级完成）


# 兼容别名：历史本模块内有一份同名私有实现，现已统一到 app.utils.time_utils
# （单一事实源）。语义说明见 time_utils：SQLite DateTime 列读回为 naive，按 UTC 补齐。
_as_utc = as_utc


def purge_expired_exports(db: Session) -> Dict[str, int]:
    """回收过期导出文件与强杀遗留的 ``.part`` 半成品（遗留风险治理 R5）。

    背景：``export_supported_villages_async`` 为任务写入 ``expires_at=now+24h``，
    下载端据此拒绝过期下载，但**此前全仓无任何清理逻辑**——``exports/`` 目录随
    使用频率单调增长（>5000 行自动走异步），且 A2 原子落盘引入的 ``*.part``
    临时文件在进程被强杀时可能永久残留。

    行为（只清理文件，不动数据）：
      1. ``expires_at < now`` 且状态非 pending/processing 的任务 → 删除其导出
         文件并把状态标记为 ``expired``（记录保留用于审计，``file_path`` 置空）；
      2. 导出目录下 mtime 早于 24h 的 ``*.part`` → 删除（进行中的导出必然在
         24h 内 replace 完成，超期即残留物）。

    由 ``backup_scheduler.recycle_retention_job`` 每日调用（R5 接线点）。

    Returns:
        ``{"expired_tasks": n, "files_removed": n, "parts_removed": n}``
    """
    now = datetime.now(timezone.utc)
    stats = {"expired_tasks": 0, "files_removed": 0, "parts_removed": 0}

    candidates = (
        db.query(ExportTask)
        .filter(
            ExportTask.expires_at.isnot(None),
            ExportTask.status.notin_(
                [ExportStatus.PENDING.value, ExportStatus.PROCESSING.value]
            ),
        )
        .all()
    )
    for task in candidates:
        if cast(datetime, _as_utc(task.expires_at)) >= now:
            continue
        if task.file_path:
            try:
                Path(task.file_path).unlink(missing_ok=True)
                stats["files_removed"] += 1
            except OSError as exc:  # 被占用/权限不足：保留记录下次重试
                logger.warning("过期导出文件删除失败 file=%s err=%s", task.file_path, exc)
                continue
        task.status = ExportStatus.EXPIRED.value
        task.file_path = None
        stats["expired_tasks"] += 1
    if stats["expired_tasks"]:
        safe_commit(db)

    try:
        cutoff = now.timestamp() - _PART_STALE_SECONDS
        for part in _get_export_dir().glob("*.part"):
            try:
                if part.stat().st_mtime < cutoff:
                    part.unlink()
                    stats["parts_removed"] += 1
            except OSError as exc:  # pragma: no cover — 与上同：占用/权限异常
                logger.warning("残留 .part 清理失败 file=%s err=%s", part.name, exc)
    except OSError as exc:  # pragma: no cover — 导出目录不可访问时不影响主流程
        logger.warning("导出目录扫描失败: %s", exc)

    if stats["expired_tasks"] or stats["parts_removed"]:
        logger.info(
            "过期导出回收完成: 标记过期 %d / 删除文件 %d / 清理 .part %d",
            stats["expired_tasks"], stats["files_removed"], stats["parts_removed"],
        )
    return stats


class AsyncExportService:
    """异步导出服务：封装导出任务的创建、查询、下载与真实数据导出。"""

    def __init__(self, db: Session):
        self.db = db

    # ── 阈值判断 ──

    def should_use_async(self, entity_type: str, query_params: Dict) -> bool:
        count = self.estimate_record_count(entity_type, query_params)
        return count > ASYNC_THRESHOLD

    # ── 记录数估算 ──

    def estimate_record_count(self, entity_type: str, query_params: Dict) -> int:
        _ = query_params  # 未来可用于构建筛选条件
        models = _ENTITY_MODELS
        if entity_type not in models:
            return 0
        module_path, model_name = models[entity_type]
        import importlib

        try:
            mod = importlib.import_module(module_path)
            model = getattr(mod, model_name)
            return self.db.query(model).count()
        except Exception as e:
            logger.warning("estimate_record_count failed: %s", e)
            return 0

    # ── 同步导出（真实查库）──

    def export_supported_villages_sync(
        self, db: Session, user: Any, query_params: Dict
    ) -> Tuple[bytes, str, int]:
        """同步导出帮扶村数据，返回 (content, filename, count)。"""
        records = _fetch_village_records(db, user, query_params or {})
        content = ExcelExportService().export_village_list(records)
        filename = f"帮扶村导出_{datetime.now().strftime('%Y%m%d%H%M%S')}.xlsx"
        return content, filename, len(records)

    def export_report_sync(
        self,
        report_type: str,
        query_params: Dict,
        db: Session,
        user: Any,
    ) -> Tuple[bytes, str, int]:
        """按报表类型真实查库导出，返回 (content, filename, count)。"""
        entity_type = _REPORT_TYPE_TO_ENTITY.get(report_type, report_type)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"{report_type}_report_{ts}.xlsx"

        if entity_type == "comprehensive":
            content = _build_comprehensive_workbook(db, user)
            return content, filename, 0

        fetcher = _get_fetcher(entity_type)
        records = fetcher(db, user, query_params or {})
        content = _build_workbook(entity_type, records, db)
        return content, filename, len(records)

    # ── 异步导出 ──

    async def export_supported_villages_async(
        self,
        user_id: int,
        query_params: Dict,
    ) -> ExportTask:
        """创建异步导出任务并提交到任务队列，返回 ExportTask 记录。"""
        task_id = str(_uuid.uuid4())
        record_count = self.estimate_record_count("supported_villages", query_params)
        export_task = ExportTask(
            user_id=user_id,
            task_id=task_id,
            export_type="supported_villages",
            query_params=query_params,
            file_name=f"帮扶村导出_{datetime.now().strftime('%Y%m%d%H%M%S')}.xlsx",
            file_size=0,
            record_count=record_count,
            status=ExportStatus.PENDING.value,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
        )
        self.db.add(export_task)
        safe_commit(self.db)
        self.db.refresh(export_task)

        # 提交后台执行（队列未启动时自动启动 worker）
        await task_queue.submit(
            _run_export_task, task_id, name="async-export-villages"
        )
        return export_task

    async def retry_export_task(self, task_id: str, user_id: int) -> ExportTask:
        """重试失败/过期/取消的导出任务：复制原参数生成新 task_id，再入队。

        旧任务保留历史记录，不做原地状态回滚；这样重试链可审计，也不会与
        仍在轮询旧 task_id 的客户端混淆。
        """
        old = (
            self.db.query(ExportTask)
            .filter(ExportTask.task_id == task_id, ExportTask.user_id == user_id)
            .first()
        )
        if old is None:
            raise ValueError("导出任务不存在")
        if old.status not in (
            ExportStatus.FAILED.value,
            ExportStatus.EXPIRED.value,
        ):
            raise ValueError("只有失败/过期的导出任务可以重试")

        new_task = ExportTask(
            user_id=user_id,
            task_id=str(_uuid.uuid4()),
            export_type=old.export_type,
            query_params=old.query_params,
            file_name=old.file_name,
            file_size=0,
            record_count=old.record_count or 0,
            status=ExportStatus.PENDING.value,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
        )
        self.db.add(new_task)
        safe_commit(self.db)
        self.db.refresh(new_task)
        await task_queue.submit(
            _run_export_task, new_task.task_id, name=f"async-export-retry-{old.export_type}"
        )
        return new_task

    # ── 任务查询 ──

    def get_export_task(self, task_id: str) -> Optional[ExportTask]:
        return self.db.query(ExportTask).filter(ExportTask.task_id == task_id).first()

    def get_export_file(self, task_id: str) -> Optional[Tuple[bytes, str]]:
        task = self.db.query(ExportTask).filter(ExportTask.task_id == task_id).first()
        if not task or not task.file_path:
            return None
        try:
            with open(task.file_path, "rb") as f:
                return f.read(), cast(str, task.file_name)
        except FileNotFoundError:
            return None

    def get_export_file_path(self, task_id: str) -> Optional[Tuple[str, str]]:
        """返回 ``(绝对路径, 文件名)``，供端点用 FileResponse 流式下发。

        `get_export_file` 会把整份 xlsx 读进内存（峰值 ≈ 2× 文件），大导出在
        Electron 内嵌后端上会明显抬高峰值内存；下载端点应优先用本方法。
        """
        from pathlib import Path

        task = self.db.query(ExportTask).filter(ExportTask.task_id == task_id).first()
        if not task or not task.file_path:
            return None
        path = Path(cast(str, task.file_path))
        if not path.is_file():
            return None
        return str(path), cast(str, task.file_name)

    def get_user_export_tasks(
        self,
        user_id: int,
        page: int = 1,
        page_size: int = 20,
        status: Optional[str] = None,
    ) -> Tuple[List[ExportTask], int]:
        q = self.db.query(ExportTask).filter(ExportTask.user_id == user_id)
        if status:
            q = q.filter(ExportTask.status == status)
        total = q.count()
        tasks = (
            q.order_by(ExportTask.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        return tasks, total
