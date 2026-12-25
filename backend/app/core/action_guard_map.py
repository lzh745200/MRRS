# -*- coding: utf-8 -*-
"""动作守卫权威映射：单位授权矩阵 `edit` 级别可推导的动作（评审 #14）。

## 为什么不再机械推导

原实现把模块 `edit` 机械展开为 ``write / delete / manage_roles`` 三件套
（``if catalog.is_known(code): derived.add(code)``）。这有两处问题：

1. ``manage_roles``（角色/权限管理）是系统高危动作，不能因为某单位“可编辑某
   业务模块”就自动获得；它必须来自显式 RBAC 授权。
2. ``delete`` 并非每个模块都应有：只应授予**明确列入白名单的业务数据模块**。

## 权威规则

| 动作后缀 | 是否由矩阵 edit 推导 | 说明 |
| --- | --- | --- |
| ``write`` | 是（默认） | 编辑级模块可写其业务接口 |
| ``delete`` | 仅 ``EDIT_ALLOWS_DELETE`` 内的模块 | 业务数据页；系统/权限/配置类模块不在其中 |
| ``manage_roles`` | **永不** | 只能来自显式 RBAC 授权（`users.allowed_permissions` / 角色权限） |

模块 key 与 `write_route_map.MODULE_RULES` / `MENU_DEFINITIONS` 同源；未列出的模块
只推导 ``write``。
"""

from __future__ import annotations

# edit 级别可推导 delete 的业务数据模块（白名单）。
# 不含 system* / users-orgs / roles / backup / audit / secrets / encryption 等
# 系统与权限类模块：这些模块的删除要么不允许，要么只能来自显式 RBAC 授权。
EDIT_ALLOWS_DELETE: frozenset[str] = frozenset({
    "villages",
    "households",
    "projects",
    "funds",
    "funds-budget",
    "funds-lifecycle",
    "schools",
    "policies",
    "rural-works",
    "rural-works-list",
    "work-calendar",
    "todos",
    "pairing",
    "donation",
    "consumption",
    "batch-operations",
    "media-library",
    "messages",
    "handover",
    "reminder",
    "report-templates",
    "data-package",
    "data-package-report",
})

# 永不从矩阵 edit 推导的高危动作（仅能由显式 RBAC 授权）。
NEVER_DERIVED_FROM_EDIT: frozenset[str] = frozenset({"manage_roles"})


def edit_derived_actions(module_key: str) -> tuple[str, ...]:
    """返回矩阵 ``edit`` 级别在该模块上可推导的动作后缀（已排除永不推导项）。"""
    actions = ["write"]
    if module_key in EDIT_ALLOWS_DELETE:
        actions.append("delete")
    return tuple(a for a in actions if a not in NEVER_DERIVED_FROM_EDIT)
