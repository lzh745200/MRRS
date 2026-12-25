# -*- coding: utf-8 -*-
"""权限守卫模式集中读取（单一事实源，S2 / R11）。

三个守卫共用同一套模式判定，避免在代码里散落读取配置导致漂移或漏配：

| 配置键 | 作用 | 默认 |
|---|---|---|
| ``GRANT_GUARD_MODE`` | 写接口单位授权矩阵守卫（R33） | ``off`` |
| ``ACTION_GUARD_MODE`` | 动作权限守卫（按钮级/接口级） | ``shadow`` |
| ``READ_GUARD_MODE`` | 读接口跨模块防护（观察期） | ``off`` |
| ``PERM_ENFORCE_MODULES`` | 模块级灰度清单（逗号/分号分隔） | 空 |

规则：
- 任意模式值非法/为空一律回落该守卫的默认值（``off``；动作守卫回落 ``shadow``），
  配置写错不得把全站接口锁死；
- ``off`` 永远不因灰度清单变为 ``enforce``（灰度只对 ``shadow`` 生效）；
- ``shadow`` + 模块在灰度清单内 → 该模块 ``enforce``，实现"按模块灰度"。
"""

from __future__ import annotations

from typing import Iterable, Optional

MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_ENFORCE = "enforce"
VALID_MODES: tuple[str, ...] = (MODE_OFF, MODE_SHADOW, MODE_ENFORCE)

_DEFAULT_GRANT = MODE_OFF
_DEFAULT_ACTION = MODE_SHADOW
_DEFAULT_READ = MODE_OFF


def normalize_mode(raw: object, default: str = MODE_OFF) -> str:
    """规范化模式值；非法/空值回落 ``default``（``default`` 自身必须是合法值）。"""
    value = str(raw or "").strip().lower()
    if value in VALID_MODES:
        return value
    return default if default in VALID_MODES else MODE_OFF


def _setting(name: str, fallback: str) -> str:
    from app.core.config import settings

    return normalize_mode(getattr(settings, name, fallback), fallback)


def emergency_disabled() -> bool:
    """环境级紧急回退开关是否生效（``GUARD_EMERGENCY_DISABLED``）。

    为 True 时三个守卫一律按 ``off`` 处理（见各 ``*_mode`` 函数）：这是
    enforce 期间出现异常拦截时的止血手段，不改变代码、只改环境变量即可生效。
    """
    from app.core.config import settings

    return bool(getattr(settings, "GUARD_EMERGENCY_DISABLED", False))


def grant_mode() -> str:
    """R33 写守卫模式（紧急回退开启时恒 off）。"""
    if emergency_disabled():
        return MODE_OFF
    return _setting("GRANT_GUARD_MODE", _DEFAULT_GRANT)


def action_mode() -> str:
    """动作权限守卫模式（默认 shadow：只记日志不拦截；紧急回退时 off）。"""
    if emergency_disabled():
        return MODE_OFF
    return _setting("ACTION_GUARD_MODE", _DEFAULT_ACTION)


def read_mode() -> str:
    """读接口守卫模式（默认 off：观察期按需开启 shadow；紧急回退时 off）。"""
    if emergency_disabled():
        return MODE_OFF
    return _setting("READ_GUARD_MODE", _DEFAULT_READ)


def enforce_modules() -> frozenset[str]:
    """模块级灰度清单（解析失败按空集合处理）。"""
    from app.core.config import settings

    raw = getattr(settings, "PERM_ENFORCE_MODULES", "") or ""
    if isinstance(raw, (list, tuple, set, frozenset)):
        parts = [str(item) for item in raw]
    else:
        parts = str(raw).replace(";", ",").split(",")
    return frozenset(part.strip() for part in parts if str(part).strip())


def effective_mode(
    base_mode: object,
    module: Optional[str],
    gray_modules: Optional[Iterable[str]] = None,
) -> str:
    """按模块灰度推导最终模式：仅 ``shadow`` + 灰度内模块 → ``enforce``。"""
    mode = normalize_mode(base_mode, MODE_OFF)
    if mode != MODE_SHADOW:
        return mode
    gray = enforce_modules() if gray_modules is None else frozenset(gray_modules)
    if module and module in gray:
        return MODE_ENFORCE
    return MODE_SHADOW


def action_mode_for(module: Optional[str]) -> str:
    """动作守卫在指定模块上的生效模式。"""
    return effective_mode(action_mode(), module)


def read_mode_for(module: Optional[str]) -> str:
    """读守卫在指定模块上的生效模式。"""
    return effective_mode(read_mode(), module)
