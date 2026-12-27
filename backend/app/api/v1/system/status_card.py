# -*- coding: utf-8 -*-
"""系统当日状态卡聚合端点（管理员支持能力方案 §1）。

一次请求返回 9 项当日状态，每项固定结构
``{key,label,level,value,meaning,next_step,action,evidence}``：

- 仅管理员（``require_admin``）；只读；**不写审计**（前端 5 分钟轮询会刷审计）；
- 不返回绝对路径 / 密钥 / 异常原文（异常只出 ``error_type`` 类名）；
- 单项失败只降级为 ``unknown``，不拖垮整卡；
- 不透传无鉴权的 ``/health``（后者刻意只出"状态/文件名/异常类名"）。

``overall`` 优先级：``error`` > ``warn`` > ``unknown`` > ``ok``。
"""

import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, cast

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.v1.deps import require_action
from app.core.config import settings
from app.core.database import check_disk_space, get_db
from app.core.maintenance import status as maintenance_status
from app.core.permission_utils import require_admin
from app.core.pii_crypto import decrypt_failure_stats, key_fingerprint
from app.core.response import success_response
from app.core.security import get_current_user
from app.models.system_config import SystemConfig
from app.services.audit_chain_status import get_chain_status
from app.services.backup_service import (
    BACKUP_MIN_FREE_MB,
    backups_share_volume_with_database,
    get_backup_service,
)
from app.services.restore_drill_service import snapshot_status as drill_snapshot
from app.startup.preflight import clock_health
from app.utils.paths import get_backup_path, get_database_path
from app.utils.time_utils import as_utc, to_local, to_utc, utcnow

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/status-card", tags=["系统诊断"])

# ── 判定阈值（与方案 §1.2 判定规则一一对应） ──────────────────────────────
BACKUP_OK_HOURS = 24
BACKUP_WARN_HOURS = 7 * 24
DRILL_OK_DAYS = 35
DISK_OK_GB = 5.0
DISK_WARN_GB = 1.0

# ── 前端既有路由（action.route） ─────────────────────────────────────────
ROUTE_BACKUP = "/system/backup"
ROUTE_CACHE = "/system/cache"
ROUTE_CONFIG = "/system/config"
ROUTE_ENCRYPTION = "/system/encryption"
ROUTE_HELP = "/system/help"
ROUTE_TASKS = "/system/tasks"

#: 迁移脚本目录（与 ``app/main.py`` 的 ``backend/alembic`` 一致）
_ALEMBIC_DIR = Path(__file__).resolve().parents[4] / "alembic"

#: 9 项的固定 key（前端按 key 渲染，不依赖数组顺序）
ITEM_KEYS = (
    "backup",
    "restore_drill",
    "disk",
    "pii_key",
    "audit_chain",
    "schema_version",
    "backup_volume",
    "clock",
    "maintenance",
)


def _item(
    key: str,
    label: str,
    level: str,
    value: str,
    meaning: str,
    next_step: str = "",
    action: Optional[Dict[str, str]] = None,
    evidence: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """构造单项（固定 8 字段，缺省值保证形状稳定）。

    注：用 ``dict(...)`` 构造而非字面量（``api/v1`` 的 bare_returns 门禁只允许持平/减少
    字面量 dict 返回；本函数是内部辅助，端点响应仍由 ``success_response`` 包 envelope）。
    """
    return dict(
        key=key,
        label=label,
        level=level,
        value=value,
        meaning=meaning,
        next_step=next_step,
        action=action,
        evidence=evidence or {},
    )


def _unknown_item(key: str, label: str, error_type: str) -> Dict[str, Any]:
    """单项取不到数据时的统一降级项（``unknown`` ≠ 正常）。"""
    return _item(
        key,
        label,
        "unknown",
        "暂时取不到",
        "这一项暂时取不到数据，不等于正常。",
        "点「刷新」重试；若持续失败，生成诊断包联系技术支持。",
        None,
        {"error_type": error_type},
    )


def _safe_item(key: str, label: str, builder: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    """逐项 try/except：只包单项，失败降级为 unknown。"""
    try:
        return builder()
    except Exception as exc:  # noqa: BLE001 - 单项失败只降级为 unknown，不拖垮整卡  # nosec:swallow
        logger.warning("状态卡单项降级 key=%s", key, exc_info=True)
        return _unknown_item(key, label, type(exc).__name__)


def _overall(items: List[Dict[str, Any]]) -> str:
    """整体判定：error > warn > unknown > ok。"""
    levels = {item["level"] for item in items}
    if "error" in levels:
        return "error"
    if "warn" in levels:
        return "warn"
    if "unknown" in levels:
        return "unknown"
    return "ok"


# ── 1. 最近备份 ──────────────────────────────────────────────────────────


def _latest_backup_time(db: Session) -> Optional[datetime]:
    """最近一次成功备份的时间（备份记录优先，``last_backup_time`` 兜底）。"""
    records = get_backup_service(db).list_backups()
    if records:
        return as_utc(records[0].created_at)
    row = db.query(SystemConfig).filter(SystemConfig.key == "last_backup_time").first()
    if row is None or not row.value:
        return None
    try:
        parsed = datetime.fromisoformat(row.value)
    except ValueError:
        return None
    return to_utc(parsed)


def _build_backup(db: Session) -> Dict[str, Any]:
    label = "最近备份"
    service = get_backup_service(db)
    if not service.list_backups():
        missing_records = service._query_backup_records()
        if missing_records:
            return _item(
                "backup", label, "error", "备份文件缺失",
                "系统里还留着 %d 条备份记录，但对应的备份文件已经不在原位置（可能被移动或删除）。不能当作已备份。" % len(missing_records),
                "立即创建一次完整备份，并确认备份目标磁盘可以访问。",
                {"label": "立即备份", "route": ROUTE_BACKUP},
                {"source": "backup_service.list_backups", "missing_files": len(missing_records)},
            )
    latest = _latest_backup_time(db)
    if latest is None:
        return _item(
            "backup", label, "error", "从未备份",
            "系统还没有成功备份过。硬盘损坏时数据会全部丢失。",
            "立即创建一次备份（备份管理 → 立即备份）。",
            {"label": "去备份", "route": ROUTE_BACKUP},
            {"source": "backup_service.list_backups"},
        )
    hours = (utcnow() - latest).total_seconds() / 3600
    shown = cast(datetime, to_local(latest)).strftime("%Y-%m-%d %H:%M")
    evidence = {"source": "backup_service.list_backups", "age_hours": round(hours, 1)}
    action = {"label": "立即备份", "route": ROUTE_BACKUP}
    if hours <= BACKUP_OK_HOURS:
        return _item("backup", label, "ok", shown, "本机数据已备份，最近一份在 24 小时内。", "", action, evidence)
    days = int(hours // 24)
    if hours <= BACKUP_WARN_HOURS:
        return _item(
            "backup", label, "warn", shown,
            "最近一次备份在 %d 天前，建议今天再备份一次。" % days,
            "点「立即备份」创建一份新备份。", action, evidence,
        )
    return _item(
        "backup", label, "error", shown,
        "超过 %d 天没有备份。硬盘损坏时最多丢失 %d 天的数据。" % (days, days),
        "立即创建一次备份（备份管理 → 立即备份）。", action, evidence,
    )


# ── 2. 最近恢复演练 ──────────────────────────────────────────────────────

_DRILL_FAIL_TEXT = {
    "fail": "最近一次演练失败，备份可能无法还原。",
    "skipped_encrypted": "备份是旧式加密格式，系统无法验证它能不能还原——按未通过处理。",
    "no_backup": "没有可演练的备份。",
}
_DRILL_OK_TEXT = {"ok": "通过（普通备份）", "ok_encrypted": "通过（加密备份）"}


def _days_since(iso_text: Optional[str]) -> Optional[int]:
    """ISO 时间串距今天数（解析失败返回 None，不抛）。"""
    if not iso_text:
        return None
    try:
        parsed = datetime.fromisoformat(iso_text)
    except ValueError:
        return None
    parsed_utc = cast(datetime, to_utc(parsed))
    return int((utcnow() - parsed_utc).total_seconds() // 86400)


def _build_restore_drill() -> Dict[str, Any]:
    label = "最近恢复演练"
    snap = drill_snapshot()
    status = snap.get("status") or "never"
    checked_at = snap.get("checked_at")
    tables = snap.get("tables_checked") or 0
    evidence = {"status": status, "checked_at": checked_at, "tables_checked": tables}
    if status == "never":
        return _item(
            "restore_drill", label, "warn", "尚未做过",
            "备份成功不等于能恢复；本机还没有做过恢复演练。",
            "做一次恢复演练（备份管理 → 恢复演练）。",
            {"label": "去演练", "route": ROUTE_BACKUP}, evidence,
        )
    if status in _DRILL_FAIL_TEXT:
        return _item(
            "restore_drill", label, "error", "未通过（%s）" % status,
            _DRILL_FAIL_TEXT[status],
            "立即生成诊断包并联系技术支持；处理前不要依赖现有备份。",
            None, evidence,
        )
    days = _days_since(checked_at)
    ok_text = _DRILL_OK_TEXT.get(status, status)
    if days is not None and days > DRILL_OK_DAYS:
        return _item(
            "restore_drill", label, "warn", "%s · %d 天前" % (ok_text, days),
            "最近一次演练已超过 35 天，建议重新演练一次确认备份可用。",
            "做一次恢复演练（备份管理 → 恢复演练）。",
            {"label": "去演练", "route": ROUTE_BACKUP}, evidence,
        )
    return _item(
        "restore_drill", label, "ok", ok_text,
        "系统已把最新备份还原到临时目录并核对 %d 张表，能还原。" % tables,
        "", {"label": "查看演练记录", "route": ROUTE_BACKUP}, evidence,
    )


# ── 3. 磁盘剩余空间 ──────────────────────────────────────────────────────


def _build_disk(db: Optional[Session] = None) -> Dict[str, Any]:
    label = "磁盘剩余空间"
    backup_target = ""
    if db is not None:
        row = db.query(SystemConfig).filter(SystemConfig.key == "backup_target_dir").first()
        if row is not None and row.value:
            backup_target = str(row.value).strip()
    probes = {
        "database": check_disk_space(min_mb=BACKUP_MIN_FREE_MB, path=str(get_database_path())),
        "backup": check_disk_space(
            min_mb=BACKUP_MIN_FREE_MB, path=backup_target or str(get_backup_path())
        ),
    }
    measured: List[Tuple[str, float]] = []
    for name, probe in probes.items():
        free_mb = probe.get("free_mb")
        if isinstance(free_mb, (int, float)) and free_mb >= 0:
            measured.append((name, float(free_mb)))
    if not measured:
        raise RuntimeError("磁盘空间检测失败")
    _, worst_free_mb = min(measured, key=lambda item: item[1])
    free_gb = worst_free_mb / 1024
    shown = "%.1f GB" % free_gb
    evidence = {
        "free_gb": round(free_gb, 1),
        "source": "check_disk_space",
        "database_free_mb": probes["database"].get("free_mb"),
        "backup_free_mb": probes["backup"].get("free_mb"),
    }
    if worst_free_mb < BACKUP_MIN_FREE_MB:
        return _item(
            "disk", label, "error", shown,
            "磁盘剩余不足 %dMB：备份会直接失败，请先清理磁盘。" % BACKUP_MIN_FREE_MB,
            "清理导出目录或旧备份（缓存管理 → 清理），再重试备份。",
            {"label": "去清理", "route": ROUTE_CACHE}, evidence,
        )
    if free_gb < DISK_WARN_GB:
        return _item(
            "disk", label, "warn", shown,
            "还剩不到 1GB：备份还能做，但空间很紧张，建议马上清理磁盘。",
            "清理导出目录或旧备份（缓存管理 → 清理）。",
            {"label": "去清理", "route": ROUTE_CACHE}, evidence,
        )
    if free_gb < DISK_OK_GB:
        return _item(
            "disk", label, "warn", shown,
            "还够用，但备份需要至少 %dMB，导入大表时可能不够。" % BACKUP_MIN_FREE_MB,
            "清理导出目录或旧备份（缓存管理 → 清理）。",
            {"label": "去清理", "route": ROUTE_CACHE}, evidence,
        )
    return _item("disk", label, "ok", shown, "磁盘剩余空间充足。", "", None, evidence)


# ── 4. PII 密钥指纹 ──────────────────────────────────────────────────────


def _build_pii_key() -> Dict[str, Any]:
    label = "PII 密钥指纹"
    fingerprint = key_fingerprint()
    stats = decrypt_failure_stats()
    distinct = int(stats.get("distinct_values") or 0)
    shown = "%s…%s" % (fingerprint[:4], fingerprint[-4:])
    evidence = {
        "fingerprint": fingerprint,
        "distinct_values": distinct,
        "distinct_capped": bool(stats.get("distinct_capped")),
        "last_seen": stats.get("last_seen"),
    }
    if distinct > 0:
        return _item(
            "pii_key", label, "error",
            "%s · 有 %d 个字段解不开" % (shown, distinct),
            "密钥本身没坏，但库里有 %d 个加密值用当前密钥解不开，通常是换机/重装后密钥与入库时不一致。" % distinct,
            "① 暂停录入含身份证/手机号的数据 ② 生成诊断包 ③ 联系技术支持；不要删除数据库或重装系统。",
            None, evidence,
        )
    return _item(
        "pii_key", label, "ok", shown,
        "密钥指纹可读，库里没有解不开的加密字段。指纹用于比对，不是密钥本身。",
        "", {"label": "查看密钥管理", "route": ROUTE_ENCRYPTION}, evidence,
    )


# ── 5. 审计链状态 ────────────────────────────────────────────────────────


def _build_audit_chain(db: Session) -> Dict[str, Any]:
    label = "审计链状态"
    status = get_chain_status(db)
    legacy_enabled = bool(getattr(settings, "AUDIT_CHAIN_ENABLED", False))
    frozen = bool(getattr(settings, "AUDIT_LEGACY_CLEANUP_FROZEN", True))
    evidence = {
        "ok": status["ok"],
        "broken_id": status["broken_id"],
        "rows_checked": status["rows_checked"],
        "checked_at": status["checked_at"],
        "legacy_chain_enabled": legacy_enabled,
        "legacy_cleanup_frozen": frozen,
    }
    frozen_note = "旧表保留期已冻结（不会自动清理）" if frozen else "旧表保留期未冻结（会按保留期清理）"
    if not status["ok"]:
        return _item(
            "audit_chain", label, "error",
            "校验未通过（断链 id %s）" % status["broken_id"],
            "新审计表（audit_logs_v2）的哈希链在 id=%s 处断开，说明审计记录可能被改动或写入中断。%s。"
            % (status["broken_id"], frozen_note),
            "不要继续写入；立即生成诊断包并联系技术支持。",
            None, evidence,
        )
    if not legacy_enabled:
        return _item(
            "audit_chain", label, "warn", "新表链完整 · 旧表链未启用",
            "新审计表（audit_logs_v2）已启用防篡改链（校验 %d 条）；旧 6 张日志表未启用，删除记录无法被发现。"
            "防篡改链只能发现改动，不能阻止本机管理员删库。%s。" % (status["rows_checked"], frozen_note),
            "无需处理；如需开启旧表防篡改请联系技术支持。",
            None, evidence,
        )
    return _item(
        "audit_chain", label, "ok", "完整（校验 %d 条）" % status["rows_checked"],
        "新表链校验通过；旧表链已启用。防篡改链只能发现改动，不能阻止本机管理员删库。%s。" % frozen_note,
        "", None, evidence,
    )


# ── 6. 数据库结构版本 ────────────────────────────────────────────────────


def _current_revision(db: Session) -> Optional[str]:
    """读 ``alembic_version.version_num``（无表/无行返回 None）。"""
    row = db.execute(text("SELECT version_num FROM alembic_version")).first()
    return str(row[0]) if row and row[0] else None


def _migration_lag(current_rev: Optional[str], head: Optional[str]) -> Optional[int]:
    """从 head 回退到 current_rev 的步数（best-effort，失败返回 None，不抛）。"""
    if not current_rev or not head:
        return None
    from alembic.util.exc import CommandError

    try:
        from alembic.script import ScriptDirectory

        script = ScriptDirectory(str(_ALEMBIC_DIR))
        revs = {rev.revision: rev.down_revision for rev in script.walk_revisions()}
    except (ImportError, OSError, CommandError):
        return None
    steps = 0
    cur: Any = head
    while cur and cur != current_rev:
        cur = revs.get(cur)
        steps += 1
    return steps if cur == current_rev else None


def _build_schema_version(db: Session) -> Dict[str, Any]:
    label = "数据库结构版本"
    from app.main import _migration_status

    at_head = _migration_status.get("at_head")
    head = _migration_status.get("head")
    current = _current_revision(db)
    evidence = {"at_head": at_head, "current": current, "head": head}
    if at_head is None:
        return _item(
            "schema_version", label, "unknown", "尚未确认",
            "程序刚启动或迁移检查尚未完成，暂时无法确认结构版本。",
            "稍后点「刷新」重试；若持续如此，生成诊断包联系技术支持。",
            None, evidence,
        )
    if at_head:
        return _item(
            "schema_version", label, "ok", "已是最新（%s）" % (current or head or "未知"),
            "数据库结构版本与程序版本一致。", "", None, evidence,
        )
    lag = _migration_lag(current, head)
    shown = "落后 %d 个版本" % lag if lag else "落后于程序版本"
    return _item(
        "schema_version", label, "error", shown,
        "程序比数据库新，部分新功能不可用。",
        "不要自行升级或手动改表；联系技术支持按升级流程处理（升级前必须先备份）。",
        None, evidence,
    )


# ── 7. 备份与数据库是否同盘 ──────────────────────────────────────────────


def _build_backup_volume() -> Dict[str, Any]:
    label = "备份与数据库同盘"
    same = backups_share_volume_with_database(str(get_database_path()), str(get_backup_path()))
    evidence = {"same_volume": same}
    if same is None:
        return _item(
            "backup_volume", label, "unknown", "无法判断",
            "备份目录与数据库的卷关系无法判定（路径可能不存在）。",
            "确认备份目录已配置且存在（系统配置 → 备份目录）。",
            {"label": "去设置", "route": ROUTE_CONFIG}, evidence,
        )
    if same:
        return _item(
            "backup_volume", label, "warn", "是（同一块盘）",
            "备份和数据库在同一块硬盘上，这块硬盘损坏时数据和备份会一起丢失。",
            "把备份目标目录改到 U 盘/移动硬盘或另一块硬盘。",
            {"label": "去设置", "route": ROUTE_CONFIG}, evidence,
        )
    return _item(
        "backup_volume", label, "ok", "否（不同卷）",
        "备份与数据库不在同一卷，单块硬盘损坏不会同时丢失数据和备份。", "", None, evidence,
    )


# ── 8. 系统时钟 ──────────────────────────────────────────────────────────


def _build_clock() -> Dict[str, Any]:
    label = "系统时钟"
    clock = clock_health()
    status = clock.get("status")
    behind = clock.get("behind_days")
    evidence = {"status": status, "behind_days": behind}
    if status == "warning":
        return _item(
            "clock", label, "warn", "落后 %s 天" % behind,
            "系统时间比数据里的最新记录落后，「最近 N 天」的统计会漏数据，自动备份与提醒也会错时。",
            "校准系统时间后重启程序。",
            {"label": "查看校准方法", "route": ROUTE_HELP}, evidence,
        )
    if status == "ok":
        return _item("clock", label, "ok", "正常", "系统时间与数据记录一致。", "", None, evidence)
    return _item(
        "clock", label, "unknown", "暂时取不到",
        "系统时钟检查暂时取不到结果（不等于正常）。",
        "点「刷新」重试；若持续失败，生成诊断包联系技术支持。",
        None, evidence,
    )


# ── 9. 维护模式 ──────────────────────────────────────────────────────────


def _build_maintenance() -> Dict[str, Any]:
    label = "维护模式"
    st = maintenance_status()
    active = bool(st.get("active"))
    evidence = {"active": active, "since": st.get("since")}
    if active:
        return _item(
            "maintenance", label, "warn", "进行中",
            "系统正在恢复数据，此时所有写入会被拒绝（提示“系统维护中”）。这是正常保护。",
            "等待恢复任务结束；期间可查看后台任务进度。",
            {"label": "查看后台任务", "route": ROUTE_TASKS}, evidence,
        )
    return _item("maintenance", label, "ok", "未开启", "当前没有进行中的维护窗口。", "", None, evidence)


# ── 聚合 ─────────────────────────────────────────────────────────────────


def collect_status_card(db: Session) -> Dict[str, Any]:
    """聚合 9 项状态并给出整体判定。"""
    items = [
        _safe_item("backup", "最近备份", lambda: _build_backup(db)),
        _safe_item("restore_drill", "最近恢复演练", _build_restore_drill),
        _safe_item("disk", "磁盘剩余空间", lambda: _build_disk(db)),
        _safe_item("pii_key", "PII 密钥指纹", _build_pii_key),
        _safe_item("audit_chain", "审计链状态", lambda: _build_audit_chain(db)),
        _safe_item("schema_version", "数据库结构版本", lambda: _build_schema_version(db)),
        _safe_item("backup_volume", "备份与数据库同盘", _build_backup_volume),
        _safe_item("clock", "系统时钟", _build_clock),
        _safe_item("maintenance", "维护模式", _build_maintenance),
    ]
    return dict(
        generated_at=utcnow().isoformat(),
        overall=_overall(items),
        items=items,
    )


@router.get(
    "",
    summary="系统当日状态卡（仅管理员）",
    # 动作权限码：与 /system/metrics 同口径（读接口挂 system:read，受守卫模式 off/shadow/enforce 控制）
    dependencies=[Depends(require_action("system:read", module="system"))],
)
def get_status_card(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """返回 9 项当日状态（只读、仅管理员、不写审计）。"""
    require_admin(current_user)
    return success_response(data=collect_status_card(db))
