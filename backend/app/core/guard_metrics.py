"""统一权限守卫可观测：影子期结构化记录 + 进程内计数指标。

评审要求（#12 / #13）：

- 影子期记录字段白名单：**用户、角色、单位、方法、路由、模块、是否本应拦截**；
- **禁止**记录密码、令牌、请求正文（本模块只接收白名单标量字段，调用方
  不传凭据/正文，也不提供可传入它们的参数）；
- 可观测指标：``would_block`` 数、按接口分布（``by_route``）、按模块分布；
  上线后 401/403 突增由 ``metrics_store.by_method_status`` 观察（见
  ``/api/v1/system/metrics/guards``）。

日志一行一条 JSON（``guard_decision ...``），便于外部采集；计数器是有界的
（路由键上限 + 最近记录环），长跑进程不会无界增长。
"""

from __future__ import annotations

import json
import logging
import threading
from collections import deque
from typing import Any, Optional

logger = logging.getLogger(__name__)

GUARDS = ("write", "action", "read")

_LOCK = threading.Lock()
_STATE: dict[str, dict[str, Any]] = {}
_MAX_ROUTE_KEYS = 200
_MAX_RECENT = 50


def _bucket(guard: str) -> dict[str, Any]:
    bucket = _STATE.get(guard)
    if bucket is None:
        bucket = {
            "decisions": 0,
            "would_block": 0,
            "blocked": 0,
            "by_route": {},
            "by_module": {},
            "recent": deque(maxlen=_MAX_RECENT),
        }
        _STATE[guard] = bucket
    return bucket


def _inc_dist(table: dict[str, dict[str, int]], key: str, would_block: bool) -> None:
    """按 key 累计 decisions / would_block；键数超上限时并入 ``__other__``。"""
    entry = table.get(key)
    if entry is None:
        if len(table) >= _MAX_ROUTE_KEYS:
            key = "__other__"
            entry = table.get(key)
        if entry is None:
            entry = {"decisions": 0, "would_block": 0}
            table[key] = entry
    entry["decisions"] += 1
    if would_block:
        entry["would_block"] += 1


def reset() -> None:
    """清空计数（测试隔离 / 运维手动复位）。"""
    with _LOCK:
        _STATE.clear()


def record_decision(
    guard: str,
    mode: str,
    *,
    would_block: bool,
    blocked: bool,
    module: Optional[str],
    method: str,
    route: str,
    path: str,
    user: Any = None,
    reason: str = "",
    log: bool = True,
) -> dict[str, Any]:
    """记录一次守卫裁决并返回脱敏后的记录（不含任何凭据/正文）。

    ``would_block``：若为 enforce 本应拦截；``blocked``：本次真的拦了。
    影子期两者不同（只记不拦），enforce 期拦截为 True。
    ``log``：是否写一行 ``guard_decision`` 结构化日志。计数与 recent 始终更新；
    默认放行（如动作守卫默认 shadow 下的正常请求）可传 ``log=False`` 只计数，
    避免把每次正常请求都打成 WARNING 淹没现场日志。
    """
    entry: dict[str, Any] = {
        "guard": guard,
        "mode": mode,
        "user_id": getattr(user, "id", None) if user is not None else None,
        "username": getattr(user, "username", None) if user is not None else None,
        "role": getattr(user, "role", None) if user is not None else None,
        "organization_id": (
            getattr(user, "organization_id", None) if user is not None else None
        ),
        "method": str(method or "").upper(),
        "route": route or "",
        "module": module,
        "would_block": bool(would_block),
        "blocked": bool(blocked),
        "reason": reason,
    }
    with _LOCK:
        bucket = _bucket(guard)
        bucket["decisions"] += 1
        if would_block:
            bucket["would_block"] += 1
        if blocked:
            bucket["blocked"] += 1
        _inc_dist(bucket["by_route"], entry["route"] or entry["method"], would_block)
        _inc_dist(bucket["by_module"], module or "-", would_block)
        bucket["recent"].append(entry)
    if log:
        logger.warning("guard_decision %s", json.dumps(entry, ensure_ascii=False, default=str))
    return entry


def _route_template(request: Any, path: str) -> str:
    """命中路由的模板路径；拿不到路由对象（单测替身）退回具体路径。"""
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict):
        route = scope.get("route")
        template = getattr(route, "path", None)
        if isinstance(template, str) and template:
            return template
    return path


def record_request_decision(
    guard: str,
    mode: str,
    request: Any,
    *,
    would_block: bool,
    blocked: bool,
    module: Optional[str] = None,
    user: Any = None,
    reason: str = "",
    log: bool = True,
) -> dict[str, Any]:
    """按 Request 记录一次守卫裁决（方法/路由模板/路径由 request 提取）。"""
    path = getattr(getattr(request, "url", None), "path", "") or ""
    return record_decision(
        guard,
        mode,
        would_block=would_block,
        blocked=blocked,
        module=module,
        method=str(getattr(request, "method", "") or ""),
        route=_route_template(request, path),
        path=path,
        user=user,
        reason=reason,
        log=log,
    )


def snapshot() -> dict[str, Any]:
    """返回当前计数快照（深拷贝可 JSON 序列化的结构）。"""
    with _LOCK:
        result: dict[str, Any] = {}
        for guard in GUARDS:
            bucket = _STATE.get(guard)
            if bucket is None:
                result[guard] = {
                    "decisions": 0,
                    "would_block": 0,
                    "blocked": 0,
                    "by_route": {},
                    "by_module": {},
                    "recent": [],
                }
                continue
            result[guard] = {
                "decisions": bucket["decisions"],
                "would_block": bucket["would_block"],
                "blocked": bucket["blocked"],
                "by_route": {k: dict(v) for k, v in bucket["by_route"].items()},
                "by_module": {k: dict(v) for k, v in bucket["by_module"].items()},
                "recent": [dict(item) for item in bucket["recent"]],
            }
        return result
