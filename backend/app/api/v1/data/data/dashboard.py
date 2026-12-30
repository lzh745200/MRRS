"""
仪表盘API路由
提供前端 HomeSafe.vue 首页所需的统计数据

优化说明：
- 使用 SupportedVillage + VillagePopulation 替代旧的 Village 表（业务数据统一）
- 将 10+ 次独立 SQL 查询合并为 3 条聚合查询
- 实现 data_completeness、pending_approvals 真实计算
- 添加 diskcache 缓存（TTL=5分钟）
- recent-activities 覆盖项目、经费、审批多类事件
"""

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import and_, case, false, func, or_
from sqlalchemy.orm import Session, joinedload

from app.core.data_permission import OrgScopeFilter, get_org_scope
from app.core.config import settings
from app.core.database import SessionLocal, get_db
from app.core.response import success_response
from app.core.permission_utils import is_admin
from app.core.security import get_current_user
from app.core.space_context import get_current_space_id
from app.core.space_registry import new_space_session
from app.models.approval import ApprovalTask
from app.models.fund import Fund
from app.models.project import Project
from app.models.school import School
from app.models.supported_village import SupportedVillage, VillagePopulation
from app.models.user import User
from app.utils.time_utils import to_local, utcnow_naive

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/dashboard", tags=["仪表盘"])

# 年份范围（帮扶数据应填报的年份起始年）
_DATA_START_YEAR = 2021

# ==================== diskcache 缓存 ====================
_CACHE_TTL_SECONDS = 120  # 2 分钟


def _init_cache():
    """创建仪表盘磁盘缓存，返回 `(cache, ttl)`。

    缓存只是加速层，**初始化失败必须降级而不能抛出**：本模块处于
    `app.api.v1.__init__` 的导入链上，异常穿透就是**整个后端启动失败**（端口永不监听）。
    2026-10-31 打包实测：已存在的 `cache.db` / 残留 `-wal`、`-shm` 使
    `diskcache.Cache(...)` 抛 `sqlite3.OperationalError`
    （`attempt to write a readonly database` / `unable to open database file`），
    原实现只捕 `ImportError` → 按下即崩。

    出错时返回 `(None, 0)`；调用方（`_get_cached` / `_set_cached` /
    `invalidate_dashboard_cache`）都已处理 `None`，行为退化为直查。
    """
    try:
        import diskcache

        _cache_dir = settings.CACHE_DIR
        os.makedirs(_cache_dir, exist_ok=True)
        cache = diskcache.Cache(
            os.path.join(_cache_dir, "dashboard"),
            # 默认 timeout=60s：缓存目录异常（只读 / -wal 损坏）时 sqlite 会长时间阻塞。
            # 2 秒足够正常写入，异常时尽快失败并走降级。
            timeout=2,
            size_limit=50 * 1024 * 1024,  # 50MB
            # 用 JSON 序列化替代默认的 pickle（CVE-2025-69872 / PYSEC-2026-2447：
            # diskcache ≤5.6.3 默认 pickle，能写缓存目录者即可在读取时执行任意代码，
            # 上游暂无修复版本）。此处缓存内容均为 JSON 可序列化的统计结果，
            # 换 JSONDisk 行为等价而彻底消除反序列化执行面。
            disk=diskcache.JSONDisk,
        )
        return cache, _CACHE_TTL_SECONDS
    except ImportError:  # pragma: no cover —— diskcache 为项目已安装依赖，导入失败分支在当前环境不可执行
        logger.warning("diskcache 未安装，仪表盘缓存已禁用")
        return None, 0
    except Exception as exc:  # noqa: BLE001 - 缓存不可用必须降级，绝不能拖垮后端启动
        logger.warning("仪表盘缓存初始化失败（已降级为直查）: %s", exc)
        return None, 0


_cache = None
_CACHE_TTL = 0
# 是否已尝试过初始化。失败也置 True —— 缓存不可用时不能每个请求都重试一遍。
_cache_initialized = False


def _session_for_current_space():
    """沿用模块级 SessionLocal 供既有测试替换；非默认空间打开该空间的库。"""
    if get_current_space_id() == "default":
        return SessionLocal()
    return new_space_session()


def _scoped_cache_key(key: str) -> str:
    """磁盘缓存在各空间之间共用同一目录，非默认空间必须带空间前缀。"""
    space_id = get_current_space_id()
    return key if space_id == "default" else f"{space_id}:{key}"


def _get_cache():
    """懒初始化仪表盘缓存，返回 cache 对象或 None。

    为什么懒加载：本模块位于 app.api.v1.__init__ 的导入链上。2026-10-31 打包实测，
    导入期构造 diskcache.Cache(...) 时若缓存目录不可写，diskcache 内部
    _execute_with_retry 会长时间重试（实测 4 分钟仍未返回）——表现为后端进程活着、
    但 8000 端口永不监听、连日志都来不及初始化。改成首次访问才建缓存后，
    最坏情况只是这一次查询降级直查，启动不再受影响。
    """
    global _cache, _CACHE_TTL, _cache_initialized
    if _cache_initialized:
        return _cache
    _cache_initialized = True
    _cache, _CACHE_TTL = _init_cache()
    return _cache


def _get_cached(key: str):
    """安全地从缓存读取"""
    cache = _get_cache()
    if cache is None:
        return None
    try:
        return cache.get(_scoped_cache_key(key))
    except Exception:
        logger.warning("仪表盘缓存读取失败", exc_info=True)
        return None


def _set_cached(key: str, value, ttl: int = 0):
    """安全地写入缓存（ttl 传 0 时用初始化得到的默认 TTL）"""
    cache = _get_cache()
    if cache is None:
        return
    try:
        cache.set(_scoped_cache_key(key), value, expire=ttl or _CACHE_TTL)
    except Exception:
        logger.debug("写入仪表盘缓存失败")


def invalidate_dashboard_cache():
    """清除仪表盘缓存，供其他模块在数据变更后调用"""
    cache = _get_cache()
    if cache is None:
        return
    try:
        cache.clear()
    except Exception:
        logger.debug("清除仪表盘缓存失败")


# ==================== 聚合查询 ====================


def _query_village_stats(db: Session, data_scope: OrgScopeFilter) -> dict:
    """查询1：帮扶村 + 人口 + 学校统计（基于 SupportedVillage）"""
    # 帮扶村查询（带数据范围过滤）— 用 subquery 避免大 IN 列表物化到 Python
    village_query = db.query(SupportedVillage.id).filter(
        SupportedVillage.is_active == True  # noqa: E712
    )
    village_query = data_scope.filter_by_org_ids(
        village_query, SupportedVillage.organization_id,
        created_by_column=SupportedVillage.created_by,
    )
    village_subq = village_query.subquery()
    total_villages = db.query(func.count()).select_from(village_subq).scalar() or 0

    # 人口/户数：**每村取各自最新年份**（W18 P0-1 口径）。
    # 与 services/analytics_service 的裸 SQL 分支口径一致（后者 W27 已同步修正）；
    # 由 tests/unit/test_w27_metrics_unify.py 用同一 fixture 锁定两者同数。
    total_population = 0
    total_households = 0
    if total_villages > 0:
        pop_subq = (
            db.query(
                VillagePopulation.supported_village_id.label("vid"),
                func.max(VillagePopulation.year).label("max_year"),
            )
            .group_by(VillagePopulation.supported_village_id)
            .subquery()
        )
        pop_row = (
            db.query(
                func.coalesce(func.sum(VillagePopulation.total_population), 0),
                func.coalesce(func.sum(VillagePopulation.total_households), 0),
            )
            .join(
                pop_subq,
                and_(
                    VillagePopulation.supported_village_id == pop_subq.c.vid,
                    VillagePopulation.year == pop_subq.c.max_year,
                ),
            )
            .filter(VillagePopulation.supported_village_id.in_(db.query(village_subq.c.id)))
            .first()
        )
        if pop_row:
            total_population = int(pop_row[0] or 0)
            total_households = int(pop_row[1] or 0)

    # 学校统计（带数据范围过滤，仅统计活跃学校）
    school_query = db.query(
        func.count(School.id),
        func.coalesce(func.sum(case((School.support_status == "active", 1), else_=0)), 0),
        func.coalesce(func.sum(School.student_count), 0),
        func.coalesce(func.sum(School.teacher_count), 0),
    ).filter(School.is_active == True)  # noqa: E712
    school_query = data_scope.filter_by_org_ids(
        school_query, School.organization_id, created_by_column=School.created_by
    )

    school_row = school_query.first()
    total_schools = int(school_row[0]) if school_row else 0
    schools_active = int(school_row[1]) if school_row else 0
    total_students = int(school_row[2]) if school_row else 0
    total_teachers = int(school_row[3]) if school_row else 0

    return {
        "total_villages": total_villages,
        "total_population": total_population,
        "total_households": total_households,
        "total_schools": total_schools,
        "schools_active": schools_active,
        "total_students": total_students,
        "total_teachers": total_teachers,
    }


def _query_fund_stats(db: Session, data_scope: OrgScopeFilter) -> dict:
    """查询2：经费聚合（按 status 分组一次性获取，带数据范围过滤）"""
    query = db.query(
        Fund.status,
        func.coalesce(func.sum(Fund.amount), 0),
    ).filter(Fund.is_active == True)  # noqa: E712

    # 非管理员仅统计关联到可访问帮扶村/学校的经费
    if not data_scope.has_full_access():
        from sqlalchemy import or_

        # 可访问帮扶村用 subquery（与 _query_village_stats 一致），避免大 IN 列表
        # 物化到 Python；子查询为空时 IN 恒为假，or_ 兜底为"未关联村的经费"——
        # 与原"无可访问村时只统计未关联村经费"分支语义完全一致
        village_query = db.query(SupportedVillage.id).filter(
            SupportedVillage.is_active == True  # noqa: E712
        )
        village_query = data_scope.filter_by_org_ids(
            village_query, SupportedVillage.organization_id,
            created_by_column=SupportedVillage.created_by,
        )
        # W18 P1-2：未关联帮扶村的经费（village_id IS NULL）没有村归属判据，
        # 原实现无条件纳入 → 非管理员看到的"总经费"包含其它组织的未关联村经费。
        # 改为按 Fund.organization_id 判域（Fund 自身有组织列）；无归属的经费
        # 仅全局管理员可见（data_scope 全量时不会进入本分支）。
        fund_scope_query = data_scope.filter_by_org_ids(
            db.query(Fund.id).filter(Fund.is_active == True),  # noqa: E712
            Fund.organization_id,
            created_by_column=Fund.created_by,
        )
        query = query.filter(
            or_(
                Fund.village_id.in_(village_query),
                and_(Fund.village_id.is_(None), Fund.id.in_(fund_scope_query)),
            )
        )

    rows = query.group_by(Fund.status).all()

    funds_total = 0.0
    funds_allocated = 0.0
    funds_pending = 0.0
    funds_planned = 0.0
    allocated_statuses = {"approved", "allocated", "completed", "audited"}

    for status_val, amount in rows:
        amount_f = float(amount)
        funds_total += amount_f
        if status_val in allocated_statuses:
            funds_allocated += amount_f
        elif status_val == "pending":
            funds_pending += amount_f
        elif status_val == "planned":
            funds_planned += amount_f

    return {
        "total_funds": round(funds_total, 2),
        "funds_allocated": round(funds_allocated, 2),
        "funds_pending": round(funds_pending, 2),
        "funds_planned": round(funds_planned, 2),
    }


def _apply_project_scope(query, data_scope: OrgScopeFilter):
    """非管理员按组织数据范围过滤项目（项目总数与状态分布共用同一口径）"""
    if data_scope.has_full_access():
        return query
    if hasattr(Project, "organization_id") and data_scope.org_ids:
        return data_scope.filter_by_org_ids(query, Project.organization_id)
    if data_scope.org_names:
        # 回退到文本匹配（按项目负责单位/部门过滤）
        from sqlalchemy import or_

        conditions = []
        for name in data_scope.org_names:
            if len(name) >= 2:
                if hasattr(Project, "responsible_unit"):
                    conditions.append(Project.responsible_unit.contains(name))
                if hasattr(Project, "department"):
                    conditions.append(Project.department.contains(name))
        if conditions:
            return query.filter(or_(*conditions))
        return query.filter(False)
    return query


def _query_project_approval_stats(db: Session, data_scope: OrgScopeFilter, user_id: Optional[int] = None) -> dict:
    """查询3：项目聚合 + 审批待办 + 用户数 + 数据完整性

    全量访问（管理员）保持系统级口径；非全量访问时审批待办/用户数/完整度
    均收敛到用户可访问范围，避免向受限用户泄漏全局规模。
    """
    # 项目统计（按数据范围过滤）
    proj_query = db.query(
        func.count(Project.id),
        func.coalesce(func.sum(case((Project.status.in_(["active", "in_progress"]), 1), else_=0)), 0),
    ).filter(
        Project.status != "cancelled",
        Project.is_active == True,  # noqa: E712
    )
    proj_query = _apply_project_scope(proj_query, data_scope)
    proj_row = proj_query.first()
    total_projects = int(proj_row[0]) if proj_row else 0
    active_projects = int(proj_row[1]) if proj_row else 0

    # 项目状态分布（汇报大屏饼图用；与项目总数同口径，一条 group_by 完成）
    status_rows = (
        _apply_project_scope(
            db.query(Project.status, func.count(Project.id)).filter(
                Project.status != "cancelled",
                Project.is_active == True,  # noqa: E712
            ),
            data_scope,
        )
        .group_by(Project.status)
        .all()
    )
    projects_by_status = {str(s): int(c) for s, c in status_rows}

    # 审批待办
    # 全量访问：系统级待审批总数；非全量访问：ApprovalTask 无组织列，
    # 收敛为"当前用户提交的待审批"（submitter_id 过滤），不泄漏全局审批规模
    pending_approvals = 0
    try:
        approval_query = db.query(func.count(ApprovalTask.id)).filter(
            ApprovalTask.status == "pending"
        )
        if not data_scope.has_full_access():
            approval_query = approval_query.filter(
                ApprovalTask.submitter_id == (user_id if user_id is not None else -1)
            )
        pending_approvals = approval_query.scalar() or 0
    except Exception as e:
        logger.warning("查询审批待办失败: %s", e)

    # 用户总数（仅活跃用户）
    # 全量访问：系统级；非全量访问：可访问组织的活跃用户数
    users_query = db.query(func.count(User.id)).filter(User.is_active == True)  # noqa: E712
    if not data_scope.has_full_access():
        if data_scope.org_ids:
            users_query = users_query.filter(User.organization_id.in_(data_scope.org_ids))
        else:
            users_query = users_query.filter(false())
    total_users = users_query.scalar() or 0

    # 数据完整性：帮扶村已填报年份数 / 应填报年份数
    # 全量访问：全局口径；非全量访问：可访问帮扶村范围内
    current_year = datetime.now().year
    expected_years = max(current_year - _DATA_START_YEAR + 1, 1)
    data_completeness = 0.0

    village_count_query = db.query(func.count(SupportedVillage.id)).filter(
        SupportedVillage.is_active == True  # noqa: E712
    )
    if not data_scope.has_full_access():
        village_count_query = data_scope.filter_by_org_ids(
            village_count_query, SupportedVillage.organization_id,
            created_by_column=SupportedVillage.created_by,
        )
    total_villages_count = village_count_query.scalar() or 0
    if total_villages_count > 0:
        # 简化计算：总填报条数 / (村数 × 应填年份数)
        total_expected = total_villages_count * expected_years
        filled_query = db.query(func.count(VillagePopulation.id))
        if not data_scope.has_full_access():
            accessible_villages = db.query(SupportedVillage.id).filter(
                SupportedVillage.is_active == True  # noqa: E712
            )
            accessible_villages = data_scope.filter_by_org_ids(
                accessible_villages, SupportedVillage.organization_id,
                created_by_column=SupportedVillage.created_by,
            )
            filled_query = filled_query.filter(
                VillagePopulation.supported_village_id.in_(accessible_villages)
            )
        total_filled = filled_query.scalar() or 0
        data_completeness = round(min(total_filled / total_expected, 1.0), 4) if total_expected > 0 else 0.0

    return {
        "total_projects": total_projects,
        "active_projects": active_projects,
        "pending_approvals": int(pending_approvals),
        "total_users": int(total_users),
        "data_completeness": data_completeness,
        # 汇报大屏"项目状态分布"饼图数据源（键=状态，值=项目数）
        "projects_by_status": projects_by_status,
    }


def _scope_village_query(query, data_scope: OrgScopeFilter):
    """把组织范围挂到帮扶村查询上（非全量访问时）。"""
    if data_scope.has_full_access():
        return query
    return data_scope.filter_by_org_ids(
        query, SupportedVillage.organization_id, created_by_column=SupportedVillage.created_by
    )


def _scope_village_ids(db: Session, data_scope: OrgScopeFilter):
    """数据域内的帮扶村 id 子查询（子表按村收敛用）。"""
    query = db.query(SupportedVillage.id).filter(SupportedVillage.is_active == True)  # noqa: E712
    return _scope_village_query(query, data_scope)


def _compute_trends(db: Session, data_scope: OrgScopeFilter) -> dict:
    """计算各KPI的30天环比趋势百分比

    H2 修复：四个趋势查询（村/项目/学校/资金）此前一律全局聚合，导致受限用户
    在大屏上仍能看到全库环比；现全部套数据范围，与 /stats 其它指标同口径。
    人口/人均收入经帮扶村子查询收敛（年度表本身无组织列）。
    """
    thirty_days_ago = datetime.now(timezone.utc) - timedelta(days=30)
    trends = {}

    try:
        # 帮扶村趋势
        current_villages = _scope_village_query(
            db.query(func.count(SupportedVillage.id)).filter(
                SupportedVillage.is_active == True  # noqa: E712
            ),
            data_scope,
        ).scalar() or 0
        prev_villages = _scope_village_query(
            db.query(func.count(SupportedVillage.id)).filter(
                SupportedVillage.is_active == True,  # noqa: E712
                SupportedVillage.created_at <= thirty_days_ago,
            ),
            data_scope,
        ).scalar() or 0
        trends["villages"] = _pct_change(current_villages, prev_villages)

        # 项目趋势
        current_projects = _apply_project_scope(
            db.query(func.count(Project.id)).filter(
                Project.is_active == True,  # noqa: E712
                Project.status != "cancelled",
            ),
            data_scope,
        ).scalar() or 0
        prev_projects = _apply_project_scope(
            db.query(func.count(Project.id)).filter(
                Project.is_active == True,  # noqa: E712
                Project.status != "cancelled",
                Project.created_at <= thirty_days_ago,
            ),
            data_scope,
        ).scalar() or 0
        trends["projects"] = _pct_change(current_projects, prev_projects)

        # 学校趋势
        school_current_q = db.query(func.count(School.id)).filter(School.is_active == True)  # noqa: E712
        school_prev_q = db.query(func.count(School.id)).filter(
            School.is_active == True,  # noqa: E712
            School.created_at <= thirty_days_ago,
        )
        if not data_scope.has_full_access():
            school_current_q = data_scope.filter_by_org_ids(
                school_current_q, School.organization_id, created_by_column=School.created_by
            )
            school_prev_q = data_scope.filter_by_org_ids(
                school_prev_q, School.organization_id, created_by_column=School.created_by
            )
        current_schools = school_current_q.scalar() or 0
        prev_schools = school_prev_q.scalar() or 0
        trends["schools"] = _pct_change(current_schools, prev_schools)

        # 资金趋势（Fund 有 organization_id，直接按组织范围收敛）
        fund_current_q = db.query(func.coalesce(func.sum(Fund.amount), 0)).filter(
            Fund.is_active == True  # noqa: E712
        )
        fund_prev_q = db.query(func.coalesce(func.sum(Fund.amount), 0)).filter(
            Fund.is_active == True,  # noqa: E712
            Fund.created_at <= thirty_days_ago,
        )
        if not data_scope.has_full_access():
            fund_current_q = data_scope.filter_by_org_ids(
                fund_current_q, Fund.organization_id, created_by_column=Fund.created_by
            )
            fund_prev_q = data_scope.filter_by_org_ids(
                fund_prev_q, Fund.organization_id, created_by_column=Fund.created_by
            )
        current_funds = fund_current_q.scalar() or 0
        prev_funds = fund_prev_q.scalar() or 0
        trends["funds"] = _pct_change(float(current_funds), float(prev_funds))

        # 人口/人均收入为年度数据，30 天窗口无环比意义——采用最新数据年同比
        max_pop_year = (
            db.query(func.max(VillagePopulation.year))
            .filter(VillagePopulation.supported_village_id.in_(_scope_village_ids(db, data_scope)))
            .scalar()
        )
        if max_pop_year:
            cur_pop = (
                db.query(func.coalesce(func.sum(VillagePopulation.total_population), 0))
                .filter(
                    VillagePopulation.year == max_pop_year,
                    VillagePopulation.supported_village_id.in_(_scope_village_ids(db, data_scope)),
                )
                .scalar()
                or 0
            )
            prev_pop = (
                db.query(func.coalesce(func.sum(VillagePopulation.total_population), 0))
                .filter(
                    VillagePopulation.year == max_pop_year - 1,
                    VillagePopulation.supported_village_id.in_(_scope_village_ids(db, data_scope)),
                )
                .scalar()
                or 0
            )
            trends["population_yoy"] = _pct_change(float(cur_pop), float(prev_pop))

            cur_income = round(_avg_per_capita_income(db, data_scope, year=max_pop_year), 2)
            prev_income = round(_avg_per_capita_income(db, data_scope, year=max_pop_year - 1), 2)
            trends["income_yoy"] = _pct_change(cur_income, prev_income)

    except Exception:
        # 趋势接口静默返回空会误导看板决策，升级为 warning 可观测
        logger.warning("趋势计算失败，返回空趋势", exc_info=True)

    return trends


def _pct_change(current, previous) -> float:
    """计算环比百分比变化"""
    if previous == 0:
        return 100.0 if current > 0 else 0.0
    return round((current - previous) / previous * 100, 1)


@router.get("/stats")
async def get_dashboard_stats(
    refresh: bool = False,
    current_user=Depends(get_current_user),
    data_scope: OrgScopeFilter = Depends(get_org_scope),
    db: Session = Depends(get_db),
):
    """获取仪表盘统计数据（带缓存，按用户组织范围过滤，refresh=true 跳过缓存）"""
    user_id = getattr(current_user, "id", 0)
    cache_key = f"dashboard_stats:{user_id}"
    if not refresh:
        cached = _get_cached(cache_key)
        if cached is not None:
            return success_response(data=cached)

    try:
        village_stats = _query_village_stats(db, data_scope)
        fund_stats = _query_fund_stats(db, data_scope)
        project_stats = _query_project_approval_stats(db, data_scope, user_id=user_id)

        result = {**village_stats, **fund_stats, **project_stats}

        # 计算30天环比趋势
        trends = _compute_trends(db, data_scope)
        result["trends"] = trends

        # 检查是否有任何非零数据
        has_data = any(
            isinstance(v, (int, float)) and v > 0
            for v in result.values()
            if not isinstance(v, dict)
        )

        # 如果完全没有数据，返回 None 而不是全0
        if not has_data:
            return None

        _set_cached(cache_key, result)
        return success_response(data=result)
    except Exception as e:
        logger.error("仪表盘统计查询失败: %s", e, exc_info=True)
        # 故障必须与“确实没有数据”区分；否则前端会把查询失败展示成 0。
        raise HTTPException(status_code=500, detail="仪表盘统计查询失败，请稍后重试")


@router.get("/kpi-trends", summary="KPI 趋势汇总（当前年度核心指标）")
async def get_kpi_trends(
    current_user=Depends(get_current_user),
    data_scope: OrgScopeFilter = Depends(get_org_scope),
    db: Session = Depends(get_db),
):
    """返回当年 KPI：村数/人口/人均收入/经费投入（分析页与成效大屏用）"""
    try:
        village_stats = _query_village_stats(db, data_scope)
        fund_stats = _query_fund_stats(db, data_scope)

        # 人均收入: 取 annual_income 最近可用年份列的平均值
        income = _avg_per_capita_income(db, data_scope)

        return success_response(
            data={
                "villages": village_stats.get("total_villages", 0),
                "population": village_stats.get("total_population", 0),
                "income": round(income, 2),
                # W27（W26-P0-2）：原公式 `funds_allocated + total_funds / 2` 是
                # **无业务定义的自造口径**（把两个不同集合相加再折半，既非"总额"也非
                # "已拨付"）。改为 CONTEXT.md 指标字典定义的「经费合计」= 全状态 SUM(amount)，
                # 与工作台 KPI / 汇报大屏同一数字来源。
                "investment": round(fund_stats.get("total_funds", 0), 2),
            },
            message="KPI 趋势已获取",
        )
    except Exception as e:
        logger.error("KPI 趋势查询失败: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="KPI 趋势查询失败，请稍后重试")


def _build_yearly_trends(db: Session, data_scope: OrgScopeFilter, years: int) -> dict:
    """构建最近 N 年的年度趋势数据（dashboard 端点与汇报大屏共用）。

    返回结构与 ``GET /dashboard/yearly-trends`` 的 ``data`` 完全一致：
    - ``years`` / ``villages`` / ``population`` / ``income``：分析页折线图；
    - ``trends``：``[{year, total_planned, total_actual, project_count, fund_count}]``，
      ``project_count`` 为真实项目数（按 ``start_date`` 年份，供大屏"年度对比"图），
      ``fund_count`` 为经费记录条数（兼容旧 ``project_count`` 语义的保底字段）。

    数据域口径：全量访问保持全局口径（与分析页历史行为一致）；非全量访问时
    村/人口/经费三类查询套数据范围过滤（此前为全局数据，口径泄漏）。
    """
    now_year = datetime.now().year
    year_list = list(range(now_year - years + 1, now_year + 1))

    # ── 一次性按年聚合（取代逐年循环，SQL 数量从 ~4N 降至 N+3）──
    if not data_scope.has_full_access():
        accessible_villages = db.query(SupportedVillage.id).filter(
            SupportedVillage.is_active == True  # noqa: E712
        )
        accessible_villages = data_scope.filter_by_org_ids(
            accessible_villages, SupportedVillage.organization_id,
            created_by_column=SupportedVillage.created_by,
        )

    # 帮扶村（按创建年份统计）。created_at 是 UTC 墙钟，先平移到本地日历
    # 再取年，否则 UTC+8 下元旦 00:00-08:00 的记录会被归到上一年。
    local_offset = timedelta(
        seconds=round((datetime.now() - utcnow_naive()).total_seconds())
    )
    local_shift = f"{int(local_offset.total_seconds())} seconds"
    village_year_col = func.strftime(
        "%Y", func.datetime(SupportedVillage.created_at, local_shift)
    )
    village_rows = db.query(
        village_year_col, func.count(SupportedVillage.id)
    ).filter(SupportedVillage.is_active == True)  # noqa: E712
    if not data_scope.has_full_access():
        village_rows = data_scope.filter_by_org_ids(
            village_rows, SupportedVillage.organization_id,
            created_by_column=SupportedVillage.created_by,
        )
    villages_by_year = {
        int(r[0]): int(r[1] or 0) for r in village_rows.group_by(village_year_col).all() if r[0]
    }
    villages_list = [villages_by_year.get(y, 0) for y in year_list]

    # 人口（按年度表；非全量访问限定可访问帮扶村的年报，全量访问保持全局口径）
    pop_rows = db.query(
        VillagePopulation.year,
        func.coalesce(func.sum(VillagePopulation.total_population), 0),
    )
    if not data_scope.has_full_access():
        pop_rows = pop_rows.filter(
            VillagePopulation.supported_village_id.in_(accessible_villages)
        )
    pop_by_year = {
        int(r[0]): int(r[1] or 0) for r in pop_rows.group_by(VillagePopulation.year).all()
    }
    population_list = [pop_by_year.get(y, 0) for y in year_list]

    # 人均收入（逐年取可用年份列，保持既有实现）
    income_list = [round(_avg_per_capita_income(db, data_scope, year=y), 2) for y in year_list]

    # 经费：计划投入/实际投入 + 记录条数（软删经费排除；year 为 None 的记录
    # 无法归属任一年度，直接跳过——旧实现 int(None) 会抛错使整条趋势降级为空）
    fund_rows = db.query(
        Fund.year,
        func.coalesce(func.sum(Fund.planned_amount), 0),
        func.coalesce(func.sum(Fund.allocated_amount), 0),
        func.count(Fund.id),
    ).filter(Fund.is_active == True)  # noqa: E712
    if not data_scope.has_full_access():
        # W18 P1-2：未关联村的经费同样按 Fund.organization_id 判域
        fund_scope_query = data_scope.filter_by_org_ids(
            db.query(Fund.id).filter(Fund.is_active == True),  # noqa: E712
            Fund.organization_id,
            created_by_column=Fund.created_by,
        )
        fund_rows = fund_rows.filter(
            or_(
                Fund.village_id.in_(accessible_villages),
                and_(Fund.village_id.is_(None), Fund.id.in_(fund_scope_query)),
            )
        )
    fund_by_year = {}
    for r in fund_rows.group_by(Fund.year).all():
        if r[0] is None:
            continue
        fund_by_year[int(r[0])] = {
            "planned": round(float(r[1] or 0), 2),
            "actual": round(float(r[2] or 0), 2),
            "count": int(r[3] or 0),
        }

    # 项目年度分布（按 start_date 年份；与项目总数统计同口径的范围过滤）
    project_year_col = func.strftime("%Y", Project.start_date)
    project_rows = db.query(
        project_year_col, func.count(Project.id)
    ).filter(
        Project.status != "cancelled",
        Project.is_active == True,  # noqa: E712
    )
    project_rows = _apply_project_scope(project_rows, data_scope)
    project_by_year = {
        int(r[0]): int(r[1] or 0) for r in project_rows.group_by(project_year_col).all() if r[0]
    }

    trends_list = []
    for y in year_list:
        f = fund_by_year.get(y)
        trends_list.append({
            "year": y,
            "total_planned": f["planned"] if f else 0.0,
            "total_actual": f["actual"] if f else 0.0,
            "project_count": project_by_year.get(y, 0),
            "fund_count": f["count"] if f else 0,
        })

    return {
        "years": year_list,
        "villages": villages_list,
        "population": population_list,
        "income": income_list,
        "trends": trends_list,
    }


@router.get("/yearly-trends", summary="年度趋势（村/人口/收入/经费投入，兼容分析页与大屏）")
async def get_yearly_trends(
    years: int = Query(5, ge=1, le=10),
    current_user=Depends(get_current_user),
    data_scope: OrgScopeFilter = Depends(get_org_scope),
    db: Session = Depends(get_db),
):
    """按最近 N 年返回年度趋势（聚合逻辑抽到 ``_build_yearly_trends``，供大屏复用）。"""
    try:
        return success_response(
            data=_build_yearly_trends(db, data_scope, years),
            message="年度趋势已获取",
        )
    except Exception as e:
        logger.error("年度趋势查询失败: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="年度趋势查询失败，请稍后重试")


def _avg_per_capita_income(db: Session, data_scope: OrgScopeFilter, year: Optional[int] = None) -> float:
    """人均纯收入（W27：委托 ``services.metrics_service`` 单一实现）。

    ## 口径变更（W26-P0-2）
    原实现读 ``annual_income`` 表的**年份列**（`per_capita_income_2020..2025`），
    而该表**只被读、从不被写**（全仓 0 处写入，dev 库 0 行），且年份列写死到 2025 ——
    工作台的人均收入因此恒为 0/陈旧，与其余 5 处读 ``village_income``（行式）的实现
    给出**两个不同数字**。

    现统一到 ``village_income``（行式，有真实数据、无需每年改模型）。
    """
    from app.services.metrics_service import accessible_village_ids_query, avg_per_capita_income

    try:
        village_q = accessible_village_ids_query(db, data_scope)
        return avg_per_capita_income(db, village_q, year=year)
    except Exception:
        logger.warning("人均纯收入查询失败，按 fail-closed 返回 0", exc_info=True)
        return 0.0


# ==================== 近期动态数据表 ====================
from app.core.transaction import safe_commit  # noqa: E402
from app.models.dashboard import (  # noqa: E402, F401
    DashboardActivity,
    HiddenDashboardActivity,
)


@router.get("/summary")
async def get_dashboard_summary(
    current_user=Depends(get_current_user),
    data_scope: OrgScopeFilter = Depends(get_org_scope),
    db: Session = Depends(get_db),
):
    """仪表盘汇总接口：一次请求返回统计 + 近期动态，减少 HTTP 往返"""
    user_id = getattr(current_user, "id", 0)
    cache_key = f"dashboard_summary:{user_id}"
    cached = _get_cached(cache_key)
    if cached is not None:
        return success_response(data=cached)

    try:
        village_stats = _query_village_stats(db, data_scope)
        fund_stats = _query_fund_stats(db, data_scope)
        project_stats = _query_project_approval_stats(db, data_scope, user_id=user_id)
        stats = {**village_stats, **fund_stats, **project_stats}
    except Exception as e:
        logger.error("仪表盘汇总统计失败: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="仪表盘汇总查询失败，请稍后重试")

    # 复用 recent-activities 逻辑（必须显式透传已解析的数据域：直接函数调用不会
    # 走 FastAPI 依赖注入，漏传会把 Depends 哨兵当成 OrgScopeFilter 使用）
    activities = await get_recent_activities(current_user=current_user, data_scope=data_scope, db=db)

    result = {"stats": stats, "recent_activities": activities.get("items", [])}
    _set_cached(cache_key, result, ttl=120)  # 2 分钟缓存
    return success_response(data=result)


def _fetch_hidden_activities() -> set:
    sess = _session_for_current_space()
    try:
        return {r[0] for r in sess.query(HiddenDashboardActivity.activity_id).all()}
    except Exception as e:
        logger.warning("获取隐藏动态列表失败: %s", e)
        return set()
    finally:
        sess.close()


def _format_activity_time(value) -> str:
    """UTC 库值 → 本地展示时间（动态 feed 与消息中心统一口径）。"""
    local = to_local(value)
    return local.strftime("%m-%d %H:%M") if local else ""


def _fetch_custom_activities() -> list:
    sess = _session_for_current_space()
    items = []
    try:
        for act in sess.query(DashboardActivity).order_by(DashboardActivity.created_at.desc()).limit(10).all():
            items.append({
                "id": f"custom_{act.id}", "type": act.type or "project",
                "action": act.action or "", "target": act.target or "",
                "user": act.user or "系统",
                "time": _format_activity_time(act.created_at),
                "_custom": True,
            })
    except Exception as e:
        logger.warning("获取自定义动态失败: %s", e)
    finally:
        sess.close()
    return items


def _fetch_project_activities(data_scope: OrgScopeFilter) -> list:
    """最近项目动态。

    数据域（R28 补漏）：本 feed 此前**无任何过滤**，任意登录用户都能读到
    其它组织的项目名与负责人（与 M9 ``/messages/recent-activities`` 同类）。
    现按与其它仪表盘端点一致的 ``OrgScopeFilter`` 口径过滤。
    """
    sess = _session_for_current_space()
    items = []
    try:
        query = data_scope.filter_by_org_ids(
            sess.query(Project).filter(Project.is_active == True),  # noqa: E712
            Project.organization_id,
            created_by_column=Project.created_by,
        )
        for p in query.order_by(Project.updated_at.desc()).limit(5).all():
            action = "更新了" if p.updated_at != p.created_at else "创建了"
            items.append({
                "id": f"project_{p.id}", "type": "project", "action": action,
                "target": p.name or "",
                "user": p.responsible_person or getattr(p, "leader", None) or "系统",
                "time": _format_activity_time(p.updated_at),
            })
    except Exception as e:
        logger.warning("获取项目动态失败: %s", e)
    finally:
        sess.close()
    return items


def _fetch_fund_activities(data_scope: OrgScopeFilter) -> list:
    """最近经费动态（数据域过滤口径同项目动态，R28 补漏）。"""
    sess = _session_for_current_space()
    items = []
    try:
        status_label_map = {"approved": "审批通过", "allocated": "已拨付", "pending": "待审批", "planned": "已规划"}
        fund_query = data_scope.filter_by_org_ids(
            sess.query(Fund).filter(Fund.is_active == True),  # noqa: E712
            Fund.organization_id,
            created_by_column=Fund.created_by,
        )
        for f in fund_query.order_by(Fund.updated_at.desc()).limit(5).all():
            items.append({
                "id": f"fund_{f.id}", "type": "fund",
                "action": status_label_map.get(f.status, "更新了"),
                "target": f.name or "",
                "user": getattr(f, "applicant", None) or "系统",
                "time": _format_activity_time(f.updated_at),
            })
    except Exception as e:
        logger.warning("获取经费动态失败: %s", e)
    finally:
        sess.close()
    return items


def _fetch_approval_activities(data_scope: OrgScopeFilter) -> list:
    """最近审批动态。

    数据域（R28 补漏）：``ApprovalTask`` 既无 ``organization_id`` 也无
    ``created_by``，无法复用按组织列的过滤；非全量访问者按「与我相关」
    （我提交 / 待我审批）收敛，避免普通用户看到跨组织审批标题与提交人。
    """
    sess = _session_for_current_space()
    items = []
    try:
        status_label_map = {"pending": "待审批", "approved": "已通过", "rejected": "已驳回", "withdrawn": "已撤回"}
        approval_query = sess.query(ApprovalTask).options(joinedload(ApprovalTask.submitter))
        if not data_scope.has_full_access():
            uid = data_scope.user_id
            if uid is None:
                approval_query = approval_query.filter(false())
            else:
                approval_query = approval_query.filter(
                    or_(
                        ApprovalTask.submitter_id == uid,
                        ApprovalTask.current_approver_id == uid,
                    )
                )
        for a in (
            approval_query
            .order_by(ApprovalTask.updated_at.desc())
            .limit(5).all()
        ):
            items.append({
                "id": f"approval_{a.id}", "type": "approval",
                "action": status_label_map.get(a.status or "", a.status or ""),
                "target": a.title or f"{a.entity_type}#{a.entity_id}",
                "user": (getattr(a.submitter, "username", None) if a.submitter else None) or "系统",
                "time": _format_activity_time(a.updated_at or a.created_at),
            }
            )
    except Exception as e:
        logger.warning("获取审批动态失败: %s", e)
    finally:
        sess.close()
    return items


@router.get("/recent-activities")
async def get_recent_activities(
    current_user=Depends(get_current_user),
    data_scope: OrgScopeFilter = Depends(get_org_scope),
    db: Session = Depends(get_db),
):
    """获取近期动态（覆盖项目、经费、审批多类事件 + 自定义动态）

    优化：5个独立查询并行执行，响应时间从 sum(5) 降至 max(单次)。

    数据域（R28 补漏）：项目/经费/审批三路 feed 此前**无过滤**——任意登录用户
    可读到跨组织项目名、负责人与审批标题（M9 同类缺陷）。现按与其它仪表盘端点
    一致的 ``get_org_scope`` 口径收敛。

    缓存：只有**全量访问者**（org-tree 模型下的管理员）读写共享缓存；普通用户
    按数据域现算——绝不能读共享缓存，否则会拿到管理员范围的全量动态。
    """
    cache_key = "dashboard_recent_activities"
    use_cache = data_scope.has_full_access()
    if use_cache:
        cached = _get_cached(cache_key)
        if cached is not None:
            return success_response(data=cached)

    hidden_ids, custom_items, project_items, fund_items, approval_items = await asyncio.gather(
        asyncio.to_thread(_fetch_hidden_activities),
        asyncio.to_thread(_fetch_custom_activities),
        asyncio.to_thread(_fetch_project_activities, data_scope),
        asyncio.to_thread(_fetch_fund_activities, data_scope),
        asyncio.to_thread(_fetch_approval_activities, data_scope),
    )

    items = custom_items + project_items + fund_items + approval_items

    if hidden_ids:
        items = [item for item in items if item["id"] not in hidden_ids]

    items.sort(key=lambda x: x.get("time", ""), reverse=True)
    result = {"items": items[:10]}
    if use_cache:
        _set_cached(cache_key, result, ttl=60)
    return success_response(data=result)


class ActivityCreate(BaseModel):
    """创建动态请求体"""

    type: str = "project"
    action: str
    target: str


class ActivityUpdate(BaseModel):
    """更新动态请求体"""

    type: Optional[str] = None
    action: Optional[str] = None
    target: Optional[str] = None


@router.post("/recent-activities")
async def create_activity(
    data: ActivityCreate,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """创建自定义动态"""
    try:
        activity = DashboardActivity(
            type=data.type,
            action=data.action,
            target=data.target,
            user=getattr(current_user, "name", None) or getattr(current_user, "username", None) or "系统",
        )
        db.add(activity)
        safe_commit(db)
        db.refresh(activity)
        # 清除缓存
        if _cache:
            try:
                _cache.delete(_scoped_cache_key("dashboard_recent_activities"))
            except Exception:
                logger.debug("清除仪表盘活动缓存失败")
        return success_response(data={
            "id": f"custom_{activity.id}",
            "type": activity.type,
            "action": activity.action,
            "target": activity.target,
            "user": activity.user,
            "time": _format_activity_time(activity.created_at),
        })
    except Exception as e:
        logger.error("创建自定义动态失败: %s", e, exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="创建动态失败，请稍后重试或联系管理员")


@router.put("/recent-activities/{activity_id}")
async def update_activity(
    activity_id: str,
    data: ActivityUpdate,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """更新自定义动态（仅本人或管理员）"""
    try:
        # 只能更新自定义动态
        if activity_id.startswith("custom_"):
            real_id = int(activity_id.replace("custom_", ""))
            activity = db.query(DashboardActivity).filter(DashboardActivity.id == real_id).first()
            if activity is None:
                raise HTTPException(status_code=404, detail="动态不存在")
            # 归属校验: 仅本人或管理员可修改
            actor = getattr(current_user, "username", "") or getattr(current_user, "name", "")
            owner = getattr(activity, "user", "")
            if owner != actor and not is_admin(current_user):
                raise HTTPException(status_code=403, detail="无权修改该动态")
            if data.type is not None:
                activity.type = data.type
            if data.action is not None:
                activity.action = data.action
            if data.target is not None:
                activity.target = data.target
            safe_commit(db)
            # 清除缓存
            if _cache:
                try:
                    _cache.delete(_scoped_cache_key("dashboard_recent_activities"))
                except Exception:
                    logger.debug("清除仪表盘活动缓存失败")
            return success_response(message="更新成功")
        return success_response(message="无法更新系统自动生成的动态")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("更新自定义动态失败: %s", e, exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="更新动态失败，请稍后重试或联系管理员")


@router.delete("/recent-activities/{activity_id}")
async def delete_activity(
    activity_id: str,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """删除动态（自定义动态物理删除，系统动态持久化隐藏）"""
    try:
        if activity_id.startswith("custom_"):
            # 自定义动态：物理删除（仅本人或管理员）
            real_id = int(activity_id.replace("custom_", ""))
            activity = db.query(DashboardActivity).filter(DashboardActivity.id == real_id).first()
            if activity:
                actor = getattr(current_user, "username", "") or getattr(current_user, "name", "")
                owner = getattr(activity, "user", "")
                if owner != actor and not is_admin(current_user):
                    raise HTTPException(status_code=403, detail="无权删除该动态")
                db.delete(activity)
                safe_commit(db)
        else:
            # 系统动态：写入隐藏表，确保刷新后不再出现
            existing = (
                db.query(HiddenDashboardActivity)
                .filter(HiddenDashboardActivity.activity_id == activity_id)
                .first()
            )
            if not existing:
                db.add(HiddenDashboardActivity(activity_id=activity_id))
                safe_commit(db)

        # 清除缓存
        if _cache:
            try:
                _cache.delete(_scoped_cache_key("dashboard_recent_activities"))
            except Exception:
                logger.debug("清除仪表盘活动缓存失败")
        return success_response(message="删除成功")
    except HTTPException:
        # 权限拒绝（403）等业务异常必须原样抛出，不能被下面的
        # except Exception 吞掉转 500，否则丢失权限拒绝语义（与 update_activity 对称）
        raise
    except Exception as e:
        logger.error("删除动态失败: %s", e, exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="删除动态失败，请稍后重试或联系管理员")
