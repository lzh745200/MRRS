"""写接口 → 模块 映射（R33 单位授权守卫的前置件）。

## 为什么用"规则表 + 最长前缀"而不是逐接口清单

本仓写接口上千个，逐条维护必然漂移；而授权粒度是**模块**，同一模块下写接口语义一致，
前缀匹配足以表达。规则按前缀长度**降序**匹配，保证 `/api/v1/auth/users` 这类更具体的
规则优先于 `/api/v1/auth`。

## 未命中 = None

`resolve_module()` 返回 None 表示"没有可归属的模块"。守卫在 `enforce` 模式下对 None
**fail-closed 拒绝**，在 `shadow` 模式下只记日志。因此上线前必须先跑
`scripts/report_unmapped_write_routes.py`，把未命中清单清零 —— 否则会误拦。

## 豁免

少数写接口必须放行（登录、匿名反馈、授权包导入自举、健康探针）。豁免按**路径边界**
匹配（`path == p` 或 `path.startswith(p + "/")`），避免 `/api/v1/auth/login` 顺带豁免
`/api/v1/auth/login-audit` 这类无关路径。
"""

from __future__ import annotations

import re
from typing import Optional

# 视为"写入"的 HTTP 方法
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# 必须放行的写接口（路径边界匹配）
EXEMPT_PREFIXES: tuple = (
    "/api/v1/auth/login",
    "/api/v1/auth/refresh",
    "/api/v1/auth/logout",
    "/api/v1/auth/change-password",
    "/api/v1/auth/forgot-password",
    "/api/v1/auth/verify-2fa",
    "/api/v1/feedback",              # 匿名可提交，无单位归属
    "/api/v1/org-grants/import",     # 授权包导入：自举路径，被拦则无法更新授权
    "/api/v1/control-packages/import",
    # 账号开通包：全新机器在登录前导入（没有用户可归属单位，无法受矩阵约束），
    # 签发/撤销仅超管（矩阵本就对其豁免），已初始化机器的导入另有管理员 + 二次确认把关。
    "/api/v1/account-packages",
    # 工作台「最近活动」是用户自服务记录（个人浏览历史），工作台页面按设计只读、
    # 不可授予“可操作”；若不豁免，矩阵单位切 enforce 后记录最近活动会 403。
    "/api/v1/dashboard/recent-activities",
    "/api/v1/health",
    "/health",
)

# (路径前缀, 模块 key)。模块 key 与 MENU_DEFINITIONS 的 key 同源。
MODULE_RULES: tuple = (
    # ── 身份与权限（比 /api/v1/auth 更具体，必须排在前面）──
    ("/api/v1/auth/users", "users-orgs"),
    ("/api/v1/auth/rbac", "roles"),
    ("/api/v1/auth/two-factor", "system-console-security"),
    ("/api/v1/users", "users-orgs"),
    ("/api/v1/rbac", "roles"),
    ("/api/v1/menus", "menus"),
    ("/api/v1/permission-packs", "system-permission-packs"),
    ("/api/v1/permission-package", "system-permission-packs"),
    ("/api/v1/org-policies", "system-permission-packs"),
    ("/api/v1/org-grants", "system-permission-packs"),
    ("/api/v1/organizations", "organizations"),
    # ── 业务主链 ──
    ("/api/v1/supported-villages", "villages"),
    ("/api/v1/villages", "villages"),
    ("/api/v1/households", "households"),
    ("/api/v1/projects", "projects"),
    ("/api/v1/schools", "schools"),
    ("/api/v1/funds", "funds"),
    ("/api/v1/fund-budgets", "funds-budget"),
    ("/api/v1/fund-lifecycle", "funds-lifecycle"),
    ("/api/v1/pairing", "pairing"),
    ("/api/v1/donation", "donation"),
    ("/api/v1/consumption", "consumption"),
    ("/api/v1/policies", "policies"),
    ("/api/v1/rural-works", "rural-works"),
    ("/api/v1/work-logs", "work-calendar"),
    ("/api/v1/todos", "todos"),
    ("/api/v1/approval", "approval"),
    ("/api/v1/messages", "messages"),
    ("/api/v1/media", "media-library"),
    ("/api/v1/effectiveness", "effectiveness"),
    ("/api/v1/analytics", "analytics"),
    ("/api/v1/map", "map-tiles"),
    ("/api/v1/sentiment", "sentiment"),
    ("/api/v1/checkin", "checkin"),
    # ── 数据交换 ──
    ("/api/v1/import-export", "batch-import"),
    ("/api/v1/import", "batch-import"),
    ("/api/v1/export", "report-export"),
    ("/api/v1/reports", "report-templates"),
    ("/api/v1/data-sync", "data-sync-import"),
    ("/api/v1/data-package", "data-package"),
    ("/api/v1/data-packages", "data-package"),
    ("/api/v1/data", "data"),
    # ── 系统与运维 ──
    ("/api/v1/system", "system"),
    ("/api/v1/encryption", "encryption"),
    ("/api/v1/backup", "backup"),
    ("/api/v1/audit", "audit"),
    ("/api/v1/monitoring", "monitor"),
    ("/api/v1/zero-trust", "zero-trust"),
    ("/api/v1/secrets", "secrets"),
    ("/api/v1/machine-codes", "machine-code"),
    ("/api/v1/pass-codes", "pass-code"),
    ("/api/v1/validation-rules", "validation-rules"),
    ("/api/v1/email", "email"),
    ("/api/v1/control-packages", "control-package"),
    ("/api/v1/config-packages", "config-package"),
    # ── 实测补齐（2026-10-19 用 scripts/report_unmapped_write_routes.py 扫全量路由得到）──
    # 注意单复数差异：实际路由是 machine-code / pairings / donations /
    # permission-packages，与上面的复数写法不同，必须分别列出。
    ("/api/v1/machine-code", "machine-code"),
    ("/api/v1/data-reports", "data-package-report"),
    ("/api/v1/pairings", "pairing"),
    ("/api/v1/rural-tasks", "rural-works-list"),
    ("/api/v1/data-quality", "data"),
    ("/api/v1/reminders", "reminder"),
    ("/api/v1/report-templates", "report-templates"),
    ("/api/v1/validation", "validation-rules"),
    ("/api/v1/ai-enhanced", "analytics"),
    ("/api/v1/ai", "analytics"),
    ("/api/v1/batch", "batch-operations"),
    ("/api/v1/chunked-upload", "chunked-upload"),
    ("/api/v1/notifications", "messages"),
    ("/api/v1/dashboard", "dashboard"),
    ("/api/v1/data-tier", "data-tier"),
    ("/api/v1/donations", "donation"),
    ("/api/v1/permission-packages", "system-permission-packs"),
    ("/api/v1/subordinate-reports", "data-package-report"),
    ("/api/v1/subordinates", "data-package-report"),
    ("/api/v1/system-health", "health-check"),
    ("/api/v1/two-factor", "system-console-security"),
    ("/api/v1/async-export", "report-export"),
    ("/api/v1/offline-map", "map-tiles"),
    ("/api/v1/performance", "cache"),
    ("/api/v1/files", "media-library"),
    ("/api/v1/handover", "handover"),
    ("/api/v1/shutdown", "system-console-ops"),
    # ── B4 新边界（中心/基层）：单位注册与本单位查询归属 units 模块 ──
    ("/api/v1/center", "units"),
    ("/api/v1/unit", "units"),
)

# 按前缀长度降序，保证更具体的规则优先命中
_SORTED_RULES = tuple(sorted(MODULE_RULES, key=lambda item: len(item[0]), reverse=True))

# 路由别名 / 前缀规则的权威覆盖表：键 = FastAPI 路由模板（或具体路径）。
# 运行时判定优先用命中路由的**模板**（`scope["route"].path`）而非原始 URL 前缀，
# 这里放前缀规则无法表达或可能误判的别名；命中即以此为准。
ROUTE_MODULE_OVERRIDES: dict = {
    "/api/v1/system/spaces/restore": "system",
    "/api/v1/system/spaces/restore/upload": "system",
    "/api/v1/system/spaces/restore/precheck": "system",
}

# 只读 POST 的显式分类（查询 / 预检 / 校验 / 预览 / 试运行）。
# 评审要求「明确哪些 POST 是查询或预检接口」：只有列在这里的路由模板才被写守卫
# 视作读取（跳过模块写授权）；未列出的 POST 一律按写入裁决（fail-closed）。
# 仅收“无持久化业务写入”的接口；二次确认/幂等写、登录验证、审计落库等不计入。
READ_ONLY_POST_ROUTES: frozenset = frozenset(
    {
        "/api/v1/account-packages/preview",
        "/api/v1/ai-enhanced/anomaly-detection",
        "/api/v1/ai-enhanced/nlp-query",
        "/api/v1/ai-enhanced/predict",
        "/api/v1/ai-enhanced/recommendations/fund-allocation",
        "/api/v1/ai/analyze",
        "/api/v1/ai/recommendations",
        "/api/v1/analytics/comparison",
        "/api/v1/analytics/generate-report",
        "/api/v1/batch/validate",
        "/api/v1/control-packages/import-preview",
        "/api/v1/data-packages/decrypt-preview/{package_id}",
        "/api/v1/data-packages/incremental/detect-changes",
        "/api/v1/data-packages/preview",
        "/api/v1/data-packages/{package_id}/dry-run",
        "/api/v1/data-packages/{package_id}/validate",
        "/api/v1/data-quality/full-check",
        "/api/v1/data-quality/validate",
        "/api/v1/data-quality/validate-rules",
        "/api/v1/import/preview",
        "/api/v1/import/validate",
        "/api/v1/media/photos/compare-image",
        "/api/v1/rbac/check",
        "/api/v1/reports/analytics/compare-villages",
        "/api/v1/reports/analytics/drill-down",
        "/api/v1/reports/analytics/filter",
        "/api/v1/supported-villages/{village_id}/yearly/{year}/validate",
        "/api/v1/system-health/integrity-check",
        "/api/v1/system/backup/verify/{filename}",
        "/api/v1/system/spaces/restore/precheck",
        "/api/v1/validation/query-check",
        "/api/v1/validation/validate",
    }
)


def _template_to_regex(template: str) -> "re.Pattern[str]":
    """把路由模板（`{param}` 段）转为精确匹配的正则（无路由对象时的兜底）。"""
    parts = [
        r"[^/]+" if (seg.startswith("{") and seg.endswith("}")) else re.escape(seg)
        for seg in template.split("/")
    ]
    return re.compile("^" + "/".join(parts) + "$")


_READ_ONLY_POST_REGEXES = tuple(
    _template_to_regex(tpl) for tpl in sorted(READ_ONLY_POST_ROUTES)
)


def _scope_route_template(request) -> Optional[str]:
    """命中路由的模板路径（`scope["route"].path`）；无路由对象（单测替身等）返回 None。"""
    scope = getattr(request, "scope", None)
    if not isinstance(scope, dict):
        return None
    route = scope.get("route")
    template = getattr(route, "path", None)
    return template if isinstance(template, str) and template else None


def is_read_only_post(request) -> bool:
    """该请求是否为已声明的只读 POST（查询/预检/校验/预览/试运行）。

    优先按命中路由模板精确判定；拿不到路由对象时按模板正则匹配具体路径。
    """
    if str(getattr(request, "method", "")).upper() != "POST":
        return False
    template = _scope_route_template(request)
    if template is not None:
        return template in READ_ONLY_POST_ROUTES
    path = getattr(getattr(request, "url", None), "path", "") or ""
    normalized = path.rstrip("/") or "/"
    return any(rx.match(normalized) for rx in _READ_ONLY_POST_REGEXES)


def resolve_module_for_request(request) -> Optional[str]:
    """按**命中路由模板**归属模块（先查别名覆盖表，再按模板套规则）。

    与 ``resolve_module(request.url.path)`` 的区别：不对具体 URL（含 id/额外段）
    做前缀匹配，而是用 FastAPI 路由表的模板（`/api/v1/funds/{fund_id}`）；
    覆盖路由别名、批量接口与导出接口时不会因路径段差异被归错模块。
    """
    template = _scope_route_template(request)
    if template is not None:
        override = ROUTE_MODULE_OVERRIDES.get(template)
        if override is not None:
            return override
        return resolve_module(template)
    path = getattr(getattr(request, "url", None), "path", "") or ""
    normalized = path.rstrip("/") or "/"
    override = ROUTE_MODULE_OVERRIDES.get(normalized)
    if override is not None:
        return override
    return resolve_module(path)


def is_write_method(method: str) -> bool:
    """是否为写方法（大小写不敏感）。"""
    return method.upper() in WRITE_METHODS


def is_exempt(path: str) -> bool:
    """是否属于必须放行的写接口（路径边界匹配）。"""
    normalized = path.rstrip("/") or "/"
    for prefix in EXEMPT_PREFIXES:
        if normalized == prefix or normalized.startswith(prefix + "/"):
            return True
    return False


def resolve_module(path: str) -> Optional[str]:
    """把请求路径归属到模块 key；无法归属返回 None（调用方决定 fail-closed 还是告警）。"""
    normalized = path.rstrip("/") or "/"
    for prefix, module_key in _SORTED_RULES:
        if normalized == prefix or normalized.startswith(prefix + "/"):
            return module_key
    return None


def unmapped_write_routes(routes) -> list:
    """从 FastAPI 路由表挑出"是写方法但归属不到模块"的接口。

    `routes` 传 `app.routes`。返回 `[(methods, path)]`，供上线前清零未命中清单。
    """
    result = []
    for route in routes:
        methods = getattr(route, "methods", None)
        path = getattr(route, "path", None)
        if not methods or not path:
            continue
        write_methods = {m for m in methods if is_write_method(m)}
        if not write_methods:
            continue
        if is_exempt(path):
            continue
        if resolve_module(path) is None:
            result.append((sorted(write_methods), path))
    return result
