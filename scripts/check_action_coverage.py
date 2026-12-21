# -*- coding: utf-8 -*-
"""动作权限守卫覆盖率门禁（统一权限管理方案 §7 第 3 步）。

## 守什么

`require_action(...)` 把动作权限码挂到具体路由上，但只靠人记就会漂移：
新接口不挂守卫、或挂了一个目录里不存在的权限码（永不匹配 → 静默降权或放行）。
本脚本用 FastAPI 运行时依赖树统计「已挂动作守卫的路由数」，与基线做棘轮：

- 已挂守卫的路由数 **不得低于** 基线；
- 未覆盖路由数（total - guarded）**不得高于** 基线（只减不增）；
- 每条已挂权限码必须在动作目录内可解析（`catalog.is_known`），否则直接失败。

## 用法

    cd backend && python ../scripts/check_action_coverage.py
    cd backend && python ../scripts/check_action_coverage.py --json
    cd backend && python ../scripts/check_action_coverage.py --update-baseline
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# Windows 控制台/管道默认 GBK，打印 ✓/✗ 会让门禁自身 UnicodeEncodeError；
# 与 scripts/check_constants_sync.py 同款处理。
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except (AttributeError, ValueError):  # pragma: no cover - 旧解释器/特殊重定向
    pass

os.environ.setdefault("SECRET_KEY", "action-coverage-gate-secret-key-32!!")
os.environ.setdefault("ENVIRONMENT", "test")

BACKEND = Path(__file__).resolve().parents[1] / "backend"
ROOT = BACKEND.parent
BASELINE = ROOT / "scripts" / "gate_baselines" / "action_coverage.json"

if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def _collect_actions(dependant) -> list[tuple[str, str]]:
    """递归 FastAPI 依赖树，收集带动作守卫元数据的依赖。"""
    found: list[tuple[str, str]] = []
    for sub in getattr(dependant, "dependencies", []) or []:
        call = getattr(sub, "call", None)
        perm = getattr(call, "__action_permission__", None)
        if perm:
            found.append((str(perm), str(getattr(call, "__action_module__", ""))))
        found.extend(_collect_actions(sub))
    return found


def scan_routes(app) -> list[dict]:
    """返回全部 /api/v1 路由的动作守卫挂载情况。"""
    from fastapi.routing import APIRoute

    rows: list[dict] = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        path = getattr(route, "path", "")
        if not path.startswith("/api/v1"):
            continue
        actions = _collect_actions(route.dependant)
        rows.append({
            "path": path,
            "methods": sorted(getattr(route, "methods", None) or []),
            "guarded": bool(actions),
            "permissions": [perm for perm, _module in actions],
            "modules": [module for _perm, module in actions],
        })
    return rows


def summarize(rows: list[dict]) -> dict:
    total = len(rows)
    guarded = sum(1 for row in rows if row["guarded"])
    return {
        "total_routes": total,
        "guarded_routes": guarded,
        "unguarded_routes": total - guarded,
        "ratio": round(guarded / total, 4) if total else 0.0,
    }


def unknown_permission_problems(rows: list[dict]) -> list[str]:
    """检查已挂权限码是否都在动作目录内（未知码 = 永远不会匹配）。"""
    from app.core.permission_catalog import get_catalog

    catalog = get_catalog()
    problems = []
    seen = set()
    for row in rows:
        for perm in row["permissions"]:
            if perm in seen:
                continue
            seen.add(perm)
            if not catalog.is_known(perm):
                problems.append(f"未知动作权限码 {perm}（路由 {row['path']}）")
    return problems


def compare(current: dict, baseline: dict) -> list[str]:
    """棘轮判定：guarded 不降、unguarded 不升。"""
    problems: list[str] = []
    base_guarded = int(baseline.get("guarded_routes", 0))
    if int(current.get("guarded_routes", 0)) < base_guarded:
        problems.append(
            f"已挂守卫路由数下降: {current.get('guarded_routes')} < 基线 {base_guarded}"
        )
    base_unguarded = baseline.get("unguarded_routes")
    if base_unguarded is None:
        base_unguarded = int(baseline.get("total_routes", 0)) - base_guarded
    if int(current.get("unguarded_routes", 0)) > int(base_unguarded):
        problems.append(
            f"未覆盖路由数上升: {current.get('unguarded_routes')} > 基线 {base_unguarded}"
            "（新路由请加 Depends(require_action(...))，或 --update-baseline 并说明理由）"
        )
    return problems


def load_baseline(path: Path = BASELINE) -> dict:
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="动作权限守卫覆盖率门禁")
    parser.add_argument("--json", action="store_true", help="JSON 输出")
    parser.add_argument("--update-baseline", action="store_true", help="把当前统计写回基线")
    args = parser.parse_args(argv)

    from app.main import app

    rows = scan_routes(app)
    current = summarize(rows)
    problems = unknown_permission_problems(rows)

    if args.update_baseline:
        payload = {
            "_comment": "动作守卫覆盖棘轮基线：guarded 只增、unguarded 只减。"
                        "生成：cd backend && python ../scripts/check_action_coverage.py --update-baseline",
            **current,
        }
        BASELINE.parent.mkdir(parents=True, exist_ok=True)
        BASELINE.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8")
        if args.json:
            print(json.dumps({"updated": True, **current}, ensure_ascii=False))
        else:
            print(f"已更新基线: {BASELINE}  guarded={current['guarded_routes']}/{current['total_routes']}")
        return 0

    problems.extend(compare(current, load_baseline()))
    if args.json:
        print(json.dumps({"ok": not problems, **current, "problems": problems},
                         ensure_ascii=False, indent=2))
    else:
        print(
            f"动作守卫覆盖: 已挂 {current['guarded_routes']}/{current['total_routes']} 路由 "
            f"({current['ratio'] * 100:.2f}%)，未覆盖 {current['unguarded_routes']}"
        )
        for problem in problems:
            print("  ✗ " + problem)
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
