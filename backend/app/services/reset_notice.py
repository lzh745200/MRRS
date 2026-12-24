"""麒麟离线重置通知的安全消费。

root 包装脚本写入的 ``reset-password.txt`` 只在默认空间、对应用户首次改密
成功后被清理。后端无权删除 ``/opt`` 下的通知文件，只能向自己可写的
``reset-password.consumed`` 原子写入一份带 nonce 的确认，由 root 的 path
单元严格比对后再精确删除。这里任何不匹配都必须 fail-closed，尤其不能因为
其他空间存在同名用户就消费默认空间的通知。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from app.core.config import settings

logger = logging.getLogger(__name__)

DEFAULT_SPACE_ID = "default"
RESET_NOTICE_SCHEMA = 1


def _read_notice_meta(meta_path: Optional[Path]) -> Optional[dict[str, Any]]:
    if meta_path is None:
        return None
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        logger.warning("重置通知 meta 不存在或无法解析，不写 consumed 标记")
        return None
    if not isinstance(raw, dict) or raw.get("schema") != RESET_NOTICE_SCHEMA:
        logger.warning("重置通知 meta schema 非预期，不写 consumed 标记")
        return None
    return raw


def _matches_meta(meta: dict[str, Any], *, user_id: int, username: str) -> bool:
    return (
        meta.get("space_id") == DEFAULT_SPACE_ID
        and type(meta.get("user_id")) is int
        and meta.get("user_id") == user_id
        and meta.get("username") == username
        and isinstance(meta.get("nonce"), str)
        and bool(meta.get("nonce", "").strip())
    )


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        fd, raw_tmp = tempfile.mkstemp(
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=str(path.parent),
        )
        tmp_path = Path(raw_tmp)
        try:
            os.chmod(raw_tmp, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                logger.warning("清理重置通知临时文件失败: %s", tmp_path)


def notify_password_changed(
    user: Any,
    *,
    space_id: Optional[str] = None,
    changed_at: Optional[datetime] = None,
) -> bool:
    """改密成功后写 consumed 标记；任何文件系统故障都只警告、不阻断改密。"""
    try:
        from app.core.space_context import get_current_space_id

        effective_space_id = str(space_id) if space_id is not None else get_current_space_id()
        if effective_space_id != DEFAULT_SPACE_ID:
            return False

        user_id = getattr(user, "id", None)
        username = getattr(user, "username", None)
        if type(user_id) is not int or not isinstance(username, str) or not username:
            return False

        meta_raw = getattr(settings, "RESET_PASSWORD_NOTICE_META", "") or ""
        marker_raw = getattr(settings, "RESET_PASSWORD_CONSUMED_MARKER", "") or ""
        if not isinstance(meta_raw, str) or not isinstance(marker_raw, str):
            return False
        if not meta_raw or not marker_raw:
            return False

        meta = _read_notice_meta(Path(meta_raw))
        if meta is None or not _matches_meta(meta, user_id=user_id, username=username):
            return False

        changed = changed_at or datetime.now(timezone.utc)
        if changed.tzinfo is None:
            changed = changed.replace(tzinfo=timezone.utc)
        payload = {
            "space_id": DEFAULT_SPACE_ID,
            "user_id": user_id,
            "username": username,
            "nonce": meta["nonce"],
            "changed_at": changed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        _atomic_write_json(Path(marker_raw), payload)
        return True
    except Exception:  # noqa: BLE001 - 通知消费失败绝不能回滚已提交的密码修改
        logger.warning("写入重置通知 consumed 标记失败", exc_info=True)
        return False


__all__ = ["DEFAULT_SPACE_ID", "RESET_NOTICE_SCHEMA", "notify_password_changed"]
