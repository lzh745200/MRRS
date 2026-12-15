# -*- coding: utf-8 -*-
"""菜单响应载荷纯函数（自 menus.py 拆分，无数据库/全局状态依赖）。"""
from __future__ import annotations

from typing import Any


def _flatten_menu_keys(menus: list[dict[str, Any]]) -> set[str]:
    """扁平化菜单树为 key 集合（含 children / tabs）

    仍被 `permission_packs` 复用做权限包 menu_keys 合法性校验；传入
    `MENU_DEFINITIONS` 时会包含历史兼容 key，保证旧权限包不因升级失效。
    """
    keys: set[str] = set()

    def traverse(items: list[dict[str, Any]]) -> None:
        for item in items:
            keys.add(item["key"])
            if item.get("children"):
                traverse(item["children"])
            if item.get("tabs"):
                traverse(item["tabs"])

    traverse(menus)
    return keys


def _page_payload(entry: dict[str, Any]) -> dict[str, Any]:
    """page 条目响应载荷"""
    return {
        "key": entry["key"],
        "label": entry["label"],
        "path": entry["path"],
        "icon": entry.get("icon"),
        "order": entry.get("order", 0),
        "kind": entry["kind"],
        "roles": entry.get("roles"),
    }


def _group_payload(entry: dict[str, Any], children: list[dict[str, Any]]) -> dict[str, Any]:
    """group 条目响应载荷（group 不下发 path，契约 §2）"""
    return {
        "key": entry["key"],
        "label": entry["label"],
        "icon": entry.get("icon"),
        "order": entry.get("order", 0),
        "kind": entry["kind"],
        "roles": entry.get("roles"),
        "children": children,
    }


def _console_payload(entry: dict[str, Any], tabs: list[dict[str, Any]]) -> dict[str, Any]:
    """console 条目响应载荷（聚合页，path + tabs）"""
    return {
        "key": entry["key"],
        "label": entry["label"],
        "path": entry["path"],
        "icon": entry.get("icon"),
        "order": entry.get("order", 0),
        "kind": entry["kind"],
        "roles": entry.get("roles"),
        "tabs": tabs,
    }


def _child_payload(child: dict[str, Any]) -> dict[str, Any]:
    """group child 响应载荷（含 kind）"""
    return {
        "key": child["key"],
        "label": child["label"],
        "path": child["path"],
        "icon": child.get("icon"),
        "order": child.get("order", 0),
        "kind": child.get("kind", "page"),
        "roles": child.get("roles"),
    }


def _tab_payload(tab: dict[str, Any]) -> dict[str, Any]:
    """console tab 响应载荷（不含 kind，契约 §2）"""
    return {
        "key": tab["key"],
        "label": tab["label"],
        "path": tab["path"],
        "icon": tab.get("icon"),
        "order": tab.get("order", 0),
        "roles": tab.get("roles"),
    }
