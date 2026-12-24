"""Lifecycle checks for restored data spaces.

Default-space startup keeps its historical migration flow.  A restored space
must already be at the application's single Alembic head; a mismatch quarantines
it instead of silently mutating a restored database or serving partial data.

启动对账 ``reconcile_space_lifecycle()`` 在服务启动最开始执行，幂等处理
恢复崩溃/半激活状态：未进入激活阶段的作业一律失败并清理暂存，处于
``activating`` 的作业/空间尝试完成激活或补偿回滚（删除关联行并隔离目录），
缺失目录/库或 schema 不一致的 ``active`` 空间被隔离。全程不整库覆盖控制面。
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from app.models.control import RestoreJob, Space

from app.core.control_db import control_session
from app.core.space_registry import (
    SpaceUnavailableError,
    dispose_space_engine,
    get_space,
    get_space_engine,
    invalidate_space_cache,
    list_spaces,
    set_space_status,
)
from app.utils.paths import get_space_paths

logger = logging.getLogger(__name__)

ACTIVATING = "activating"
DEFAULT_SPACE_ID = "default"


class SpaceLifecycleError(RuntimeError):
    """A restored data space cannot be started safely."""


def _head_revision() -> str:
    from alembic.script import ScriptDirectory

    backend_root = Path(__file__).resolve().parents[2]
    script = ScriptDirectory(str(backend_root / "alembic"))
    heads = script.get_heads()
    if len(heads) != 1:
        raise SpaceLifecycleError("数据库迁移必须恰好有一个 head")
    return heads[0]


def _database_revision(database_path: Path) -> str | None:
    # mode=ro guarantees the startup check itself never creates/migrates a DB.
    uri = "file:" + database_path.as_posix() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
        return str(row[0]) if row and row[0] is not None else None
    finally:
        conn.close()


def quarantine_space(space_id: str, reason: str = "空间数据库版本或状态异常") -> None:
    """Disable routing to a space without deleting any of its files."""
    if space_id == "default":
        return
    dispose_space_engine(space_id)
    try:
        set_space_status(space_id, "quarantined")
    except Exception:  # noqa: BLE001 - 隔离动作失败只记安全泛化日志
        logger.error("隔离数据空间失败: space=%s", space_id)
    logger.error("数据空间已隔离: space=%s reason=%s", space_id, reason)


def start_space(space_id: str, *, allow_activating: bool = False) -> bool:
    """Validate a non-default active space and warm its SQLite engine.

    ``allow_activating`` 仅供恢复激活与启动对账使用：控制面已先提交
    ``activating`` 意图但尚未对外标记 active，需在该状态下完成 schema 校验与
    引擎预热。普通请求路径保持只接受 ``active``。

    Returns False (and quarantines the space) when schema/data is not safe to use.
    Does not start duplicate global schedulers: request-time sessions and the
    restore service use the registered engine directly.
    """
    if space_id == DEFAULT_SPACE_ID:
        return True
    space = get_space(space_id)
    allowed = ("active", ACTIVATING) if allow_activating else ("active",)
    if space is None or space.status not in allowed:
        raise SpaceUnavailableError("数据空间当前不可用")
    try:
        path = get_space_paths(space_id).database
        if not path.is_file() or _database_revision(path) != _head_revision():
            raise SpaceLifecycleError("空间数据库版本与当前程序不一致")
        get_space_engine(space_id, allow_activating=allow_activating)
        return True
    except SpaceLifecycleError as exc:
        quarantine_space(space_id, str(exc))
        return False
    except Exception:  # noqa: BLE001 - SQLite corruption/IO must fail closed  # nosec:swallow - 容错分支按设计降级，不阻断主流程
        quarantine_space(space_id, "空间数据库不可用")
        return False


def start_active_spaces() -> None:
    for space in list_spaces(active_only=True):
        if not space.id or space.id == DEFAULT_SPACE_ID:
            continue
        start_space(space.id)


def stop_all_spaces() -> None:
    for space in list_spaces():
        if space.id and space.id != DEFAULT_SPACE_ID:
            dispose_space_engine(space.id)


# ---------------------------------------------------------------------------
# 目录隔离（恢复失败 / 启动对账共用）
# ---------------------------------------------------------------------------


def _spaces_root() -> Path:
    from app.core.config import settings

    root = Path(settings.SPACES_DIR).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def quarantine_space_directory(job_id: str, target_space_id: str) -> None:
    """把未成功激活的空间目录移入 ``.quarantine/<job>/`` 留痕。"""
    try:
        target_dir = get_space_paths(target_space_id).root
        if not target_dir.exists():
            return
        quarantine = _spaces_root() / ".quarantine" / job_id
        quarantine.mkdir(parents=True, exist_ok=True)
        destination = quarantine / target_space_id
        if destination.exists():
            shutil.rmtree(destination, ignore_errors=True)
        os.replace(target_dir, destination)
    except Exception:  # noqa: BLE001 - 隔离失败只记日志，不能掩盖主失败
        logger.error("隔离未激活空间目录失败: job=%s", job_id, exc_info=True)


def quarantine_staging_directory(job_id: str) -> None:
    """中断作业的暂存目录移入隔离区（无法移动时删除）。"""
    from app.core.config import settings

    try:
        staging = Path(settings.SPACES_DIR).expanduser().resolve() / ".staging" / job_id
        if not staging.exists():
            return
        quarantine = _spaces_root() / ".quarantine" / job_id
        quarantine.mkdir(parents=True, exist_ok=True)
        destination = quarantine / "staging"
        if destination.exists():
            shutil.rmtree(destination, ignore_errors=True)
        try:
            os.replace(staging, destination)
        except OSError:
            shutil.rmtree(staging, ignore_errors=True)
    except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常
        logger.warning("隔离恢复暂存目录失败: job=%s", job_id, exc_info=True)


# ---------------------------------------------------------------------------
# 启动对账
# ---------------------------------------------------------------------------


def _message_for(code: str, default: str) -> str:
    try:
        from app.services.space_restore_service import ERROR_MESSAGES

        return ERROR_MESSAGES.get(code, default)
    except Exception:  # noqa: BLE001 - 对账不得因消息表导入失败而中断  # nosec:swallow - 容错分支按设计降级，不阻断主流程
        return default


def _add_audit(
    db: object,
    *,
    action: str,
    target_type: str,
    target_id: str | None,
    detail: dict,
    actor_user_id: int | None = None,
    actor_username: str | None = None,
) -> None:
    from app.models.control import ControlAuditLog

    import json

    db.add(  # type: ignore[attr-defined]
        ControlAuditLog(
            action=action,
            target_type=target_type,
            target_id=target_id,
            detail=json.dumps(detail, ensure_ascii=False, default=str),
            actor_user_id=actor_user_id,
            actor_username=actor_username,
            actor_space_id=DEFAULT_SPACE_ID,
        )
    )


def _fail_interrupted_jobs() -> tuple[int, list[str]]:
    from app.models.control import RestoreJob

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    message = _message_for("RESTORE_INTERRUPTED", "恢复任务已中断，请重新发起恢复")
    job_ids: list[str] = []
    with control_session() as db:
        jobs = (
            db.query(RestoreJob)
            .filter(RestoreJob.status.in_(["pending", "staging", "validating", "snapshotting"]))
            .all()
        )
        for job in jobs:
            job_ids.append(cast(str, job.id))
            job.status = "failed"
            job.error_code = "RESTORE_INTERRUPTED"
            job.error_message = message
            job.finished_at = now
            job.updated_at = now
            if job.started_at is None:
                job.started_at = now
            _add_audit(
                db,
                action="space_restore_failed",
                target_type="restore_job",
                target_id=job.id,
                detail={
                    "error_code": "RESTORE_INTERRUPTED",
                    "target_space_id": job.target_space_id,
                    "backup_filename": job.backup_filename,
                },
                actor_user_id=job.requested_by_user_id,
                actor_username=job.requested_by_username,
            )
        if jobs:
            db.commit()
    for job_id in job_ids:
        quarantine_staging_directory(job_id)
    return len(job_ids), job_ids


def _collect_activating_jobs() -> tuple[list["RestoreJob"], list["Space"]]:
    from app.models.control import RestoreJob, Space

    with control_session() as db:
        jobs = db.query(RestoreJob).filter(RestoreJob.status == ACTIVATING).all()
        spaces = db.query(Space).filter(Space.status == ACTIVATING).all()
        db.expunge_all()
    return jobs, spaces


def _complete_reconciled(job: object | None, space_id: str, now: datetime) -> None:
    from app.models.control import RestoreJob, Space

    with control_session() as db:
        space_row = db.get(Space, space_id)
        if space_row is not None:
            space_row.status = "active"
            space_row.updated_at = now
        job_row = db.get(RestoreJob, getattr(job, "id", "")) if job is not None else None
        if job_row is not None:
            job_row.status = "completed"
            job_row.error_code = None
            job_row.error_message = None
            job_row.finished_at = now
            job_row.updated_at = now
        _add_audit(
            db,
            action="space_restore_completed",
            target_type="restore_job",
            target_id=getattr(job_row, "id", None) if job_row is not None else None,
            detail={
                "space_id": space_id,
                "job_id": getattr(job_row, "id", None) if job_row is not None else None,
                "reconciled": True,
            },
            actor_user_id=getattr(job_row, "requested_by_user_id", None) if job_row is not None else None,
            actor_username=getattr(job_row, "requested_by_username", None) if job_row is not None else None,
        )
        db.commit()
    invalidate_space_cache(space_id)


def _rollback_reconciled(
    job: object | None, space_id: str, code: str, now: datetime
) -> None:
    from sqlalchemy import delete

    from app.models.control import (
        RestoreJob,
        RestoredSuperadminReview,
        Space,
        SpaceLocalAdmin,
        SpacePiiKey,
    )

    job_id = str(getattr(job, "id", None) or f"reconcile-{space_id}")
    quarantine_space_directory(job_id, space_id)
    try:
        dispose_space_engine(space_id)
    except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常
        logger.warning("释放对账失败空间引擎异常: space=%s", space_id, exc_info=True)
    invalidate_space_cache(space_id)
    try:
        with control_session() as db:
            db.execute(delete(SpaceLocalAdmin).where(SpaceLocalAdmin.space_id == space_id))
            db.execute(
                delete(RestoredSuperadminReview).where(
                    RestoredSuperadminReview.space_id == space_id
                )
            )
            db.execute(delete(SpacePiiKey).where(SpacePiiKey.space_id == space_id))
            db.execute(delete(Space).where(Space.id == space_id))
            job_row = (
                db.get(RestoreJob, getattr(job, "id", "")) if job is not None else None
            )
            if job_row is not None:
                job_row.status = "failed"
                job_row.error_code = code
                job_row.error_message = _message_for(code, "恢复任务失败")
                job_row.finished_at = now
                job_row.updated_at = now
            _add_audit(
                db,
                action="space_restore_rolled_back",
                target_type="restore_job",
                target_id=getattr(job_row, "id", None) if job_row is not None else None,
                detail={"space_id": space_id, "error_code": code, "reconciled": True},
                actor_user_id=(
                    getattr(job_row, "requested_by_user_id", None) if job_row is not None else None
                ),
                actor_username=(
                    getattr(job_row, "requested_by_username", None) if job_row is not None else None
                ),
            )
            db.commit()
    except Exception:  # noqa: BLE001 - 对账失败留待下次启动重试
        logger.error("对账补偿恢复空间失败: space=%s", space_id, exc_info=True)


def _reconcile_activating() -> tuple[int, int]:
    completed = 0
    rolled_back = 0
    jobs, activating_spaces = _collect_activating_jobs()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    handled: set[str] = set()
    job_by_space: dict[str, object] = {}
    for job in jobs:
        space_id = str(getattr(job, "target_space_id", None) or "")
        if space_id:
            job_by_space[space_id] = job
            handled.add(space_id)
    for space in activating_spaces:
        handled.add(cast(str, space.id))
    for space_id in sorted(handled):
        pending_job = job_by_space.get(space_id)
        space_row = get_space(space_id)
        ready = False
        try:
            paths = get_space_paths(space_id)
            ready = paths.database.is_file()
        except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常  # nosec:swallow - 容错分支按设计降级，不阻断主流程
            ready = False
        started = False
        if ready and space_row is not None and space_row.status == ACTIVATING:
            try:
                started = start_space(space_id, allow_activating=True)
            except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常  # nosec:swallow - 容错分支按设计降级，不阻断主流程
                started = False
        elif ready and space_row is None:
            started = False
        if started:
            _complete_reconciled(pending_job, space_id, now)
            completed += 1
            continue
        code = (
            "RESTORE_SPACE_START_FAILED"
            if ready and space_row is not None
            else "RESTORE_INTERRUPTED"
        )
        _rollback_reconciled(pending_job, space_id, code, now)
        rolled_back += 1
    return completed, rolled_back


def _space_is_healthy(space_id: str) -> bool:
    try:
        path = get_space_paths(space_id).database
        if not path.is_file():
            return False
        return _database_revision(path) == _head_revision()
    except Exception:  # noqa: BLE001 - 缺失/损坏/IO 一律视为不健康  # nosec:swallow - 容错分支按设计降级，不阻断主流程
        return False


def _quarantine_unhealthy_active_spaces() -> int:
    from app.models.control import Space

    with control_session() as db:
        rows = (
            db.query(Space)
            .filter(Space.status == "active", Space.is_default == 0)
            .all()
        )
    quarantined = 0
    for row in rows:
        space_id = cast(str, row.id)
        if _space_is_healthy(space_id):
            continue
        quarantine_space(space_id, "数据空间目录或数据库异常")
        try:
            with control_session() as db:
                _add_audit(
                    db,
                    action="space_quarantined",
                    target_type="data_space",
                    target_id=space_id,
                    detail={"reason": "startup_check_failed"},
                )
                db.commit()
        except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常
            logger.error("写入空间隔离审计失败: space=%s", row.id, exc_info=True)
        quarantined += 1
    return quarantined


def _release_stale_restore_lock() -> bool:
    from app.models.control import RestoreJob, RestoreLock

    try:
        from app.services.space_restore_service import (
            ACTIVE_JOB_STATUSES,
            RESTORE_LOCK_NAME,
        )
    except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常  # nosec:swallow - 容错分支按设计降级，不阻断主流程
        ACTIVE_JOB_STATUSES = frozenset(
            {"pending", "staging", "validating", "snapshotting", "activating"}
        )
        RESTORE_LOCK_NAME = "restore"
    with control_session() as db:
        lock = db.get(RestoreLock, RESTORE_LOCK_NAME)
        if lock is None or lock.holder_job_id is None:
            return False
        holder = db.get(RestoreJob, lock.holder_job_id)
        if holder is not None and holder.status in ACTIVE_JOB_STATUSES:
            return False
        lock.holder_job_id = None
        lock.acquired_at = None
        db.commit()
        return True


def reconcile_space_lifecycle() -> dict[str, int]:
    """服务启动最先执行的幂等对账；任何子步骤异常不阻断启动。"""
    stats = {
        "failed_jobs": 0,
        "completed_jobs": 0,
        "rolled_back_jobs": 0,
        "quarantined_spaces": 0,
        "released_locks": 0,
    }
    invalidate_space_cache()
    try:
        stats["failed_jobs"], _interrupted = _fail_interrupted_jobs()
    except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常
        logger.error("恢复作业启动对账失败（中断阶段）", exc_info=True)
    try:
        completed, rolled_back = _reconcile_activating()
        stats["completed_jobs"] = completed
        stats["rolled_back_jobs"] = rolled_back
    except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常
        logger.error("恢复作业启动对账失败（激活阶段）", exc_info=True)
    try:
        stats["quarantined_spaces"] = _quarantine_unhealthy_active_spaces()
    except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常
        logger.error("数据空间启动健康检查失败", exc_info=True)
    try:
        stats["released_locks"] = 1 if _release_stale_restore_lock() else 0
    except Exception:  # noqa: BLE001 - 兜底失败必须留痕并隔离，不能收窄为单一异常
        logger.error("恢复锁启动对账失败", exc_info=True)
    return stats


__all__ = [
    "SpaceLifecycleError",
    "quarantine_space",
    "quarantine_space_directory",
    "quarantine_staging_directory",
    "start_space",
    "start_active_spaces",
    "stop_all_spaces",
    "reconcile_space_lifecycle",
]
