"""
系统指标API
提供系统运行指标数据的查询和统计功能
用于帮扶管理信息系统的性能监控和数据分析
"""

import logging
import os
import platform
import sys
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from app.core.database import engine

from app.core.database import get_db
from app.core.response import success_response
from app.core.security import get_current_user
from app.core.config import settings
from app.api.v1.deps import require_action

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/metrics", tags=["系统指标"])


# ==================== Pydantic 模型 ====================

class SystemMetricsResponse(BaseModel):
    """系统指标综合响应"""
    timestamp: str
    uptime: dict
    resources: dict
    database: dict
    application: dict


class PerformanceMetric(BaseModel):
    """性能指标"""
    name: str
    value: float
    unit: str
    threshold: Optional[float] = None
    status: str = "normal"


# ==================== API 端点 ====================


@router.get("", summary="获取系统综合指标")
async def get_system_metrics(current_user=Depends(get_current_user)):
    """获取系统运行的综合指标数据

    包含系统资源使用、数据库状态、应用运行状况等多维度指标。
    """
    metrics = {}

    # 系统资源指标
    try:
        import psutil

        # cpu_percent(interval>0) 是阻塞采样，async 端点里必须卸载到线程池，
        # 否则每次调用冻结事件循环 0.5s，拖慢所有并发请求
        cpu = await run_in_threadpool(psutil.cpu_percent, interval=0.5)
        memory = psutil.virtual_memory()
        # 跨平台磁盘路径：Windows 取 SystemDrive，其它平台取文件系统根 "/"
        disk = psutil.disk_usage(os.environ.get("SystemDrive") or os.path.abspath(os.sep))

        metrics["resources"] = {
            "cpu_percent": cpu,
            "cpu_count": psutil.cpu_count(),
            "memory_percent": memory.percent,
            "memory_used_mb": round(memory.used / (1024 * 1024), 2),
            "memory_total_mb": round(memory.total / (1024 * 1024), 2),
            "disk_percent": disk.percent,
            "disk_used_gb": round(disk.used / (1024 ** 3), 2),
            "disk_total_gb": round(disk.total / (1024 ** 3), 2),
        }
    except ImportError:  # pragma: no cover - 可选依赖未安装时的功能降级分支
        metrics["resources"] = {
            "status": "unavailable",
            "message": "psutil 未安装，资源指标不可用",
        }
    except Exception:
        logger.error("获取资源指标失败", exc_info=True)
        metrics["resources"] = {
            "status": "error",
            "message": "获取资源指标失败，请查看日志",
        }

    # 系统运行时间
    try:
        boot_time = datetime.fromtimestamp(psutil.boot_time(), tz=timezone.utc)
        uptime = datetime.now(timezone.utc) - boot_time
        metrics["uptime"] = {
            "boot_time": boot_time.isoformat(),
            "uptime_seconds": int(uptime.total_seconds()),
            "uptime_display": str(uptime).split(".")[0],
        }
    except Exception as exc:  # noqa: BLE001 - 兜底但必须留痕
        logger.debug('指标采集：运行时长获取失败（降级为空）: %s', exc, exc_info=True)
        metrics["uptime"] = {}

    # Python进程信息
    try:
        process = psutil.Process()
        with process.oneshot():
            process_info = {
                "pid": process.pid,
                "cpu_percent": process.cpu_percent(),
                "memory_mb": round(process.memory_info().rss / (1024 * 1024), 2),
                "threads": process.num_threads(),
                "open_files": len(process.open_files()),
                "create_time": datetime.fromtimestamp(process.create_time(), tz=timezone.utc).isoformat(),
            }
        metrics["process"] = process_info
    except Exception as exc:  # noqa: BLE001 - 兜底但必须留痕
        logger.debug('指标采集：进程信息获取失败（降级为空）: %s', exc, exc_info=True)
        metrics["process"] = {}

    # 应用信息
    metrics["application"] = {
        "version": getattr(settings, "PROJECT_VERSION", "1.0.0"),
        "python_version": sys.version.split()[0],
        "platform": platform.platform(),
        "hostname": platform.node(),
    }

    # 业务事件计数（短期项 7，2026-11-01）：进程内累计，重启归零。
    # 覆盖数据包导入（成功/失败）、文件导出（按格式）、备份创建/恢复、权限包导入，
    # 让运维不必翻日志就能回答"这台机器今天导了几次、备份成功几次"。
    from app.core import business_metrics

    business = business_metrics.snapshot()
    metrics["business"] = business

    # 可观测性（长期项 3，2026-11-01）：慢请求/慢 SQL 摘要与 TOP5 和业务计数放在同一响应，
    # 前端监控面板一次拉取即可回答"最近哪些接口慢、导入失败了几次"。
    # 注意：这里只读进程内 deque，不查库、不抛业务异常，故不做 try 包裹。
    from app.middleware.slow_request_monitor import (
        get_route_stats,
        get_slow_api_records,
        get_slow_stats,
    )

    import_succeeded = business.get("data_package.import", 0)
    import_failed = business.get("data_package.import_failed", 0)
    import_total = import_succeeded + import_failed
    metrics["observability"] = {
        "slow": get_slow_stats(),
        "routes": get_route_stats(limit=10),
        "slow_api_top": [
            {
                "method": record.get("method"),
                "path": record.get("path"),
                "elapsed_ms": record.get("elapsed_ms"),
            }
            for record in get_slow_api_records(limit=5)
        ],
        # 导入失败率：进程内尚无导入时返回 None（前端显示 --，避免除零误导）
        "data_package_import_failure_rate": (
            round(import_failed / import_total, 4) if import_total else None
        ),
    }

    # 数据库指标
    try:
        pool = engine.pool
        metrics["database"] = {
            "status": "connected",
            "size": getattr(pool, 'size', lambda: 0)(),
            "checkedin": getattr(pool, 'checkedin', lambda: 0)(),
            "overflow": getattr(pool, 'overflow', lambda: 0)(),
            "connections_in_use": (
                getattr(pool, 'size', lambda: 0)() - getattr(pool, 'checkedin', lambda: 0)()
                if hasattr(pool, 'size') and hasattr(pool, 'checkedin') else 0
            ),
        }
    except Exception as exc:  # noqa: BLE001 - 兜底但必须留痕
        logger.debug('指标采集：数据库连接不可用（降级标记 unavailable）: %s', exc, exc_info=True)
        metrics["database"] = {"status": "unavailable", "message": "数据库监控不可用"}

    return {
        "success": True,
        "data": {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            **metrics,
        },
    }


@router.get("/performance", summary="获取性能指标列表")
async def get_performance_metrics(current_user=Depends(get_current_user)):
    """获取各关键性能指标的详细数据

    返回预定义的性能指标列表及其当前值和状态。
    """
    indicators = []

    try:
        import psutil

        # CPU指标（interval>0 为阻塞采样，async 端点卸载到线程池，避免冻结事件循环 0.3s）
        cpu_percent = await run_in_threadpool(psutil.cpu_percent, interval=0.3)
        indicators.append({
            "name": "CPU使用率",
            "key": "cpu_usage",
            "value": cpu_percent,
            "unit": "%",
            "threshold": 80,
            # 深审 #84：先判高阈值再判低阈值。原写法 critical 分支不可达
            # （>95 必然先命中 >80），超过 95% 只报 warning。
            "status": "critical" if cpu_percent > 95 else "warning" if cpu_percent > 80 else "normal",
        })

        # 内存指标
        memory = psutil.virtual_memory()
        indicators.append({
            "name": "内存使用率",
            "key": "memory_usage",
            "value": memory.percent,
            "unit": "%",
            "threshold": 85,
            "status": "critical" if memory.percent > 95 else "warning" if memory.percent > 85 else "normal",
        })

        # 磁盘指标（跨平台路径：Windows 取 SystemDrive，其它平台取文件系统根）
        disk = psutil.disk_usage(os.environ.get("SystemDrive") or os.path.abspath(os.sep))
        indicators.append({
            "name": "磁盘使用率",
            "key": "disk_usage",
            "value": disk.percent,
            "unit": "%",
            "threshold": 80,
            "status": "critical" if disk.percent > 95 else "warning" if disk.percent > 80 else "normal",
        })
    except ImportError:  # pragma: no cover - 可选依赖未安装时的功能降级分支
        pass

    return {
        "success": True,
        "data": {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "indicators": indicators,
            "summary": {
                "total": len(indicators),
                "normal": len([i for i in indicators if i["status"] == "normal"]),
                "warning": len([i for i in indicators if i["status"] == "warning"]),
                "critical": len([i for i in indicators if i["status"] == "critical"]),
            },
        },
    }


@router.get("/database", summary="获取数据库指标")
async def get_database_metrics(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """获取数据库相关的指标数据

    包含数据库大小、表数量、连接状态等关键指标。
    """

    metrics: Dict[str, Any] = {}

    # 数据库文件大小
    try:
        from app.utils.paths import get_database_path
        db_path = get_database_path()
        if db_path.exists():
            size_bytes = db_path.stat().st_size
            metrics["database_file_size_mb"] = round(size_bytes / (1024 * 1024), 2)
            # W1-T8：数据库绝对路径属于部署拓扑信息，不出站（回归见 test_system_gates_r27）
    except Exception as e:
        # 错误细节不出站：仅记录泛化文案，内部原因进日志
        logger.debug("读取数据库文件大小失败: %s", e, exc_info=True)
        metrics["database_file_error"] = "无法读取数据库文件信息"

    # 表数量统计
    try:
        from sqlalchemy import inspect, text

        inspector = inspect(db.get_bind())
        tables = inspector.get_table_names()
        # W1-T8：表名清单属于 schema 拓扑信息，不出站；仅返回数量聚合值
        metrics["table_count"] = len(tables)
    except Exception as e:
        logger.debug("读取表清单失败: %s", e, exc_info=True)
        metrics["table_count_error"] = "无法读取表清单"

    # 关键表行数统计（白名单防御：仅允许预定义的安全表名）
    try:
        # 白名单：仅允许查询这些预定义的安全表名，防止 SQL 注入
        _SAFE_TABLE_NAMES = frozenset(
            {"users", "organizations", "villages", "projects", "funds", "schools"}
        )
        key_tables = ["users", "organizations", "villages", "projects", "funds", "schools"]
        row_counts: Dict[str, Any] = {}
        for table in key_tables:
            if table not in _SAFE_TABLE_NAMES:  # pragma: no cover - 防御性分支，key_tables 恒在白名单内
                row_counts[table] = "N/A"
                continue
            try:
                result = db.execute(text(f"SELECT COUNT(*) FROM {table}"))  # nosec B608 — _SAFE_TABLE_NAMES 白名单
                row_counts[table] = result.scalar()
            except Exception as e:
                logger.debug("统计表 %s 行数失败: %s", table, e)
                row_counts[table] = "N/A"
        metrics["key_table_row_counts"] = row_counts
    except Exception as e:
        # 兜底路径本身不得再抛：日志系统异常（handler 故障/序列化失败）不应把
        # 只读指标端点打成 500（回归见 test_cov_final_system_metrics 的外层兜底用例）
        try:
            logger.debug("统计关键表行数失败: %s", e, exc_info=True)
        except Exception:  # pragma: no cover - 日志设施自身故障  # nosec:swallow - 日志设施自身故障兜底，此时已无法再记日志
            pass
        metrics["row_count_error"] = "无法统计关键表行数"

    return {
        "success": True,
        "data": {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "metrics": metrics,
        },
    }


@router.get("/history", summary="获取历史指标数据")
async def get_metrics_history(
    hours: int = Query(24, ge=1, le=720, description="查询时间范围（小时）"),
    metric_type: str = Query("all", description="指标类型: cpu/memory/disk/all"),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """获取指定时间范围内的历史监控指标数据"""
    try:
        from app.models.system_monitor import SystemMonitor

        since = datetime.now(timezone.utc) - timedelta(hours=hours)
        # 深审 #85：原实现 asc + limit(500) 取的是窗口内**最早**的 500 条，
        # 采样密集时最新数据全被丢弃。改为取最新 500 条后反转成正序返回。
        records = (
            db.query(SystemMonitor)
            .filter(SystemMonitor.created_at >= since)
            .order_by(SystemMonitor.created_at.desc())
            .limit(500)
            .all()
        )
        records.reverse()

        history = []
        for record in records:
            entry = {
                "timestamp": record.created_at.isoformat() if record.created_at else None,
                "host": record.host,
            }
            if metric_type in ("cpu", "all"):
                entry["cpu_usage"] = record.cpu_usage
            if metric_type in ("memory", "all"):
                entry["memory_usage"] = record.memory_usage
            if metric_type in ("disk", "all"):
                entry["disk_usage"] = record.disk_usage
            history.append(entry)

        return {
            "success": True,
            "data": {
                "metric_type": metric_type,
                "hours": hours,
                "record_count": len(history),
                "history": history,
            },
        }
    except Exception as e:
        # R27 复审：原实现 success=True + 回显 str(e) —— 面板把"查询失败"显示成
        # "0 条记录"（用户以为真的没有历史），同时把内部错误细节透出站。
        # 改为 success=False + 泛化文案（内部原因进日志）。
        logger.warning("历史指标查询失败: %s", e, exc_info=True)
        return {
            "success": False,
            "data": {
                "metric_type": metric_type,
                "hours": hours,
                "record_count": 0,
                "history": [],
                "message": "历史指标数据暂不可用，请稍后重试",
            },
        }


@router.get(
    "/guards",
    summary="获取权限守卫影子指标与紧急回退状态",
    dependencies=[Depends(require_action("system:read", module="system"))],
)
async def get_guard_metrics(current_user=Depends(get_current_user)):
    """权限守卫（写 / 动作 / 读）裁决计数与当前模式，附 401/403 状态计数。

    - 计数来自 ``app.core.guard_metrics``：只含用户/角色/单位/方法/路由/模块/
      是否本应拦截，**不含**密码、令牌或请求正文；
    - ``auth_status`` 取自指标中间件 ``by_method_status``（观察 enforce 上线后
      401/403 突增）。
    """
    from app.core import guard_metrics, perm_modes
    from app.core.permission_utils import require_admin
    from app.middleware.metrics_middleware import metrics_store

    require_admin(current_user, error_message="仅管理员可查看守卫指标")
    summary = metrics_store.get_summary()
    by_status = summary.get("by_method_status", {})
    return success_response(
        data={
            "guards": guard_metrics.snapshot(),
            "modes": {
                "grant": perm_modes.grant_mode(),
                "action": perm_modes.action_mode(),
                "read": perm_modes.read_mode(),
                "emergency_disabled": perm_modes.emergency_disabled(),
            },
            "auth_status": {
                "401": sum(v for k, v in by_status.items() if k.endswith("_401")),
                "403": sum(v for k, v in by_status.items() if k.endswith("_403")),
            },
        }
    )
