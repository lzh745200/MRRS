"""备份恢复演练服务（架构评估 C1 · 2026-09-12）。

背景（架构评估 C1【P0】）：备份文件的"创建时校验"（``_verify_backup_recovery``：
zip CRC + SQLite integrity_check）只证明**文件完好**，从未验证过**真能还原**。
数据库文件损坏时才发现备份不可用，是单机系统最高等级的数据风险。

本模块提供**月度自动恢复演练**：

1. 选取最新备份包（``backup_*.zip``）；
2. 把包内 ``data/rural_revitalization.db`` 还原到临时目录（真实 unzip 落盘）；
3. 对还原库执行 ``PRAGMA integrity_check`` + 核心表存在性/行数抽查；
4. 结果写入 :data:`RESTORE_DRILL_STATUS`（供 ``/health`` 暴露）并持久化到
   SystemConfig（``last_restore_drill_time`` / ``last_restore_drill_result``），
   重启后 /health 仍有上次演练结论。

设计约束：
- **只读演练**：还原到系统临时目录，绝不触碰生产数据库文件；
- 失败不抛出到调度器（演练失败本身是重要信号，记录状态 + 通知管理员，
  但不能因演练失败打断其他定时任务）；
- 加密备份使用运行时密钥 ``BACKUP_ENCRYPTION_KEY`` 解密到临时目录后做
  ``integrity_check`` + 外键检查 + 全表行数核对，通过记 ``ok_encrypted``；
  取不到密钥/口令错误/解密失败一律 ``fail``，旧式成员加密包记
  ``skipped_encrypted``（视为未通过，调度器会告警）。
"""

import json
import logging
import os
import shutil
import sqlite3
import tempfile
import threading
import zipfile
from datetime import datetime
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# /health 暴露的演练状态（无认证端点：只出文件名与状态，不出绝对路径/异常原文）
RESTORE_DRILL_STATUS: Dict[str, Any] = {
    "status": "never",      # never | ok | ok_encrypted | fail | skipped_encrypted | no_backup
    "checked_at": None,     # ISO 时间
    "backup_file": None,    # 备份文件名（不含路径）
    "error_type": None,     # 失败时的异常类名（原文进日志）
    "tables_checked": 0,    # 抽查的核心表数量
}

# R12-3：状态字典由演练线程逐字段写、由 /health 请求线程逐字段读。
# 无锁时两次读之间可插入一次写入，产出"新 status + 旧 checked_at"这类
# **撕裂快照**（把上次的 ok 结论挂到本次 fail 上，或反之）——运维据此判断
# 备份可用性，读错即误导。读写一律经 _status_lock；读侧用 snapshot_status()。
_status_lock = threading.RLock()


def snapshot_status() -> Dict[str, Any]:
    """返回演练状态的一致性快照（唯一读入口，避免撕裂读）。"""
    with _status_lock:
        return dict(RESTORE_DRILL_STATUS)


# 核心表抽查清单：存在即计数（行数只进日志/持久化明细，不进 /health）
_DRILL_SAMPLE_TABLES = ("users", "supported_villages", "projects", "funds", "schools")

# 备份包内的数据库成员名（与 backup_service._write_backup_zip 一致）
_DB_MEMBER = "data/rural_revitalization.db"

# SystemConfig 键
_CFG_LAST_TIME = "last_restore_drill_time"
_CFG_LAST_RESULT = "last_restore_drill_result"


def _latest_backup_file(backup_dir: str) -> Optional[str]:
    """返回目录中最新的 backup_*.zip 文件路径（无则 None）。"""
    if not backup_dir or not os.path.isdir(backup_dir):
        return None
    candidates = [
        os.path.join(backup_dir, f)
        for f in os.listdir(backup_dir)
        if f.startswith("backup_") and f.endswith(".zip")
    ]
    if not candidates:
        return None
    return max(candidates, key=os.path.getmtime)


def _update_status(status: str, backup_file: Optional[str], error_type: Optional[str],
                   tables_checked: int) -> None:
    with _status_lock:
        RESTORE_DRILL_STATUS.update({
            "status": status,
            "checked_at": datetime.now().isoformat(),
            "backup_file": os.path.basename(backup_file) if backup_file else None,
            "error_type": error_type,
            "tables_checked": tables_checked,
        })


def _persist_result() -> None:
    """演练结果持久化到 SystemConfig（失败仅告警，不影响演练结论）。"""
    try:
        from app.services.system_config_service import set_config

        snapshot = snapshot_status()
        set_config(_CFG_LAST_TIME, snapshot["checked_at"] or "", "最近恢复演练时间")
        set_config(
            _CFG_LAST_RESULT,
            json.dumps(snapshot, ensure_ascii=False),
            "最近恢复演练结果（/health 同口径）",
        )
    except Exception as e:  # pragma: no cover — 持久化失败不掩盖演练结论
        logger.warning("恢复演练结果持久化失败: %s", e)


def _load_persisted_status() -> None:
    """启动时从 SystemConfig 回填上次演练结论（/health 重启后仍有数据）。"""
    try:
        from app.core.database import SessionLocal
        from app.services.system_config_service import get_config

        db = SessionLocal()
        try:
            raw = get_config(_CFG_LAST_RESULT, "")
        finally:
            db.close()
        if not raw:
            return
        data = json.loads(raw)
        with _status_lock:
            for key in ("status", "checked_at", "backup_file", "error_type", "tables_checked"):
                if key in data:
                    RESTORE_DRILL_STATUS[key] = data[key]
    except Exception as e:
        logger.warning("恢复演练历史状态回填失败: %s", e)


def _verify_restored_db(db_path: str) -> Dict[str, Any]:
    """对还原库执行 integrity_check + foreign_key_check + 全表行数/摘要清单计算。"""
    conn = sqlite3.connect(db_path)
    try:
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise sqlite3.DatabaseError(f"integrity_check: {result}")
        fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_violations:
            raise sqlite3.DatabaseError(f"foreign_key_check: {len(fk_violations)} violations")
    finally:
        conn.close()
    from app.core.data_manifest import compute_db_manifest

    manifest = compute_db_manifest(db_path)
    for table in sorted(manifest["tables"]):
        if table in _DRILL_SAMPLE_TABLES:
            logger.info("恢复演练抽查: %s → %d 行", table, manifest["tables"][table]["rows"])
    return {
        "tables_checked": len(manifest["tables"]),
        "total_rows": manifest["total_rows"],
        "manifest": manifest,
    }


def _verify_manifest(zf, actual_db_manifest: Dict[str, Any], manifest: Dict[str, Any]) -> None:
    """按 backup_info.data_manifest 核对还原库逐表摘要与 uploads 清单；不一致抛异常。"""
    from app.core.data_manifest import (
        compare_db_manifests,
        compare_uploads_manifests,
        uploads_manifest_from_zip,
    )

    failures = []
    expected_db = manifest.get("db")
    if expected_db:
        failures.extend(compare_db_manifests(expected_db, actual_db_manifest))
    expected_uploads = manifest.get("uploads")
    if expected_uploads is not None:
        failures.extend(compare_uploads_manifests(expected_uploads, uploads_manifest_from_zip(zf)))
    if failures:
        raise sqlite3.DatabaseError("数据清单对账失败: " + "; ".join(failures[:3]))


def _resolve_drill_backup_dir(backup_dir: Optional[str]) -> str:
    """解析演练用备份目录：显式参数 → 配置 backup_target_dir → 默认备份目录。"""
    if backup_dir is not None:
        return backup_dir
    # 与 auto_backup_job 同口径：优先使用配置的外部备份目标目录
    try:
        from app.services.system_config_service import get_config

        configured = (get_config("backup_target_dir", "") or "").strip()
    except Exception as exc:  # noqa: BLE001 - 兜底但必须留痕
        logger.warning('run_restore_drill 兜底失败（已降级）: %s', exc, exc_info=True)
        configured = ""
    if configured and os.path.isdir(configured):
        return configured
    from app.utils.paths import get_backup_path

    return str(get_backup_path())


def run_restore_drill(db=None, backup_dir: Optional[str] = None) -> Dict[str, Any]:
    """执行一次恢复演练，返回状态字典（同时更新 /health 暴露的模块状态）。

    Args:
        db: 可选 Session（未用时忽略，保留参数以便与调度上下文一致）。
        backup_dir: 备份目录；缺省用 BackupService 的默认目录（含配置的目标目录）。

    Returns:
        :data:`RESTORE_DRILL_STATUS` 的快照（含本次演练结论）。
    """
    backup_dir = _resolve_drill_backup_dir(backup_dir)

    backup_file = _latest_backup_file(backup_dir)
    if not backup_file:
        logger.warning("恢复演练跳过：备份目录中无 backup_*.zip（%s）", backup_dir)
        _update_status("no_backup", None, None, 0)
        _persist_result()
        return snapshot_status()

    drill_dir = tempfile.mkdtemp(prefix="restore_drill_")
    decrypted_path = None
    try:
        from app.services.backup_service import BackupService

        source_path = backup_file
        was_encrypted = False
        try:
            was_encrypted = BackupService._is_encrypted(backup_file)
        except OSError as exc:
            raise RuntimeError(f"备份文件不可读: {exc}") from exc

        if was_encrypted:
            # 加密备份必须真正解密后校验（ok_encrypted）；取不到密钥/解密失败 → fail
            from app.utils.runtime_secrets import get_secret

            password = get_secret("BACKUP_ENCRYPTION_KEY")
            if not password:
                raise RuntimeError("加密备份缺少 BACKUP_ENCRYPTION_KEY，无法验证可恢复性")
            decrypted_path = BackupService._decrypt_to_temp(backup_file, password)
            source_path = decrypted_path

        with zipfile.ZipFile(source_path, "r") as zf:
            from app.core.data_manifest import read_backup_manifest

            names = zf.namelist()
            if _DB_MEMBER not in names:
                raise FileNotFoundError(f"备份包缺少 {_DB_MEMBER}")
            manifest = read_backup_manifest(zf)
            try:
                zf.extract(_DB_MEMBER, drill_dir)
            except RuntimeError as exc:
                # 旧式 zip 成员加密（非本系统备份加密格式）：无法验证 → 判失败并告警
                if "encrypted" in str(exc).lower():
                    logger.warning(
                        "恢复演练未通过：备份包为旧式成员加密（%s），无法验证可恢复性",
                        os.path.basename(backup_file),
                    )
                    _update_status("skipped_encrypted", backup_file, None, 0)
                    _persist_result()
                    return snapshot_status()
                raise

            restored_db = os.path.join(drill_dir, _DB_MEMBER.replace("/", os.sep))
            detail = _verify_restored_db(restored_db)
            if manifest is not None:
                _verify_manifest(zf, detail["manifest"], manifest)
            status = "ok_encrypted" if was_encrypted else "ok"
            _update_status(status, backup_file, None, detail["tables_checked"])
            logger.info(
                "恢复演练通过%s: %s（核对 %d 张表，共 %d 行）",
                "(加密备份)" if was_encrypted else "",
                os.path.basename(backup_file),
                detail["tables_checked"],
                detail.get("total_rows", 0),
            )
    except Exception as e:
        _update_status("fail", backup_file, type(e).__name__, 0)
        logger.error("恢复演练失败（备份可能不可用，请立即排查）: %s", e, exc_info=True)
    finally:
        shutil.rmtree(drill_dir, ignore_errors=True)
        if decrypted_path:
            try:
                os.remove(decrypted_path)
            except OSError:
                pass

    _persist_result()
    return snapshot_status()


def is_drill_due(interval_days: int = 30) -> bool:
    """距上次演练是否已到期（每日调度任务用，到期才真正执行演练）。"""
    current = snapshot_status()
    if current["status"] == "never" and not current["checked_at"]:
        # 首次：若从未持久化过结论则视为到期
        try:
            from app.core.database import SessionLocal
            from app.services.system_config_service import get_config

            db = SessionLocal()
            try:
                return not get_config(_CFG_LAST_TIME, "")
            finally:
                db.close()
        except Exception as exc:  # noqa: BLE001 - 兜底但必须留痕
            logger.warning('is_drill_due 兜底失败（已降级）: %s', exc, exc_info=True)
            return True
    try:
        last = datetime.fromisoformat(current["checked_at"])
        return (datetime.now() - last).days >= interval_days
    except (ValueError, TypeError):
        return True
