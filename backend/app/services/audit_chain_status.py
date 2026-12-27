# -*- coding: utf-8 -*-
"""审计链状态（状态卡 ``audit_chain`` 项的唯一数据源，只读）。

为什么单独成模块：
- ``audit_v2.verify_chain(rows)`` 需要**按 id 升序**的可迭代对象；状态卡每 5 分钟
  被轮询，若每次都把 ``audit_logs_v2`` 全表 ``all()`` 进内存再校验，内存与耗时都
  不可接受。这里用 ``yield_per`` 流式分批评，结果缓存 ``TTL_SECONDS`` 秒。
- 只读：不写任何表；不查旧 6 张日志表（旧表是否冻结由配置开关决定，见状态卡）。
"""

import logging
import threading
import time
from typing import Any, Dict, Iterable, Iterator

from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from app.core.audit_v2 import verify_chain
from app.core.space_context import get_current_space_id
from app.models.audit_v2 import AuditLogV2
from app.utils.time_utils import utcnow

logger = logging.getLogger(__name__)

#: 校验结果缓存 TTL（秒）。状态卡 5 分钟轮询一次，600s 即最多每 10 分钟扫一次全表。
TTL_SECONDS = 600
#: 每批从数据库取的行数（流式，不把整表载入内存）
BATCH_SIZE = 1000

_cache: Dict[str, Any] = {}
_cache_lock = threading.Lock()


def reset_cache() -> None:
    """清空缓存（测试与「立即重校验」用）。"""
    with _cache_lock:
        _cache.clear()


def _stream_rows(db: Session) -> Iterable[Any]:
    """按 id 升序流式产出审计行（绝不 ``all()``）。"""
    return db.query(AuditLogV2).order_by(AuditLogV2.id.asc()).yield_per(BATCH_SIZE)


def _check(db: Session) -> Dict[str, Any]:
    """跑一次全表链校验（流式），返回结果字典。"""
    counter = {"n": 0}

    def rows() -> Iterator[Any]:
        for row in _stream_rows(db):
            counter["n"] += 1
            yield row

    ok, broken_id = verify_chain(rows())
    return {
        "checked_at": utcnow().isoformat(),
        "ok": bool(ok),
        "broken_id": broken_id,
        "rows_checked": counter["n"],
    }


def _cache_scope(db: Session) -> str:
    """返回缓存作用域：空间 + 数据库 URI。

    多数据空间可以同时存在，彼此审计链状态无关。若缓存只有一份全局值，
    在 A 空间刚校验完后进入 B 空间，会在 TTL 内错误复用 A 的结果；而
    切换回默认空间也必须立即与旧快照隔离。
    """
    bind = db.get_bind()
    url = bind.engine.url if isinstance(bind, Connection) else bind.url
    return "%s|%s" % (get_current_space_id(), url)


def get_chain_status(db: Session) -> Dict[str, Any]:
    """返回最近一次链校验结果（TTL 内直接读缓存，过期才重新扫表）。"""
    now = time.monotonic()
    scope = _cache_scope(db)
    with _cache_lock:
        cached = _cache.get("status")
        if (
            cached is not None
            and _cache.get("scope") == scope
            and (now - _cache.get("at", 0.0)) < TTL_SECONDS
        ):
            return dict(cached)
    result = _check(db)
    with _cache_lock:
        _cache["status"] = result
        _cache["scope"] = scope
        _cache["at"] = time.monotonic()
    return dict(result)
