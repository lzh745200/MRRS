# -*- coding: utf-8 -*-
"""梳理「页面 → 读接口 → 后端模块」依赖清单（3.1 读接口防护的前置盘点）。

读守卫（`READ_GUARD_MODE`）按 `write_route_map.resolve_module(path)` 把读接口归到
后端模块；本脚本输出每个 GET/HEAD/OPTIONS 路由归属的模块、以及哪些页面依赖该模块，
并单独列出「未映射模块」的读路由，作为补齐映射/逐步收紧的依据。

用法（在 backend 目录或任意目录均可）::

    python scripts/report_read_route_dependencies.py --out deliverables/read-route-dependencies.md
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

os.environ.setdefault("SECRET_KEY", "read-route-report-secret-key-32!!")
os.environ.setdefault("ENVIRONMENT", "test")

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

READ_METHODS = {"GET", "HEAD", "OPTIONS"}


def collect(app) -> dict:
    from fastapi.routing import APIRoute

    from app.core.permission_catalog import get_catalog
    from app.core.write_route_map import resolve_module

    catalog = get_catalog()
    # 模块 → 依赖它的页面（页面 → 模块映射取反）
    module_pages: dict[str, list[str]] = defaultdict(list)
    for page, modules in catalog.page_modules.items():
        for module in modules:
            module_pages[module].append(page)

    routes = []
    unmapped = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        methods = sorted(getattr(route, "methods", None) or [])
        if not methods or not set(methods) & READ_METHODS:
            continue
        path = getattr(route, "path", "")
        if not path.startswith("/api/v1"):
            continue
        module = resolve_module(path)
        row = {
            "path": path,
            "methods": methods,
            "module": module,
            "pages": sorted(module_pages.get(module, [])) if module else [],
        }
        routes.append(row)
        if module is None:
            unmapped.append(path)

    cross = [row for row in routes if row["module"] and len(row["pages"]) > 1]
    return {
        "total_read_routes": len(routes),
        "mapped": len(routes) - len(unmapped),
        "unmapped_count": len(unmapped),
        "unmapped_paths": sorted(set(unmapped)),
        "cross_module_pages": cross,
        "routes": routes,
    }


def render_markdown(report: dict) -> str:
    lines = [
        "# 读接口依赖清单（页面 ↔ 读接口 ↔ 后端模块）",
        "",
        f"- 读路由总数（GET/HEAD/OPTIONS，/api/v1）：**{report['total_read_routes']}**",
        f"- 可归属模块：**{report['mapped']}**；未映射：**{report['unmapped_count']}**",
        "",
        "## 未映射模块的读路由（读守卫观察期只记日志，补齐映射后再收紧）",
        "",
    ]
    if report["unmapped_paths"]:
        lines += [f"- `{path}`" for path in report["unmapped_paths"]]
    else:
        lines.append("- （无）")
    lines += [
        "",
        "## 跨模块共用读接口（一个模块被多个页面依赖，约 30+ 处，收紧时需按页面逐一确认）",
        "",
        "| 模块 | 读路由数 | 依赖页面 |",
        "|---|---|---|",
    ]
    by_module: dict[str, list[dict]] = defaultdict(list)
    for row in report["routes"]:
        if row["module"]:
            by_module[row["module"]].append(row)
    for module, rows in sorted(by_module.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:35]:
        pages = rows[0]["pages"]
        if len(pages) > 1:
            lines.append(f"| {module} | {len(rows)} | {', '.join(pages)} |")
    lines += ["", "> 数据由 `scripts/report_read_route_dependencies.py` 生成（只读）。", ""]
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="读接口依赖清单（只读）")
    parser.add_argument("--out", default="deliverables/read-route-dependencies.md")
    parser.add_argument("--json", default="")
    args = parser.parse_args(argv)

    from app.main import app

    report = collect(app)
    out = Path(args.out)
    if not out.is_absolute():
        out = ROOT / out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_markdown(report), encoding="utf-8")
    if args.json:
        jp = Path(args.json)
        if not jp.is_absolute():
            jp = ROOT / jp
        jp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        f"读路由 {report['total_read_routes']} 条：已映射 {report['mapped']} / "
        f"未映射 {report['unmapped_count']}；报告写入 {out}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
