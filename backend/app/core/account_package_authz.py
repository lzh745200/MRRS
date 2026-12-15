"""账号开通包授权目录与授权矩阵推导（P-AP）。

设计约束（见 ``deliverables/跨机账号包-模块与权限设计.md``）：

* 不新增授权格式：授权仍是 ``Dict[str, str]``（key -> ``view``/``edit``），
  写入既有的 ``org_grants``；
* 页面级是唯一用户界面：管理员只勾“不开放/只读/可操作”，本模块把它推导成
  页面 key（控制菜单可见性）+ 后端模块 key（控制写接口）；
* 只允许 ``view`` / ``edit``，未知 key、未知级别、以及“没有写操作的页面却勾可操作”
  都必须整包拒绝；
* 包的权限是角色权限的上限：导入后由 ``effective_grant_service`` 与
  ``grant_guard`` 执行，而不是把权限码写进账号。

本模块只做纯函数推导/校验，不访问数据库，便于单元测试和离线包导入复用。
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Iterable, Mapping

logger = logging.getLogger(__name__)

GRANT_VIEW = "view"
GRANT_EDIT = "edit"
GRANT_LEVELS: frozenset[str] = frozenset({GRANT_VIEW, GRANT_EDIT})

# 设计文档明确：工作台、大屏没有写模块，只能选只读。permission_catalog 把
# dashboard 视为可写模块（存在布局类写接口），但对账号包授权而言它不表达“功能权限”。
READ_ONLY_PAGES: frozenset[str] = frozenset({"dashboard", "bigscreen"})

# 页面 key 与后端写模块 key 不同名的页面（2026-12-15）。
#
# 此前“可操作”只认「页面 key 恰好等于写模块名」或 6 个 console 页，导致 20 个
# 确实带写接口的页面（经费台账 / 审批 / 成效评估 / 数据包 …）在授权树里只能选
# “不开放/只读”。这里显式声明 页面 → 归属后端模块（模块 key 取自
# write_route_map.MODULE_RULES），页面勾“可操作”时按这些模块推导授权。
#
# 未列入且无同名写模块的页面（工作台 / 汇报大屏 / 数据概览 / 数据校验 / 地图可视化）
# 是只读展示页：只能“不开放”或“只读”，推导成 edit 会被整单拒绝（AP_GRANT_INVALID）。
PAGE_MODULE_ALIASES: dict[str, tuple[str, ...]] = {
    # 资金类页面共用 /api/v1/funds 与 /api/v1/fund-lifecycle 两个写模块
    "funds-admin": ("funds",),
    "funds-user": ("funds",),
    "funds-analysis": ("funds",),
    "funds-report": ("funds",),
    "funds-settlement": ("funds-lifecycle",),
    "funds-contract": ("funds-lifecycle",),
    "funds-transfer": ("funds-lifecycle",),
    "funds-anomaly": ("funds-lifecycle",),
    # 审批中心四个视图共用 /api/v1/approval
    "approval-overview": ("approval",),
    "approval-pending": ("approval",),
    "approval-my": ("approval",),
    "approval-history": ("approval",),
    "analytics-dashboard": ("analytics",),
    "work-analysis": ("rural-works",),
    "effectiveness-rankings": ("effectiveness",),
    "effectiveness-evaluate": ("effectiveness",),
    "data-sync-export": ("data-sync-import",),
    "comprehensive-entry": ("villages",),
    "data-package-receive": ("data-package",),
    "data-package-version": ("data-package",),
}

# 没有页面归属的写模块（如 funds/households/approval 由页面映射覆盖不到的部分）：
# 在授权目录里作为「接口模块」授权项显式暴露，超管可直接勾选只读/可操作。
MODULE_GRANT_LABELS: dict[str, str] = {
    "batch-import": "批量导入",
    "cache": "缓存管理",
    "checkin": "签到打卡",
    "chunked-upload": "分块上传",
    "config-package": "配置包",
    "control-package": "管控包",
    "data": "数据管理",
    "data-tier": "数据分级",
    "email": "邮件通知",
    "encryption": "加密管理",
    "health-check": "健康检查",
    "households": "农户管理",
    "machine-code": "机器码管理",
    "map-tiles": "地图瓦片",
    "menus": "菜单配置",
    "pass-code": "通行码管理",
    "secrets": "密钥管理",
    "sentiment": "舆情管理",
    "system-permission-packs": "权限包管理",
    "validation-rules": "校验规则",
    "zero-trust": "零信任策略",
}

# 业务模块：纳入「业务页面（可操作优先）」预设；其余模块只在「全部页面」预设里开放。
BUSINESS_MODULE_GRANTS: tuple[str, ...] = (
    "batch-import",
    "checkin",
    "chunked-upload",
    "data",
    "households",
    "sentiment",
)

# 与设计文档一致的稳定错误码；调用方会映射为 HTTP 400/409。
ERR_UNKNOWN_KEY = "AP_GRANT_INVALID"
ERR_INVALID_LEVEL = "AP_GRANT_INVALID"
ERR_EDIT_UNSUPPORTED = "AP_GRANT_INVALID"
ERR_EMPTY = "AP_GRANT_EMPTY"
ERR_BAD_SHAPE = "AP_GRANT_SHAPE"
ERR_MENU_NOT_ALLOWED = "AP_MENU_NOT_ALLOWED"


class AccountPackageAuthorizationError(ValueError):
    """授权目录/授权矩阵校验失败。"""

    def __init__(self, message: str, *, code: str = "AP_GRANT_INVALID"):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class AuthorizationPage:
    key: str
    label: str
    section: str
    section_label: str
    kind: str
    modules: tuple[str, ...]
    tabs: tuple[tuple[str, str], ...] = ()

    @property
    def can_edit(self) -> bool:
        return bool(self.modules)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "section": self.section,
            "section_label": self.section_label,
            "kind": self.kind,
            "modules": list(self.modules),
            "can_edit": self.can_edit,
            "tabs": [{"key": key, "label": label} for key, label in self.tabs],
        }


def _section_meta() -> tuple[dict[str, dict[str, str]], list[str]]:
    """返回 section key -> 元信息，以及展示顺序。"""
    from app.api.v1.menus import MENU_SECTIONS

    sections: dict[str, dict[str, str]] = {}
    order: list[str] = []
    for section in sorted(MENU_SECTIONS, key=lambda item: item.get("order", 0)):
        key = str(section.get("key") or "")
        if not key:
            continue
        sections[key] = {
            "key": key,
            "label": str(section.get("label") or key),
            "order": str(section.get("order", 0)),
        }
        order.append(key)
    # dashboard 不在 MENU_SECTIONS 中，但它是合法页面；补一个只读工作台分组。
    if "dashboard" not in sections:
        sections["dashboard"] = {"key": "dashboard", "label": "工作台", "order": "0"}
        order.insert(0, "dashboard")
    return sections, order


def _modules_of_page(page_key: str) -> tuple[str, ...]:
    from app.core.permission_catalog import get_catalog

    try:
        if page_key in READ_ONLY_PAGES:
            return ()
        catalog = get_catalog()
        # 只有真正带 write/delete 的页面才允许“可操作”。dashboard 等只读页
        # 在 permission_catalog 里也可能返回自身 key，不能仅凭 key 存在就判定可写。
        if "write" in catalog.actions_of_page(page_key):
            mods = set(catalog.modules_of_page(page_key))
            # 页面自身即写模块（dashboard / system-console-ops / system-console-security）：
            # 写路由把它归属到同名模块，映射里必须包含自己，否则这些模块永远授不到。
            from app.core.write_route_map import MODULE_RULES

            if page_key in {module for _prefix, module in MODULE_RULES}:
                mods.add(page_key)
            return tuple(sorted(mods))
        # 页面 key 与模块 key 不同名的页面走显式别名表（见 PAGE_MODULE_ALIASES）
        return PAGE_MODULE_ALIASES.get(page_key, ())
    except (ImportError, AttributeError, KeyError, TypeError, ValueError, RuntimeError):
        # 目录构建失败不应把整个授权接口打成 500；该页面按“无写操作”处理。
        logger.warning("账号包授权目录构建失败：page=%s", page_key, exc_info=True)
        return ()


@lru_cache(maxsize=1)
def _catalog_snapshot() -> dict[str, Any]:
    from app.api.v1.menus import MENU_DEFINITIONS

    sections, order = _section_meta()
    pages_by_key: dict[str, AuthorizationPage] = {}
    tree_sections: list[dict[str, Any]] = []
    index: dict[str, list[dict[str, Any]]] = {key: [] for key in order}

    def make_page(entry: Mapping[str, Any], section_key: str) -> AuthorizationPage | None:
        key = str(entry.get("key") or "").strip()
        if not key or not entry.get("path"):
            return None
        kind = str(entry.get("kind") or "page")
        if kind not in ("page", "console"):
            return None
        modules = _modules_of_page(key)
        tabs = tuple(
            (str(tab.get("key") or ""), str(tab.get("label") or tab.get("key") or ""))
            for tab in (entry.get("tabs") or [])
            if tab.get("key")
        )
        page = AuthorizationPage(
            key=key,
            label=str(entry.get("label") or key),
            section=section_key,
            section_label=str(sections.get(section_key, {}).get("label") or section_key),
            kind=kind,
            modules=modules,
            tabs=tabs,
        )
        pages_by_key[key] = page
        return page

    for entry in MENU_DEFINITIONS:
        section_key = str(entry.get("section") or "dashboard")
        if section_key not in index:
            continue
        kind = str(entry.get("kind") or "page")
        if kind == "group":
            children: list[dict[str, Any]] = []
            for child in entry.get("children") or []:
                page = make_page(child, section_key)
                if page is not None:
                    children.append(page.to_dict())
            if children:
                index[section_key].append(
                    {
                        "key": str(entry.get("key") or ""),
                        "label": str(entry.get("label") or entry.get("key") or ""),
                        "kind": "group",
                        "children": children,
                    }
                )
            continue
        page = make_page(entry, section_key)
        if page is not None:
            index[section_key].append(page.to_dict())

    for section_key in order:
        items = index.get(section_key) or []
        if not items:
            continue
        meta = sections.get(section_key) or {}
        tree_sections.append(
            {
                "key": section_key,
                "label": str(meta.get("label") or section_key),
                "items": items,
            }
        )

    pages = [page.to_dict() for page in pages_by_key.values()]
    all_modules: set[str] = set()
    try:
        from app.core.permission_catalog import get_catalog

        all_modules.update(get_catalog().module_actions.keys())
    except (ImportError, AttributeError, KeyError, TypeError, ValueError, RuntimeError):
        logger.warning("账号包授权目录模块清单构建失败，按空清单继续", exc_info=True)
    write_modules: set[str] = set(all_modules)
    write_modules.update(
        module for page in pages_by_key.values() for module in page.modules
    )
    modules = sorted(all_modules)
    covered_modules = {module for page in pages_by_key.values() for module in page.modules}
    module_grants: list[dict[str, Any]] = [
        {
            "key": module,
            "label": MODULE_GRANT_LABELS.get(module, module),
            "section": "module-grants",
            "section_label": "接口模块（高级授权）",
            "kind": "module",
            "modules": [module],
            "can_edit": True,
            "tabs": [],
        }
        for module in modules
        if module not in covered_modules
    ]
    if module_grants and pages:
        tree_sections.append(
            {"key": "module-grants", "label": "接口模块（高级授权）", "items": module_grants}
        )
    canonical = json.dumps(
        {"sections": tree_sections, "modules": modules},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return {
        "catalog_version": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "sections": tree_sections,
        "pages": pages,
        "modules": modules,
        "module_grants": module_grants,
        "pages_by_key": pages_by_key,
        "module_keys": frozenset(modules),
        "write_module_keys": frozenset(write_modules),
    }


def clear_authorization_catalog_cache() -> None:
    _catalog_snapshot.cache_clear()


def build_presets(
    pages: list[dict[str, Any]], module_grants: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """快速授权预设：一次选择一组页面，免去逐页勾选（单机版超管开通账号用）。

    口径与签发界面一致：
    - 只有 ``can_edit=True`` 的页面才能给 ``edit``；**仅支持只读的页面**（can_edit=False）
      在“可操作”预设里也只给 ``view``，并在 ``readonly_keys`` 中显式列出，便于界面提示；
    - 预设只是页面级 grants，交给 :func:`derive_grants` 时会自动补齐接口模块授权。
    """
    def _is_console(page: dict[str, Any]) -> bool:
        return page.get("kind") == "console" or str(page.get("key", "")).startswith("system-console")

    def _make(
        key: str,
        label: str,
        description: str,
        selected: list[dict[str, Any]],
        allow_edit: bool,
    ) -> dict[str, Any]:
        grants = {
            page["key"]: (GRANT_EDIT if allow_edit and page.get("can_edit") else GRANT_VIEW)
            for page in selected
        }
        return {
            "key": key,
            "label": label,
            "description": description,
            "grants": grants,
            "edit_count": sum(1 for level in grants.values() if level == GRANT_EDIT),
            "view_count": sum(1 for level in grants.values() if level == GRANT_VIEW),
            "readonly_keys": [page["key"] for page in selected if not page.get("can_edit")],
        }

    business = [page for page in pages if not _is_console(page)]
    extras = list(module_grants or [])
    business_grants = [item for item in extras if item["key"] in BUSINESS_MODULE_GRANTS]

    def _with_modules(base: dict[str, Any], items: list[dict[str, Any]], allow_edit: bool) -> dict[str, Any]:
        grants = dict(base["grants"])
        for item in items:
            grants[item["key"]] = GRANT_EDIT if allow_edit else GRANT_VIEW
        return {
            **base,
            "grants": grants,
            "edit_count": sum(1 for level in grants.values() if level == GRANT_EDIT),
            "view_count": sum(1 for level in grants.values() if level == GRANT_VIEW),
        }

    return [
        _with_modules(
            _make(
                "business_edit",
                "业务员（推荐）",
                "业务页面：可写页面设为可操作，仅支持只读的页面设为只读；不含系统控制台",
                business,
                allow_edit=True,
            ),
            business_grants,
            allow_edit=True,
        ),
        _with_modules(
            _make(
                "all_edit",
                "超级管理员",
                "全部页面 + 系统控制台 + 接口模块：可写页面设为可操作，仅支持只读的页面设为只读",
                pages,
                allow_edit=True,
            ),
            extras,
            allow_edit=True,
        ),
    ]


def get_authorization_catalog() -> dict[str, Any]:
    """返回可 JSON 序列化的授权目录（不含内部索引）。"""
    snapshot = _catalog_snapshot()
    return {
        "catalog_version": snapshot["catalog_version"],
        "sections": snapshot["sections"],
        "pages": snapshot["pages"],
        "modules": snapshot["modules"],
        "module_grants": snapshot["module_grants"],
        "presets": build_presets(snapshot["pages"], snapshot["module_grants"]),
    }


def _page_map() -> dict[str, AuthorizationPage]:
    return _catalog_snapshot()["pages_by_key"]


def _module_keys() -> frozenset[str]:
    return _catalog_snapshot()["module_keys"]


def _as_level(raw: Any) -> str:
    if not isinstance(raw, str):
        raise AccountPackageAuthorizationError("授权级别必须是字符串", code=ERR_INVALID_LEVEL)
    level = raw.strip().lower()
    if level not in GRANT_LEVELS:
        raise AccountPackageAuthorizationError(
            f"授权级别非法: {raw!r}（仅允许 view/edit）", code=ERR_INVALID_LEVEL
        )
    return level


def derive_grants(selections: Mapping[str, Any]) -> dict[str, str]:
    """把页面勾选推导为 ``org_grants``。

    ``selections`` 的 key 可以是页面 key，也可以是后端模块 key（兼容旧包/高级调用）；
    页面 ``edit`` 会自动补齐该页面映射的模块 ``edit``。空选择返回空字典，
    表示“不激活授权矩阵”。
    """
    if selections is None:
        return {}
    if not isinstance(selections, Mapping):
        raise AccountPackageAuthorizationError("授权配置必须是对象", code=ERR_BAD_SHAPE)

    pages = _page_map()
    modules = _module_keys()
    result: dict[str, str] = {}
    for raw_key, raw_level in selections.items():
        if not isinstance(raw_key, str):
            raise AccountPackageAuthorizationError("授权 key 必须是字符串", code=ERR_UNKNOWN_KEY)
        key = raw_key.strip()
        if not key:
            continue
        level = _as_level(raw_level)
        if key in pages:
            page = pages[key]
            if level == GRANT_EDIT and not page.can_edit:
                raise AccountPackageAuthorizationError(
                    f"页面「{page.label}」没有可写功能，不能设为可操作", code=ERR_EDIT_UNSUPPORTED
                )
            result[key] = level
            if level == GRANT_EDIT:
                for module in page.modules:
                    result[module] = GRANT_EDIT
            continue
        elif key in modules:
            # 页面 edit 已经推导出的模块 edit 不允许被同包内显式 module:view 降级。
            if level == GRANT_VIEW and result.get(key) == GRANT_EDIT:
                continue
            result[key] = level
        else:
            raise AccountPackageAuthorizationError(f"未知授权项: {key}", code=ERR_UNKNOWN_KEY)

    return dict(sorted(result.items()))


def validate_manifest_grants(raw: Any) -> dict[str, str]:
    """导入侧校验：未知 key/级别、非法可操作页面一律拒绝；页面 edit 自动补齐模块。"""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise AccountPackageAuthorizationError("包内 grants 必须是对象", code=ERR_BAD_SHAPE)
    return derive_grants(raw)


def authorization_summary(grants: Mapping[str, str]) -> dict[str, Any]:
    pages = _page_map()
    page_keys = [key for key in grants if key in pages]
    edit_pages = [key for key in page_keys if grants.get(key) == GRANT_EDIT]
    view_pages = [key for key in page_keys if grants.get(key) == GRANT_VIEW]
    write_modules = _catalog_snapshot()["write_module_keys"]
    module_keys = [key for key in grants if key in write_modules]
    canonical = json.dumps(dict(sorted(grants.items())), ensure_ascii=False, sort_keys=True)
    return {
        "page_count": len(page_keys),
        "edit_page_count": len(edit_pages),
        "view_page_count": len(view_pages),
        "module_count": len(module_keys),
        "digest": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
    }


def _known_menu_keys() -> frozenset[str]:
    """所有菜单 key（页面 + console tab + 历史 key），用于 allowed_menus 校验。"""
    from app.api.v1.menus import MENU_DEFINITIONS

    keys: set[str] = set()

    def walk(entry: Mapping[str, Any]) -> None:
        key = str(entry.get("key") or "").strip()
        if key:
            keys.add(key)
        for child in entry.get("children") or []:
            walk(child)
        for tab in entry.get("tabs") or []:
            walk(tab)

    for entry in MENU_DEFINITIONS:
        walk(entry)
    return frozenset(keys)


def _allowed_menu_keys_for_grants(grants: Mapping[str, str]) -> frozenset[str]:
    pages = _page_map()
    allowed: set[str] = set(grants)
    for key in grants:
        page = pages.get(key)
        if page is not None:
            allowed.update(tab_key for tab_key, _ in page.tabs)
    return frozenset(allowed)


def validate_menu_selection(raw: Any, grants: Mapping[str, str]) -> list[str] | None:
    """校验账号的 ``allowed_menus`` 必须是包内页面的子集。

    空列表返回 ``None``（表示不额外收窄，沿用角色默认）。旧包 grants 为空时
    只校验 key 存在，避免历史包无法导入。
    """
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple, set)):
        raise AccountPackageAuthorizationError("allowed_menus 必须是数组", code=ERR_BAD_SHAPE)
    known = _known_menu_keys()
    selected = [str(item).strip() for item in raw if str(item).strip()]
    if not selected:
        return None
    unknown = [key for key in selected if key not in known]
    if unknown:
        raise AccountPackageAuthorizationError(
            f"账号引用了未知菜单: {unknown[0]}", code=ERR_MENU_NOT_ALLOWED
        )
    if grants:
        ceiling = _allowed_menu_keys_for_grants(grants)
        outside = [key for key in selected if key not in ceiling]
        if outside:
            raise AccountPackageAuthorizationError(
                f"账号菜单超出包授权页面: {outside[0]}", code=ERR_MENU_NOT_ALLOWED
            )
    return selected


def menu_keys_for_pages(page_keys: Iterable[str]) -> frozenset[str]:
    """给定页面 key，返回界面可见的 key 集合（console 页面含其 tabs）。"""
    pages = _page_map()
    allowed: set[str] = set()
    for key in page_keys:
        if key in pages:
            allowed.add(key)
            allowed.update(tab_key for tab_key, _ in pages[key].tabs)
    return frozenset(allowed)
