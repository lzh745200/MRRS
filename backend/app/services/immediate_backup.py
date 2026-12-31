"""
关键操作即时备份触发器（单机防丢失）

重大变更（数据导入/批量删除等）提交后自动触发一次当前数据空间的备份快照，供事后核查与回退参考。
注意：导入/批量删除调用点在业务提交后才触发本备份，快照内容是**变更后**状态；只有
`retention_service` 在物理清除前以 `wait=True` 同步等待的调用才是“清除前兜底快照”。

线程上下文契约（2026-12-30）：裸 `threading.Thread` 不会继承请求线程的 ContextVar。
必须在进入线程前捕获 `space_id`，在线程内用 `current_space(space_id)` 恢复，否则
`get_db()` / `get_backup_path()` / `get_runtime_uploads_path()` 会回落到 `default` 空间——
既备份错了库，又让回收站保留期清理把“默认库备份成功”误当成“当前空间已备份”的安全闸门。
"""
from __future__ import annotations

import logging
import os
import threading

from app.core.space_context import current_space, get_current_space_id

logger = logging.getLogger(__name__)

# 进程内单实例幂等锁：同一时刻最多一个即时备份任务（避免并发快照争抢磁盘与 SQLite）。
_triggered_once = threading.Lock()


def trigger_immediate_backup(
    description: str = "关键操作前备份", delay: float = 0.0,
    wait: bool = False, wait_timeout: float = 180.0,
) -> bool:
    """
    触发一次当前数据空间的即时备份（后台线程，幂等保护：同一时刻只允许一个在跑）。

    Args:
        description: 备份描述
        delay: 延迟秒数（避免与操作并发写库）
        wait: True 时同步等待真实备份结果（供 fail-closed 清理前置使用）
        wait_timeout: wait=True 的最长等待秒数

    Returns:
        wait=False: True 已排队; False 已有备份在跑（跳过本次）
        wait=True:  备份实际执行成功返回 True；失败/超时/被跳过返回 False
                    （R20：retention 的 fail-closed 需要真实结果而非"已排队"）
    """
    space_id = get_current_space_id()
    if not _triggered_once.acquire(blocking=False):
        logger.info("即时备份已在执行，跳过本次触发")
        return False

    def _run():
        try:
            import time

            if delay > 0:
                time.sleep(delay)
            from app.core.config import settings
            from app.core.transaction import get_db_context
            from app.services.backup_service import BackupService
            from app.services.system_config_service import get_config

            # 在捕获的空间上下文里建会话、读配置、解析备份目录和上传目录，
            # 保证 database_path / uploads_dir / SystemConfig 全部属于该空间。
            with current_space(space_id):
                with get_db_context() as db:
                    target_dir = (get_config("backup_target_dir", "") or "").strip()
                    # 外部 U 盘/共享目录可能被多个数据空间配置为同一目标：非默认空间
                    # 必须落到按空间隔离的子目录，避免与默认空间备份混放或相互挤占。
                    if target_dir and space_id != "default":
                        target_dir = os.path.join(target_dir, space_id)
                    svc = BackupService(db, backup_dir=target_dir) if target_dir else BackupService(db)
                    # 包含 uploads：快照含附件，避免恢复后附件与记录错位。
                    svc.create_backup(
                        description=description,
                        include_uploads=settings.AUTO_BACKUP_INCLUDE_UPLOADS,
                    )
                    logger.info("即时备份完成 (space=%s): %s", space_id, description)
            return True
        except Exception as e:
            logger.error("即时备份失败 (space=%s): %s", space_id, e, exc_info=True)
            return False
        finally:
            _triggered_once.release()

    result_holder = {"ok": False}

    def _run_tracked():
        # _run 内部已 try/except 归一化为布尔，此处据实回填真实成败；
        # 修复原实现恒置 True —— 备份抛错时 wait=True 亦会误报成功，
        # 使回收站清除的 fail-closed 失效。
        result_holder["ok"] = bool(_run())

    t = threading.Thread(target=_run_tracked, name="immediate-backup", daemon=True)
    try:
        t.start()
    except Exception:
        # 线程启动失败（如线程资源耗尽）时必须释放幂等锁，
        # 否则后续所有「关键操作前备份」都会走提前返回而被静默跳过
        _triggered_once.release()
        logger.error("即时备份线程启动失败", exc_info=True)
        return False
    if wait:
        t.join(wait_timeout)
        if t.is_alive():
            logger.error("即时备份等待超时(%ss)，按失败处理", wait_timeout)
            return False
        return result_holder["ok"]
    return True
