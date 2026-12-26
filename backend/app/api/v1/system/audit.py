import logging
from datetime import datetime, time
from typing import Any, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import false, func
from sqlalchemy.orm import Session

from app.api.v1.deps import require_action
from app.core.data_permission import _get_scope_org_ids
from app.core.database import get_db
from app.core.permission_utils import is_admin, is_superuser, require_superuser
from app.core.response import ok_list, success_response
from app.core.security import get_current_user
from app.models.audit import AuditAction, AuditLevel, AuditStatus
from app.models.audit_v2 import AuditLogV2
from app.services.audit_service import AuditService, SecurityEventService
from app.utils.audit_logger import AuditLevel as AuditLoggerLevel
from app.utils.audit_logger import AuditLogger
from app.core.transaction import safe_commit
from app.utils.time_utils import to_utc_naive, utcnow

logger = logging.getLogger(__name__)

# 审计导出行数上限（单次导出；超出时用 X-Export-Truncated 显式告知）
AUDIT_EXPORT_LIMIT = 5000

router = APIRouter(prefix="/audit", tags=["Audit Logs"])


# ─── 请求体 Schema ───────────────────────────────────────────────────────────


class AuditRemarkUpdate(BaseModel):
    """审计备注更新体（2026-10-29 审计：原为裸 body: dict，remark 无长度上限）。"""

    remark: str = Field(default="", max_length=500, description="备注内容，最多 500 字")


class BatchDeleteRequest(BaseModel):
    """批量删除审计日志请求体。

    支持三种模式（优先级从高到低）：
    1. ids: 指定要删除的日志 ID 列表（自动将字符串类型 coerce 为 int）
    2. actions: 按操作类型列表批量删除
    3. action: 按单个操作类型删除（向后兼容）
    可与 before_date 组合使用缩小范围。
    """

    ids: Optional[List[int]] = None
    actions: Optional[List[str]] = None  # 支持多个操作类型（前端 action_types → actions）
    action: Optional[str] = None  # 单操作类型（向后兼容）
    before_date: Optional[str] = None

    @field_validator("ids", mode="before")
    @classmethod
    def coerce_ids_to_int(cls, v):
        """将 ids 归一化为 int 列表，非法值抛出 ValueError（→ 422）。

        深审 LIVE：原实现对入参直接 for-in 迭代 —— 传字符串 "12" 时被逐字符
        解析成 [1, 2]（删错记录）；传标量则抛 TypeError（validator 内非
        ValueError）→ 500。除列表/元组/集合外一律视为单个值整体转换，
        字符串必须整串转 int。
        """
        if v is None:
            return v
        items = list(v) if isinstance(v, (list, tuple, set)) else [v]
        result: List[int] = []
        for item in items:
            try:
                result.append(int(item))
            except (TypeError, ValueError):
                logger.error("BatchDeleteRequest: ids 中包含非整数值 %r", item)
                raise ValueError(f"ids 中包含非整数值: {item!r}，log_id 必须为整数")
        return result

    @field_validator("actions", mode="before")
    @classmethod
    def normalize_actions(cls, v):
        """归一为操作类型列表（深审 #79）。

        原实现对入参直接 for-in：字符串 "login" 被拆成 ['l', 'o', 'g', 'i', 'n']
        （按字符匹配操作类型 → 删错记录），标量 int 则抛 TypeError（validator 内
        非 ValueError → 500）。非列表一律整体作为单个元素处理。
        """
        if v is None:
            return v
        items = list(v) if isinstance(v, (list, tuple, set)) else [v]
        return [str(a).strip() for a in items if a is not None]

    @field_validator("before_date", mode="before")
    @classmethod
    def validate_before_date(cls, v):
        """before_date 必须是合法 ISO 日期。

        历史上非法日期只被 warning 忽略，导致查询完全失去过滤条件后执行
        query.delete()，清空整张审计表。这里在入口 fail-closed：非法值直接 422，
        绝不降级为"无过滤"。
        """
        if v is None:
            return v
        if isinstance(v, str):
            v = v.strip()
            if not v:
                return None
        try:
            datetime.fromisoformat(str(v))
        except ValueError as exc:
            raise ValueError(f"before_date 必须为合法 ISO 日期字符串: {v!r}") from exc
        return v


# ─── 辅助函数 ─────────────────────────────────────────────────────────────────


def get_audit_service(db: Session = Depends(get_db)) -> AuditService:
    return AuditService(db)


def _inclusive_end_date(end_date: Optional[datetime]) -> Optional[datetime]:
    """把「日期」粒度的 end_date 归一为当天结束时刻（含当天）。

    前端日期选择器发送 `YYYY-MM-DD`，FastAPI 解析为当天 00:00:00；原实现
    `created_at <= end_date` 会把结束日当天的记录全部排除（用户选“今天”
    却看不到今天的日志）。只归一零点的值，显式带时分秒的入参原样保留。
    """
    if end_date is None:
        return None
    local_end = (
        datetime.combine(end_date.date(), time.max)
        if end_date.time() == time.min
        else end_date
    )
    # 入参是本地日历时间；AuditLog.created_at 是 UTC 墙钟，必须换算后再比较。
    return to_utc_naive(local_end)


# ─── 审计数据范围收敛（短期改进第 4 项，2026-11-01） ───────────────────────────


def _apply_audit_scope(query, db: Session, current_user, model=None):
    """把审计类查询收敛到当前用户可见的组织范围。

    口径与 ``core.data_permission`` 的严格数据范围一致（R28/W25）：
    - 超级管理员：原样返回（全库可见）；
    - 部门级 admin：仅本组织及组织子树内的用户日志；
    - 无组织归属的 admin：过滤为空集（fail-closed），绝不回落全量；
    - ``user_id`` 为 NULL 的系统日志没有组织归属，内连接后对部门级 admin
      不可见（fail-closed：宁可少看，不可越权）。

    修复背景：2026-11-01 审计发现这些端点只判 ``is_admin`` 就查全库，部门级
    admin 能读到其他组织的用户名 / IP / 详情。
    """
    if is_superuser(current_user):
        return query

    from app.models.audit import AuditLog as AuditLogModel

    target = model if model is not None else AuditLogModel
    org_ids = _get_scope_org_ids(current_user, db=db)
    if not org_ids:
        return query.filter(false())

    from app.models.user import User

    return query.join(User, target.user_id == User.id).filter(User.organization_id.in_(org_ids))


def _query_audit_logs_scoped(
    db: Session,
    current_user,
    *,
    user_id: Optional[int],
    username: Optional[str],
    action: Optional[AuditAction],
    resource_type: Optional[str],
    status: Optional[AuditStatus],
    level: Optional[AuditLevel],
    start_date: Optional[datetime],
    end_date: Optional[datetime],
    page: int,
    page_size: int,
) -> dict:
    """部门级 admin 的分页审计列表（组织子树内查询，字段口径同 AuditService）。"""
    from app.models.audit import AuditLog as AuditLogModel

    query = _apply_audit_scope(db.query(AuditLogModel), db, current_user)
    if user_id:
        query = query.filter(AuditLogModel.user_id == user_id)
    if username:
        query = query.filter(AuditLogModel.username == username)
    if action:
        query = query.filter(AuditLogModel.action == action.value)
    if resource_type:
        query = query.filter(AuditLogModel.resource_type == resource_type)
    if start_date:
        query = query.filter(AuditLogModel.created_at >= start_date)
    if end_date:
        query = query.filter(AuditLogModel.created_at <= end_date)
    if status:
        query = query.filter(AuditLogModel.status == status.value)
    if level:
        query = query.filter(AuditLogModel.level == level.value)

    total = query.count()
    logs = (
        query.order_by(AuditLogModel.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    payload = {
        "items": [log.to_dict() for log in logs],
        "total": total,
        "page": page,
        "page_size": page_size,
    }
    return payload


def _query_audit_stats_scoped(
    db: Session,
    current_user,
    start_date: Optional[datetime] = None,
    end_date: Optional[datetime] = None,
) -> dict:
    """部门级 admin 的审计统计（返回字段与 AuditService.get_audit_stats 一致）。"""
    from app.models.audit import AuditLog as AuditLogModel

    query = _apply_audit_scope(db.query(AuditLogModel), db, current_user)
    if start_date:
        query = query.filter(AuditLogModel.created_at >= start_date)
    if end_date:
        query = query.filter(AuditLogModel.created_at <= end_date)

    by_action = dict(
        query.with_entities(AuditLogModel.action, func.count(AuditLogModel.id))
        .group_by(AuditLogModel.action)
        .all()
    )
    by_status = dict(
        query.with_entities(AuditLogModel.status, func.count(AuditLogModel.id))
        .group_by(AuditLogModel.status)
        .all()
    )
    by_level = dict(
        query.with_entities(AuditLogModel.level, func.count(AuditLogModel.id))
        .group_by(AuditLogModel.level)
        .all()
    )
    top_users = dict(
        query.with_entities(AuditLogModel.username, func.count(AuditLogModel.id))
        .group_by(AuditLogModel.username)
        .order_by(func.count(AuditLogModel.id).desc())
        .limit(10)
        .all()
    )
    recent_activity = query.order_by(AuditLogModel.created_at.desc()).limit(20).all()

    # “今日”是本地日历语义；created_at 存 UTC，本地零点需换算后再比较。
    local_midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    today_start = to_utc_naive(local_midnight)
    today_operations = query.filter(AuditLogModel.created_at >= today_start).count()

    payload = {
        "total_count": query.count(),
        "by_action": by_action,
        "by_status": by_status,
        "by_level": by_level,
        "top_users": top_users,
        "recent_activity": [log.to_dict() for log in recent_activity],
        "today_operations": today_operations,
        "total_operations": query.count(),
        "active_users": len(top_users),
        "failed_operations": sum(
            c for k, c in by_status.items() if str(k).lower() in ("failed", "failure", "error")
        ),
        "warnings": sum(c for k, c in by_level.items() if str(k).lower() in ("warning", "warn")),
    }
    return payload


def _query_security_events_scoped(
    db: Session,
    current_user,
    *,
    severity: Optional[str],
    event_type: Optional[str],
    resolved: Optional[bool],
    start_date: Optional[datetime],
    end_date: Optional[datetime],
    page: int,
    page_size: int,
) -> dict:
    """部门级 admin 的安全事件分页（组织子树内查询，字段口径同 SecurityEventService）。"""
    from app.models.audit import SecurityEvent

    query = _apply_audit_scope(db.query(SecurityEvent), db, current_user, model=SecurityEvent)
    if severity:
        query = query.filter(SecurityEvent.severity == severity)
    if event_type:
        query = query.filter(SecurityEvent.event_type == event_type)
    if resolved is not None:
        query = query.filter(SecurityEvent.resolved == resolved)
    if start_date:
        query = query.filter(SecurityEvent.created_at >= start_date)
    if end_date:
        query = query.filter(SecurityEvent.created_at <= end_date)

    total = query.count()
    events = (
        query.order_by(SecurityEvent.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    payload = {
        "items": [event.to_dict() for event in events],
        "total": total,
        "page": page,
        "page_size": page_size,
    }
    return payload


def get_security_service(db: Session = Depends(get_db)) -> SecurityEventService:
    return SecurityEventService(db)


# ─── 路由：静态路径必须在动态路径（{log_id}）之前注册 ──────────────────────────
# FastAPI 按注册顺序匹配路由，DELETE /logs/batch 若在 DELETE /logs/{log_id}
# 之后注册，"batch" 会被当作整数解析，触发 422 "log_id 必须为整数" 错误。


@router.delete("/logs/batch")
async def batch_delete_audit_logs(
    body: BatchDeleteRequest,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """批量删除审计日志（仅超级管理员）。

    SEC-4（2026-10-31 审计）：删除审计日志会破坏审计链，且删除动作本身的留痕
    也只是普通 audit_logs 行（可被再次批量删除而闭合证据链）。部门级 admin 只应
    查看本单位日志，不得销毁全库证据，故收紧为超级管理员。

    支持三种删除策略：
    - ids: 按 ID 列表删除（优先级最高）
    - actions / action: 按操作类型（列表或单个）删除
    - before_date: 按日期范围删除（可与 actions 组合）
    """
    require_superuser(current_user)

    from app.models.audit import AuditLog as AuditLogModel

    logger.info(
        "批量删除审计日志: user=%s ids=%s actions=%s action=%s before_date=%s",
        getattr(current_user, "username", "?"),
        body.ids,
        body.actions,
        body.action,
        body.before_date,
    )

    query = db.query(AuditLogModel)

    if body.ids:
        # 模式1：按 ID 列表删除（ids 已由 Pydantic coerce 为 int）
        query = query.filter(AuditLogModel.id.in_(body.ids))
    else:
        # 模式2：按操作类型 + 可选日期范围删除
        # 兼容 actions（列表）和 action（单值）
        effective_actions: Optional[List[str]] = None
        if body.actions:
            effective_actions = body.actions
        elif body.action:
            effective_actions = [body.action]

        if effective_actions:
            query = query.filter(AuditLogModel.action.in_(effective_actions))
        elif not body.before_date:
            # 无任何过滤条件时不删除任何记录，防止误删全表
            logger.info("批量删除: 无有效过滤条件，跳过删除")
            return success_response(data={"deleted_count": 0}, message="已删除 0 条日志记录")

        if body.before_date:
            # 入口 schema 已校验；此处再兜一层，非法日期一律 400，绝不放行"无过滤全表删除"
            try:
                dt = to_utc_naive(datetime.fromisoformat(body.before_date))
            except ValueError:
                logger.error("批量删除: before_date 格式无效 %r，拒绝执行", body.before_date)
                raise HTTPException(
                    status_code=400,
                    detail=f"before_date 格式无效: {body.before_date}",
                )
            query = query.filter(AuditLogModel.created_at < dt)

    deleted = query.delete(synchronize_session=False)
    safe_commit(db)
    # 批量删除是杀伤面最大的一次审计链改动，必须留痕（含条件与条数）
    AuditLogger.log(
        action="audit_log_batch_delete",
        username=getattr(current_user, "username", None),
        resource_type="audit",
        details={
            "deleted_count": deleted,
            "ids": list(body.ids) if body.ids else None,
            "actions": list(body.actions) if getattr(body, "actions", None) else None,
            "action": getattr(body, "action", None),
            "before_date": str(body.before_date) if getattr(body, "before_date", None) else None,
        },
        level=AuditLoggerLevel.WARNING,
    )
    logger.info("批量删除审计日志完成: 删除 %d 条", deleted)
    return success_response(data={"deleted_count": deleted}, message=f"已删除 {deleted} 条日志记录")


# ─── 注意：含路径参数的路由必须在所有同前缀静态路由之后注册 ───────────────────


@router.delete("/logs/{log_id}")
async def delete_audit_log(
    log_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """删除单条审计日志（仅超级管理员，SEC-4）"""
    require_superuser(current_user)

    from app.models.audit import AuditLog as AuditLogModel

    logger.info("删除审计日志 id=%d, user=%s", log_id, getattr(current_user, "username", "?"))
    log = db.query(AuditLogModel).filter(AuditLogModel.id == log_id).first()
    if not log:
        logger.warning("删除审计日志失败: id=%d 不存在", log_id)
        raise HTTPException(status_code=404, detail="Audit log not found")

    # 删除前快照：删完就查不到了，审计里必须能回答"删了哪一条"
    _snapshot = {
        "log_id": log.id,
        "log_action": getattr(log, "action", None),
        "log_username": getattr(log, "username", None),
        "log_resource_type": getattr(log, "resource_type", None),
        "log_created_at": str(getattr(log, "created_at", "") or ""),
    }
    db.delete(log)
    safe_commit(db)
    # 自身留痕（2026-10-29 审计，Important）：删除审计日志是最会破坏审计链的操作，
    # 而它此前只写 app.log。AuditLogger 走独立 Session，不受本事务影响。
    AuditLogger.log(
        action="audit_log_delete",
        username=getattr(current_user, "username", None),
        resource_type="audit",
        details=_snapshot,
        level=AuditLoggerLevel.WARNING,
    )
    logger.info("删除审计日志成功 id=%d", log_id)
    return success_response(message="删除成功")


@router.patch("/logs/{log_id}/remark")
async def update_audit_log_remark(
    log_id: int,
    body: AuditRemarkUpdate,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """更新审计日志备注（仅超级管理员，SEC-4；remark 最长 500 字，超长 422）"""
    require_superuser(current_user)

    from app.models.audit import AuditLog as AuditLogModel

    log = db.query(AuditLogModel).filter(AuditLogModel.id == log_id).first()
    if not log:
        raise HTTPException(status_code=404, detail="Audit log not found")

    remark = body.remark
    # Store remark in metadata JSON field
    import json

    meta = log.metadata_ or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except (json.JSONDecodeError, TypeError) as e:
            logger.warning(f"解析审计日志元数据失败 (id={log_id}): {e}")
            meta = {}
    _prev_remark = (meta.get("remark") or "") if isinstance(meta, dict) else ""
    meta["remark"] = remark
    log.metadata_ = meta
    safe_commit(db)
    # 改写审计备注同样会动审计链，必须留痕（含改动前后值）
    AuditLogger.log(
        action="audit_log_remark_update",
        username=getattr(current_user, "username", None),
        resource_type="audit",
        details={
            "log_id": log_id,
            "prev_remark": _prev_remark,
            "new_remark": remark,
        },
        level=AuditLoggerLevel.WARNING,
    )
    return success_response(data={"id": log_id, "remark": remark}, message="备注更新成功")


@router.get("/logs/export")
async def export_audit_logs(  # noqa: C901
    action: Optional[str] = None,
    start_date: Optional[datetime] = None,
    end_date: Optional[datetime] = None,
    format: str = Query("json", pattern="^(json|excel|csv)$"),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """导出审计日志为 JSON / Excel / CSV 格式

    支持三种导出格式：
    - json: 返回 JSON 数据（默认）
    - excel: 返回 .xlsx 文件下载
    - csv: 返回 .csv 文件下载
    需要管理员权限。
    """
    if not is_admin(current_user):
        raise HTTPException(status_code=403, detail="Admin access required")

    from app.models.audit import AuditLog as AuditLogModel

    query = _apply_audit_scope(db.query(AuditLogModel), db, current_user).order_by(
        AuditLogModel.created_at.desc()
    )
    if action:
        query = query.filter(AuditLogModel.action == action)
    if start_date:
        query = query.filter(AuditLogModel.created_at >= to_utc_naive(start_date))
    if end_date:
        query = query.filter(AuditLogModel.created_at <= _inclusive_end_date(end_date))

    # 2026-11-21 修复（审计 P1）：先用 count() 取真实总数，再按上限取行。
    # 旧实现直接 limit(5000) 且 total=len(items)，导出 5000 条时看起来"刚好导完"，
    # 实际可能漏了十几万条 —— 等保取证场景属于数据完整性问题。
    _raw_total = query.count()
    logs = query.limit(AUDIT_EXPORT_LIMIT).all()
    items = []
    for log in logs:
        items.append(
            {
                "id": log.id,
                "time": str(log.created_at) if log.created_at else "",
                "user": log.username or "",
                "action": log.action or "",
                "resource_type": log.resource_type or "",
                "detail": ((log.metadata_ or {}).get("remark", "") if isinstance(log.metadata_, dict) else ""),
                "status": log.status or "success",
                "ip": log.user_ip or "",
            }
        )

    # 真实总数（mock 环境下 count() 可能不是 int，退回本次返回条数）
    _total = _raw_total if isinstance(_raw_total, int) else len(items)
    # 截断提示头（与 /export/* 同一实现，前端 request.ts 会自动弹提示）
    from app.api.v1.import_export.export import _truncation_headers

    _export_headers = _truncation_headers(_total, len(items), limit=AUDIT_EXPORT_LIMIT)

    # JSON 格式直接返回数据：total 用真实总数
    if format == "json":
        return ok_list(items=items, total=_total)

    # Excel / CSV 格式返回文件下载
    import io
    from fastapi.responses import StreamingResponse
    from urllib.parse import quote

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    if format == "excel":
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Font, PatternFill, Alignment

            wb = Workbook()
            ws = wb.active
            ws.title = "审计日志"

            # 表头样式
            header_font = Font(bold=True, color="FFFFFF")
            header_fill = PatternFill(start_color="2B579A", end_color="2B579A", fill_type="solid")
            headers = ["ID", "时间", "用户", "操作", "资源类型", "详情", "状态", "IP地址"]
            ws.append(headers)
            for col_idx in range(1, len(headers) + 1):
                cell = ws.cell(row=1, column=col_idx)
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = Alignment(horizontal="center")

            for item in items:
                # SEC（2026-11-01）：审计详情含用户可控文本，导出 Excel 前净化公式前缀
                from app.utils.export_safety import sanitize_row

                ws.append(sanitize_row([
                    item["id"],
                    item["time"],
                    item["user"],
                    item["action"],
                    item["resource_type"],
                    item["detail"],
                    item["status"],
                    item["ip"],
                ]))

            # 自动列宽
            for col in ws.columns:
                max_length = 0
                col_letter = col[0].column_letter
                for cell in col:
                    try:
                        if len(str(cell.value)) > max_length:
                            max_length = len(str(cell.value))
                    except Exception as e:  # noqa: E501 — openpyxl 在 append 时已将单元格值规范化为合法类型，str() 不可能再抛异常，此降级分支不可达
                        logger.debug("Excel 列宽计算跳过单元格: %s", e)
                adjusted_width = min(max_length + 2, 50)
                ws.column_dimensions[col_letter].width = adjusted_width

            output = io.BytesIO()
            wb.save(output)
            output.seek(0)

            filename = f"audit_report_{timestamp}.xlsx"
            return StreamingResponse(
                output,
                media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers={
                    "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
                    **_export_headers,
                },
            )
        except ImportError:  # pragma: no cover - 可选依赖未安装时的功能降级分支
            logger.warning("openpyxl 未安装，回退到 CSV 格式")

    # CSV 格式
    import csv
    output = io.StringIO()
    output.write('\ufeff')  # BOM for Excel UTF-8 compatibility
    field_names = ["id", "time", "user", "action",
                   "resource_type", "detail", "status", "ip"]
    writer = csv.DictWriter(output, fieldnames=field_names)
    writer.writeheader()
    # SEC（2026-11-01）：CSV 分支同样净化公式注入前缀
    from app.utils.export_safety import sanitize_mapping

    writer.writerows(sanitize_mapping(item) for item in items)

    csv_bytes = output.getvalue().encode("utf-8")
    filename = f"audit_report_{timestamp}.csv"
    return StreamingResponse(
        io.BytesIO(csv_bytes),
        media_type="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
            **_export_headers,
        },
    )


@router.get("/logs")
async def get_audit_logs(
    user_id: Optional[int] = None,
    username: Optional[str] = None,
    action: Optional[str] = None,
    resource_type: Optional[str] = None,
    status: Optional[str] = None,
    level: Optional[str] = None,
    start_date: Optional[datetime] = None,
    end_date: Optional[datetime] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not is_admin(current_user):
        raise HTTPException(status_code=403, detail="Admin access required")

    audit = AuditService(db)

    try:
        action_enum = AuditAction(action) if action else None
        status_enum = AuditStatus(status) if status else None
        level_enum = AuditLevel(level) if level else None
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid parameter value")

    username_filter = username.strip() if isinstance(username, str) and username.strip() else None
    start_date = to_utc_naive(start_date) if start_date else None
    end_date_filter = _inclusive_end_date(end_date)

    if is_superuser(current_user):
        return audit.query_audit_logs(
            user_id=user_id,
            username=username_filter,
            action=action_enum,
            resource_type=resource_type,
            start_date=start_date,
            end_date=end_date_filter,
            status=status_enum,
            level=level_enum,
            page=page,
            page_size=page_size,
        )

    return _query_audit_logs_scoped(
        db,
        current_user,
        user_id=user_id,
        username=username_filter,
        action=action_enum,
        resource_type=resource_type,
        status=status_enum,
        level=level_enum,
        start_date=start_date,
        end_date=end_date_filter,
        page=page,
        page_size=page_size,
    )


@router.get("/logs-v2", dependencies=[Depends(require_action("audit:read", module="audit"))])
async def get_audit_logs_v2(
    action: Optional[str] = None,
    username: Optional[str] = None,
    status: Optional[str] = None,
    level: Optional[str] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """新审计表 ``audit_logs_v2`` 只读查询（无 PATCH/DELETE 入口）。"""
    if not is_admin(current_user):
        raise HTTPException(status_code=403, detail="Admin access required")

    query = db.query(AuditLogV2)
    for field, value in (
        ("action", action), ("username", username), ("status", status), ("level", level)
    ):
        if value:
            query = query.filter(getattr(AuditLogV2, field) == value)
    total = query.count()
    rows = (
        query.order_by(AuditLogV2.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return ok_list([row.to_dict() for row in rows], total, page, page_size)


@router.get("/logs/{log_id}")
async def get_audit_log_detail(log_id: int, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    if not is_admin(current_user):
        raise HTTPException(status_code=403, detail="Admin access required")

    from app.models.audit import AuditLog as AuditLogModel

    query = _apply_audit_scope(db.query(AuditLogModel), db, current_user)
    log = query.filter(AuditLogModel.id == log_id).first()

    if not log:
        raise HTTPException(status_code=404, detail="Audit log not found")

    # 原实现直接 return log —— 裸 ORM 会按列全量外泄（含 metadata_ 等内部字段），
    # 且没有 response_model 兜底（2026-10-29 审计）。改为显式白名单字段。
    return success_response(
        data={
            "id": log.id,
            "user_id": getattr(log, "user_id", None),
            "username": getattr(log, "username", None),
            "action": getattr(log, "action", None),
            "resource_type": getattr(log, "resource_type", None),
            "resource_id": getattr(log, "resource_id", None),
            "status": getattr(log, "status", None),
            "level": getattr(log, "level", None),
            "user_ip": getattr(log, "user_ip", None),
            "created_at": str(getattr(log, "created_at", "") or ""),
            "metadata": getattr(log, "metadata_", None),
        }
    )


@router.get("/stats")
async def get_audit_stats(
    start_date: Optional[datetime] = None,
    end_date: Optional[datetime] = None,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not is_admin(current_user):
        raise HTTPException(status_code=403, detail="Admin access required")

    start_date = to_utc_naive(start_date) if start_date else None
    end_date = _inclusive_end_date(end_date)
    audit = AuditService(db)
    if is_superuser(current_user):
        return audit.get_audit_stats(start_date=start_date, end_date=end_date)

    return _query_audit_stats_scoped(db, current_user, start_date=start_date, end_date=end_date)


@router.get("/actions")
async def get_available_actions():
    return success_response(data={"actions": [a.value for a in AuditAction]})


@router.get("/levels")
async def get_available_levels():
    return success_response(data={"levels": [level.value for level in AuditLevel]})


@router.get("/security/events")
async def get_security_events(
    severity: Optional[str] = None,
    event_type: Optional[str] = None,
    resolved: Optional[bool] = None,
    start_date: Optional[datetime] = None,
    end_date: Optional[datetime] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not is_admin(current_user):
        raise HTTPException(status_code=403, detail="Admin access required")

    start_date = to_utc_naive(start_date) if start_date else None
    end_date = _inclusive_end_date(end_date)
    service = SecurityEventService(db)
    if is_superuser(current_user):
        return service.get_events(
            severity=severity,
            event_type=event_type,
            resolved=resolved,
            start_date=start_date,
            end_date=end_date,
            page=page,
            page_size=page_size,
        )

    return _query_security_events_scoped(
        db,
        current_user,
        severity=severity,
        event_type=event_type,
        resolved=resolved,
        start_date=start_date,
        end_date=end_date,
        page=page,
        page_size=page_size,
    )


@router.get("/security/stats")
async def get_security_stats(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    if not is_admin(current_user):
        raise HTTPException(status_code=403, detail="Admin access required")

    service = SecurityEventService(db)
    return service.get_security_stats()


@router.post("/security/events/{event_id}/resolve")
async def resolve_security_event(
    event_id: int,
    resolution_notes: str,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not is_admin(current_user):
        raise HTTPException(status_code=403, detail="Admin access required")

    service = SecurityEventService(db)
    event = service.resolve_event(
        event_id=event_id,
        resolved_by=current_user.id,
        resolution_notes=resolution_notes,
    )

    if not event:
        raise HTTPException(status_code=404, detail="Security event not found")

    return success_response(data={"event": event}, message="Event resolved")


@router.get("/login-attempts")
async def get_login_attempts(
    username: Optional[str] = None,
    ip_address: Optional[str] = None,
    start_date: Optional[datetime] = None,
    end_date: Optional[datetime] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not is_admin(current_user):
        raise HTTPException(status_code=403, detail="Admin access required")

    from app.models.audit import LoginAttempt

    query = db.query(LoginAttempt)

    if username:
        query = query.filter(LoginAttempt.username == username)
    if ip_address:
        query = query.filter(LoginAttempt.ip_address == ip_address)
    start_date = to_utc_naive(start_date) if start_date else None
    end_date = _inclusive_end_date(end_date)
    if start_date:
        query = query.filter(LoginAttempt.attempt_time >= start_date)
    if end_date:
        query = query.filter(LoginAttempt.attempt_time <= end_date)

    total = query.count()
    attempts = query.order_by(LoginAttempt.attempt_time.desc()).offset((page - 1) * page_size).limit(page_size).all()

    return ok_list(items=[att.to_dict() for att in attempts], total=total, page=page, page_size=page_size)


@router.get("/api-access")
async def get_api_access_logs(
    user_id: Optional[int] = None,
    endpoint: Optional[str] = None,
    start_date: Optional[datetime] = None,
    end_date: Optional[datetime] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not is_admin(current_user):
        raise HTTPException(status_code=403, detail="Admin access required")

    from app.models.audit import APIAccessLog

    query = _apply_audit_scope(db.query(APIAccessLog), db, current_user, model=APIAccessLog)

    if user_id:
        query = query.filter(APIAccessLog.user_id == user_id)
    if endpoint:
        query = query.filter(APIAccessLog.endpoint.contains(endpoint))
    start_date = to_utc_naive(start_date) if start_date else None
    end_date = _inclusive_end_date(end_date)
    if start_date:
        query = query.filter(APIAccessLog.created_at >= start_date)
    if end_date:
        query = query.filter(APIAccessLog.created_at <= end_date)

    total = query.count()
    logs = query.order_by(APIAccessLog.created_at.desc()).offset((page - 1) * page_size).limit(page_size).all()

    return ok_list(items=[log.to_dict() for log in logs], total=total, page=page, page_size=page_size)


@router.get("/exports")
async def get_export_logs(
    user_id: Optional[int] = None,
    export_type: Optional[str] = None,
    start_date: Optional[datetime] = None,
    end_date: Optional[datetime] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not is_admin(current_user):
        raise HTTPException(status_code=403, detail="Admin access required")

    from app.models.audit import DataExportLog

    query = db.query(DataExportLog)

    if user_id:
        query = query.filter(DataExportLog.user_id == user_id)
    if export_type:
        query = query.filter(DataExportLog.export_type == export_type)
    start_date = to_utc_naive(start_date) if start_date else None
    end_date = _inclusive_end_date(end_date)
    if start_date:
        query = query.filter(DataExportLog.created_at >= start_date)
    if end_date:
        query = query.filter(DataExportLog.created_at <= end_date)

    total = query.count()
    logs = query.order_by(DataExportLog.created_at.desc()).offset((page - 1) * page_size).limit(page_size).all()

    return ok_list(items=[log.to_dict() for log in logs], total=total, page=page, page_size=page_size)


@router.get("/user-activity/{user_id}")
async def get_user_activity(
    user_id: int,
    days: int = Query(7, ge=1, le=90),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if (
        not is_admin(current_user)
        and getattr(current_user, "id", None) != user_id
    ):
        raise HTTPException(status_code=403, detail="Access denied")

    from datetime import timedelta

    from app.models.audit import AuditLog

    # AuditLog.created_at 为 UTC 墙钟列：窗口基准必须用 UTC 口径
    start_date = utcnow() - timedelta(days=days)

    logs = (
        db.query(AuditLog)
        .filter(AuditLog.user_id == user_id, AuditLog.created_at >= start_date)
        .order_by(AuditLog.created_at.desc())
        .all()
    )

    action_counts: dict[Any, Any] = {}
    for log in logs:
        action = log.action
        action_counts[action] = action_counts.get(action, 0) + 1

    return success_response(data={
        "user_id": user_id,
        "period_days": days,
        "total_actions": len(logs),
        "action_breakdown": action_counts,
        "recent_activity": [log.to_dict() for log in logs[:20]],
    })
