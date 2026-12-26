"""审计日志 v2：只追加 + 哈希链 + 单写者串行。

- ``audit_logs_v2`` 由数据库触发器禁止 UPDATE/DELETE（见迁移 ``audit_v2_001``）；
- 每次追加在进程内 ``_APPEND_LOCK`` 下完成「读上一条 payload_hash → 计算本条 →
  插入 → 提交」，保证同进程多会话并发写不会分叉/断链；
- 跨进程并发由 ``ux_audit_logs_v2_chain_prev``（``COALESCE(prev_hash,'<root>')``
  唯一索引）兜底：并发抢占同一链尾时后写者触发 IntegrityError，回滚后重读链尾重试；
- 追加失败只告警（``append_audit_v2_safe``），不阻断业务/403 处理，避免递归。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import threading
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

CHAIN_FIELDS = (
    "user_id",
    "username",
    "principal_type",
    "unit_code",
    "action",
    "resource_type",
    "resource_id",
    "details",
    "status",
    "level",
    "ip_address",
    "user_agent",
    "trace_id",
)

_APPEND_LOCK = threading.RLock()
_APPEND_RETRIES = 3

TRIGGER_SQL = (
    (
        "audit_logs_v2_no_update",
        "CREATE TRIGGER IF NOT EXISTS audit_logs_v2_no_update "
        "BEFORE UPDATE ON audit_logs_v2 BEGIN "
        "SELECT RAISE(ABORT, 'audit_logs_v2 is append-only'); END",
    ),
    (
        "audit_logs_v2_no_delete",
        "CREATE TRIGGER IF NOT EXISTS audit_logs_v2_no_delete "
        "BEFORE DELETE ON audit_logs_v2 BEGIN "
        "SELECT RAISE(ABORT, 'audit_logs_v2 is append-only'); END",
    ),
)


def _safe_rollback(db: Any) -> None:
    """回滚失败不掩盖原异常。"""
    with contextlib.suppress(Exception):
        db.rollback()


def _safe_close(db: Any) -> None:
    """关闭失败不影响已提交结果。"""
    with contextlib.suppress(Exception):
        db.close()


def payload_dict(row: Any) -> dict:
    return {field: getattr(row, field, None) for field in CHAIN_FIELDS}


def compute_payload_hash(row: Any) -> str:
    canonical = json.dumps(
        payload_dict(row), sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify_chain(rows: Iterable[Any]) -> tuple[bool, Optional[int]]:
    """校验按 id 升序的审计行；返回 (是否完整, 首个断链 id)。"""
    previous = None
    for row in rows:
        expected = compute_payload_hash(row)
        if getattr(row, "payload_hash", None) != expected:
            return False, getattr(row, "id", None)
        if getattr(row, "prev_hash", None) != previous:
            return False, getattr(row, "id", None)
        previous = expected
    return True, None


def append_audit_v2(*, action: str, session=None, **fields) -> Any:
    """追加一条审计（带链）；失败抛出，由调用方决定是否吞掉。

    并发抢占同一链尾时（唯一索引冲突）回滚后重读链尾重试，最多 ``_APPEND_RETRIES`` 次。
    """
    from sqlalchemy.exc import IntegrityError

    from app.models.audit_v2 import AuditLogV2

    own_session = session is None
    db = session
    if db is None:
        from app.core.space_registry import new_space_session

        db = new_space_session()
    try:
        attempt = 0
        while True:
            try:
                with _APPEND_LOCK:
                    last = (
                        db.query(AuditLogV2.payload_hash)
                        .order_by(AuditLogV2.id.desc())
                        .first()
                    )
                    entry = AuditLogV2(action=action, prev_hash=last[0] if last else None, **fields)
                    # 列默认值在 INSERT 时才生效；先显式补齐再算哈希，保证写入/回读哈希一致
                    if not entry.status:
                        entry.status = "success"
                    if not entry.level:
                        entry.level = "info"
                    entry.payload_hash = compute_payload_hash(entry)
                    db.add(entry)
                    db.commit()
                    db.refresh(entry)
                    return entry
            except IntegrityError:
                if attempt >= _APPEND_RETRIES - 1:
                    raise
                _safe_rollback(db)
                attempt += 1
    except Exception:  # noqa: BLE001 - 统一回滚后向上抛出
        _safe_rollback(db)
        raise
    finally:
        if own_session:
            _safe_close(db)


def append_audit_v2_safe(*, action: str, session=None, **fields) -> bool:
    """追加审计的安全版本：失败只告警、不抛出（不阻断业务/403 处理）。"""
    try:
        append_audit_v2(action=action, session=session, **fields)
        return True
    except Exception as exc:  # noqa: BLE001 - 审计失败不得阻断主流程
        logger.warning("审计 v2 写入失败（已降级）: %s", exc)
        return False
