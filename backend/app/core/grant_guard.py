"""写接口授权守卫（R33）。

## 为什么不用 `Depends(get_current_user)`

`get_current_user` 缺凭证即 401。挂在 app 级依赖上会让登录、健康检查这些**公开路由**
全部 401。因此本守卫**不参与依赖图**，而是在函数体内惰性解析用户：

- `mode == "off"`（默认）→ 立即返回，**零开销、零行为变化**；
- 只在写方法 + 非豁免路径 + 能解析出用户 + 单位已下发授权时，才真正裁决。

解析失败（无 token / token 无效 / 用户不存在）一律**放行** —— 本守卫是"额外收窄"，
不是认证本身；真正的认证仍由路由的 `get_current_user` 负责，它会正确返回 401。

## 三种模式

| 模式 | 行为 |
|---|---|
| `off` | 完全关闭（默认） |
| `shadow` | 只记日志不拦截，用于上线前收集"将被拦"清单 |
| `enforce` | 越权写请求返回 403 |

切换只需设环境变量 `GRANT_GUARD_MODE=shadow|enforce`，无需改代码。
"""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import HTTPException, Request, status

from app.core import guard_metrics
from app.core.module_edit_rules import MODE_ENFORCE, MODE_OFF, MODE_SHADOW, VALID_MODES  # noqa: F401
from app.core.write_route_map import (
    is_exempt,
    is_read_only_post,
    is_write_method,
    resolve_module_for_request,
)

logger = logging.getLogger(__name__)

_BEARER_PREFIX = "bearer "


def _route_template(request, path: str) -> str:
    """命中路由的模板路径（拿不到路由对象时退回具体路径）。"""
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict):
        route = scope.get("route")
        template = getattr(route, "path", None)
        if isinstance(template, str) and template:
            return template
    return path


def current_mode() -> str:
    """读当前模式（集中走 perm_modes，非法值按 off 处理，避免配置写错就把全站写接口锁死）。"""
    from app.core import perm_modes

    return perm_modes.grant_mode()


def _decode(token: str):
    """解 token（独立成函数，便于测试替换且不受跨模块 patch 影响）。"""
    from app.core.security import decode_token

    return decode_token(token)


def resolve_user(request: Request, db):
    """从 Authorization 头解析用户；任何一步失败返回 None（放行）。

    只做"够用"的校验（token 可解、sub 存在、用户存在）。吊销/类型/2FA 中间态等严格
    校验由路由的 `get_current_user` 负责 —— 本函数放宽只会让守卫少拦，不会多放行。
    """
    header = request.headers.get("authorization") or ""
    if not header.lower().startswith(_BEARER_PREFIX):
        return None
    token = header[len(_BEARER_PREFIX):].strip()
    if not token:
        return None

    payload = _decode(token)
    if not payload:
        return None
    username = payload.get("sub")
    if not username:
        return None

    from app.models.user import User

    return db.query(User).filter(User.username == username).first()


def _deny(mode: str, request: Request, reason: str, module: Optional[str], user=None) -> None:
    """enforce 抛 403；shadow 只记日志（同时记入影子期结构化记录与指标）。"""
    detail = "无该模块的录入权限" if module else "该接口未配置模块授权映射"
    path = request.url.path
    guard_metrics.record_decision(
        "write",
        mode,
        would_block=True,
        blocked=(mode == MODE_ENFORCE),
        module=module,
        method=request.method,
        route=_route_template(request, path),
        path=path,
        user=user,
        reason=reason,
    )
    logger.warning(
        "R33 授权守卫[%s] %s %s module=%s reason=%s",
        mode,
        request.method,
        path,
        module or "-",
        reason,
    )
    if mode == MODE_ENFORCE:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )


def _allow(mode: str, request: Request, module: Optional[str], user, path: str) -> None:
    """放行也留影子记录（``would_block=False``），用于核对判定覆盖与白名单。"""
    guard_metrics.record_decision(
        "write",
        mode,
        would_block=False,
        blocked=False,
        module=module,
        method=request.method,
        route=_route_template(request, path),
        path=path,
        user=user,
    )


async def enforce_write_grant(request: Request) -> None:
    """app 级依赖：按单位授权矩阵收窄写接口。"""
    mode = current_mode()
    if mode == MODE_OFF:
        return
    if not is_write_method(request.method):
        return

    path = request.url.path
    if is_exempt(path):
        return
    # 查询/预检/校验/预览/试运行类 POST：显式分类为只读，不按写入裁决
    if is_read_only_post(request):
        return

    # 只有确定要裁决时才建会话（off / 读方法 / 豁免路径都不会走到这里）
    from app.core.space_registry import new_space_session
    from app.services.effective_grant_service import get_grant_matrix

    db = new_space_session()
    try:
        user = resolve_user(request, db)
        if user is None:
            return
        matrix = get_grant_matrix(db, user)
        if not matrix.active:
            # 单位未下发授权（或矩阵被超管停用）→ legacy，行为与升级前一致
            return

        module = resolve_module_for_request(request)
        if module is None:
            _deny(mode, request, "unmapped", None, user)
            return
        if not matrix.can_edit(module):
            _deny(mode, request, "level=%s" % matrix.level(module), module, user)
            return

        # R48 阶段 4：与 org_module_policies 收敛。矩阵 active 时，同一写请求还要
        # 尊重组织模块开关（read_only/disabled），更严者生效；默认 off 不会走到
        # 这里，因此存量行为不变。查询与缓存由中间件模块统一提供，避免两套实现。
        from app.middleware.org_module_policy_gate import evaluate_org_policy

        policy_mode = evaluate_org_policy(db, user, module)
        if policy_mode:
            _deny(mode, request, "org_policy:%s" % policy_mode, module, user)
            return
        _allow(mode, request, module, user, path)
    finally:
        db.close()


# 视为"读取"的 HTTP 方法（与外层路由认证互不替代：本守卫只做模块级收窄）
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


async def enforce_read_grant(request: Request) -> None:
    """读接口观察/强制守卫（默认 off，零行为变化）。

    - ``off``：直接返回；
    - ``shadow``：单位已下发授权矩阵且模块不可见时只记 WARNING；
    - ``enforce``（或模块在 ``PERM_ENFORCE_MODULES`` 灰度清单中）：返回 403。

    未映射到模块的读路径在观察期只记日志并放行（避免误拦首页/菜单等）；
    映射缺口由 ``scripts/report_read_route_dependencies.py`` 补齐后再收紧。
    """
    from app.core import perm_modes

    base_mode = perm_modes.read_mode()
    if base_mode == MODE_OFF:
        return
    if str(request.method).upper() not in READ_METHODS:
        return
    path = request.url.path
    if is_exempt(path):
        return

    module = resolve_module_for_request(request)
    mode = perm_modes.effective_mode(base_mode, module)
    if module is None:
        # 未映射路径观察期放行（不计入 would_block）；仍留一条计数便于补映射
        guard_metrics.record_request_decision(
            "read", mode, request, would_block=False, blocked=False,
            module=None, reason="unmapped", log=False,
        )
        logger.warning(
            "读守卫[%s] %s %s module=- reason=unmapped", mode, request.method, path
        )
        return

    from app.core.space_registry import new_space_session
    from app.services.effective_grant_service import get_grant_matrix

    db = new_space_session()
    try:
        user = resolve_user(request, db)
        if user is None:
            return
        matrix = get_grant_matrix(db, user)
        if not matrix.active:
            return
        if not matrix.can_view(module):
            reason = "level=%s" % matrix.level(module)
            guard_metrics.record_request_decision(
                "read", mode, request, would_block=True,
                blocked=(mode == MODE_ENFORCE), module=module, user=user, reason=reason,
            )
            logger.warning(
                "读守卫[%s] %s %s module=%s reason=%s",
                mode, request.method, path, module, reason,
            )
            if mode == MODE_ENFORCE:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权访问该模块")
        else:
            guard_metrics.record_request_decision(
                "read", mode, request, would_block=False, blocked=False,
                module=module, user=user, log=False,
            )
    finally:
        db.close()
