"""私有临时区助手（权限包解密等敏感中间文件）。

约束：
* 临时目录必须位于 ``settings.PII_IMPORT_TMP_DIR`` 下，目录权限 0700，
  文件权限 0600（POSIX；Windows 尽力而为）。
* 调用方在 ``finally`` 中删除临时目录；启动时另做一次陈旧残留清理。
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Optional, Tuple

logger = logging.getLogger(__name__)


def _tmp_root() -> Path:
    from app.core.config import settings

    root = Path(settings.PII_IMPORT_TMP_DIR).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:  # pragma: no cover - Windows 权限语义有限
        pass
    return root


def create_private_temp_file(
    data: bytes,
    *,
    prefix: str = "perm_pkg_",
    suffix: str = ".zip",
    root: Optional[str] = None,
) -> Tuple[Path, Path]:
    """把敏感字节写入 0700/0600 私有临时文件，返回 ``(目录, 文件)``。"""
    base = Path(root).expanduser() if root else _tmp_root()
    base.mkdir(parents=True, exist_ok=True)
    if root:
        try:
            os.chmod(base, 0o700)
        except OSError:  # pragma: no cover - Windows 不支持 POSIX 权限位，chmod 失败可忽略
            pass
    work_dir = Path(tempfile.mkdtemp(prefix=prefix, dir=str(base)))
    try:
        os.chmod(work_dir, 0o700)
    except OSError:  # pragma: no cover - Windows
        pass
    file_path = work_dir / f"payload{suffix}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(str(file_path), flags, 0o600)
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
    finally:
        os.close(fd)
    try:
        os.chmod(file_path, 0o600)
    except OSError:  # pragma: no cover - Windows
        pass
    return work_dir, file_path


def remove_private_temp(path: Optional[Path]) -> None:
    """尽力删除私有临时目录；失败仅记录日志，不覆盖调用方异常。"""
    if path is None:
        return
    try:
        shutil.rmtree(str(path), ignore_errors=False)
    except FileNotFoundError:
        return
    except OSError:
        logger.warning("清理私有临时目录失败", exc_info=True)
        shutil.rmtree(str(path), ignore_errors=True)


def cleanup_stale_private_tmp(*, max_age_seconds: int = 24 * 3600) -> int:
    """删除私有临时区中超过 ``max_age_seconds`` 的残留目录，返回删除数。"""
    try:
        root = _tmp_root()
    except Exception:  # pragma: no cover - 根目录不可用不影响启动
        logger.warning("私有临时区不可用，跳过残留清理", exc_info=True)
        return 0
    cutoff = time.time() - max(0, int(max_age_seconds))
    removed = 0
    try:
        entries = list(root.iterdir())
    except OSError:  # pragma: no cover - 残留目录不可读（权限/并发删除）时按无残留处理
        return 0
    for entry in entries:
        try:
            if entry.stat().st_mtime > cutoff:
                continue
            if entry.is_dir():
                shutil.rmtree(str(entry), ignore_errors=True)
            else:
                entry.unlink()
            removed += 1
        except OSError:  # pragma: no cover - 并发删除/权限异常忽略
            continue
    return removed


__all__ = [
    "create_private_temp_file",
    "remove_private_temp",
    "cleanup_stale_private_tmp",
]
