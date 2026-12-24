#!/usr/bin/env python
"""账号开通包 F1–F12 零影响冻结门禁。

只使用标准库（ast/json/hashlib）。基线保存在
``scripts/gate_baselines/account_package_freeze.json``；唯一允许的变更白名单
是 F9 的组织通行码关闭（白名单在基线中逐函数登记原因），其余冻结面出现
diff 一律失败。基线更新必须提供 ``--update --reason``，并把评审原因写入基线。
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "scripts" / "gate_baselines" / "account_package_freeze.json"

# key -> (relative path, symbol or None = whole normalized file, allow_diff, reason)
_ITEMS: dict[str, tuple[str, Optional[str], bool, str]] = {
    "F1.ACCOUNT_PACKAGE_ROLES": ("backend/app/core/constants.py", "ACCOUNT_PACKAGE_ROLES", False, ""),
    "F2.ACCOUNT_PACKAGE_DATA_SCOPES": (
        "backend/app/core/constants.py", "ACCOUNT_PACKAGE_DATA_SCOPES", False,
    ),
    "F3.account_package_format": ("backend/app/core/account_package.py", None, False, ""),
    "F4.menus": ("backend/app/api/v1/menus.py", None, False, ""),
    "F4.permission_catalog": ("backend/app/core/permission_catalog.py", None, False, ""),
    "F4.write_route_map": ("backend/app/core/write_route_map.py", None, False, ""),
    "F4.authorization_catalog": ("backend/app/core/account_package_authz.py", None, False, ""),
    "F5.account_package_service": ("backend/app/services/account_package_service.py", None, False, ""),
    "F5.org_grant_model": ("backend/app/models/account_package.py", None, False, ""),
    "F7.grant_signing": ("backend/app/core/grant_signing.py", None, False, ""),
    "F7.account_package_keys": ("backend/app/core/account_package_keys.py", None, False, ""),
    "F8.import_api": ("backend/app/api/v1/account_package.py", None, False, ""),
    "F10.create_user_with_password_hash": (
        "backend/app/services/user_service.py", "UserService.create_user_with_password_hash", False, "",
    ),
    "F10.users_model": ("backend/app/models/user.py", None, False, ""),
    "F11.account_package_attempt_model": (
        "backend/app/models/account_package.py", "AccountPackageAttempt", False, "",
    ),
    "F12.disabled_feature_constants": (
        "backend/app/core/disabled_features.py", "FEATURE_MACHINE_CODE_ORGANIZATION", False, "",
    ),
    "F9.machine_get_machine_code": (
        "backend/app/services/machine_code_service.py", "MachineCodeService.get_machine_code", False, "",
    ),
    "F9.machine_verify_machine_code": (
        "backend/app/services/machine_code_service.py", "MachineCodeService.verify_machine_code", False, "",
    ),
    "F9.machine_verify_pass_code_hmac": (
        "backend/app/services/machine_code_service.py", "MachineCodeService.verify_pass_code_hmac", False, "",
    ),
    # 方案 §4.2 F9 唯一白名单：以下组织通行码相关函数允许定向 diff。
    "F9.machine_verify_pass_code": (
        "backend/app/services/machine_code_service.py", "MachineCodeService.verify_pass_code", True,
        "F9 白名单：组织通行码服务入口关闭，保留真实设备路径",
    ),
    "F9.machine_verify_pass_code_impl": (
        "backend/app/services/machine_code_service.py", "MachineCodeService._verify_pass_code_impl", True,
        "F9 白名单：组织码记录/ORG- 占位在第 1/2/3 级提前拒绝，设备路径不变",
    ),
    "F9.machine_self_verify_org_pass_code": (
        "backend/app/services/machine_code_service.py", "MachineCodeService.self_verify_org_pass_code", True,
        "F9 白名单：禁用 self_verify_org_pass_code，禁止 find-or-create 空码组织",
    ),
    "F9.machine_org_passcode_disabled_helper": (
        "backend/app/services/machine_code_service.py", "MachineCodeService._raise_organization_pass_code_disabled",
        True, "F9 白名单：统一抛出 403 禁用错误的新增辅助函数",
    ),
    # F6 错误码集合/冲突顺序由服务文件冻结；另用代码文本快照锁定 AP_* 集合。
    "F6.ap_codes": ("backend/app/services/account_package_service.py", "__AP_CODES__", False, ""),
    "F6.ap_codes_api": ("backend/app/api/v1/account_package.py", "__AP_CODES__", False, ""),
}


def _normal_text(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")


def _find_symbol(tree: ast.Module, dotted: str) -> ast.AST:
    nodes: list[ast.stmt] = list(tree.body)
    found: Optional[ast.AST] = None
    for part in dotted.split("."):
        found = None
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == part:
                found = node
                break
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any(isinstance(target, ast.Name) and target.id == part for target in targets):
                    found = node
                    break
        if found is None:
            raise KeyError(f"未找到冻结符号: {dotted}")
        nodes = list(getattr(found, "body", [])) if hasattr(found, "body") else []
    assert found is not None
    return found


def _ap_codes(path: Path) -> list[str]:
    tree = ast.parse(_normal_text(path), filename=str(path))
    values = {
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and re.fullmatch(r"AP_[A-Z0-9_]+", node.value)
    }
    return sorted(values)


def fingerprint(root: Path, key: str) -> str:
    relpath, symbol = _ITEMS[key][:2]
    path = root / relpath
    if symbol is None:
        raw = _normal_text(path).encode("utf-8")
    elif symbol == "__AP_CODES__":
        raw = "\n".join(_ap_codes(path)).encode("utf-8")
    else:
        tree = ast.parse(_normal_text(path), filename=str(path))
        raw = ast.dump(_find_symbol(tree, symbol), annotate_fields=True, include_attributes=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _runtime_contract() -> dict[str, Any]:
    """仅用于基线生成：记录运行期契约基线值（检查时由测试断言）。"""
    backend = str(ROOT / "backend")
    if backend not in sys.path:
        sys.path.insert(0, backend)
    from app.api.v1.menus import MENU_SECTIONS
    from app.core import constants
    from app.core.account_package import build_manifest
    from app.core.account_package_authz import get_authorization_catalog
    from app.core.permission_catalog import get_catalog
    from app.core.write_route_map import MODULE_RULES

    sample = build_manifest(
        package_id="freeze-sample", organization_code="522700",
        target_machine_code="MACHINE-SAMPLE", items=[{
            "username": "freeze", "credential_hash": "x", "role": "user", "data_scope": "org",
        }],
        created_at=None, valid_days=7,
    )
    return {
        "roles": list(constants.ACCOUNT_PACKAGE_ROLES),
        "data_scopes": list(constants.ACCOUNT_PACKAGE_DATA_SCOPES),
        "manifest_keys": sorted(sample),
        "menu_sections": [item.get("key") for item in MENU_SECTIONS],
        "catalog_version": get_authorization_catalog()["catalog_version"],
        "module_count": len(get_catalog().module_actions),
        "module_rule_count": len(MODULE_RULES),
        "module_rule_keys_sha256": hashlib.sha256(
            "\n".join(sorted(str(key) for key in MODULE_RULES)).encode("utf-8")
        ).hexdigest(),
    }


def build_baseline(root: Path = ROOT) -> dict[str, Any]:
    entries: dict[str, dict[str, Any]] = {}
    for key, spec in _ITEMS.items():
        relpath, symbol = spec[:2]
        allow_diff = spec[2] if len(spec) > 2 else False
        reason = spec[3] if len(spec) > 3 else ""
        entries[key] = {
            "path": relpath,
            "symbol": symbol,
            "sha256": fingerprint(root, key),
            "allow_diff": allow_diff,
            "reason": reason,
        }
    from datetime import datetime, timezone
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "description": "F1-F12 账号开通包零影响冻结基线；仅 F9 组织通行码白名单允许定向 diff，基线更新必须记录评审原因",
        "entries": entries,
        "runtime_contract": _runtime_contract(),
    }


def check(root: Path, baseline_path: Path) -> dict[str, Any]:
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    changed: list[dict[str, Any]] = []
    missing: list[str] = []
    whitelisted: list[dict[str, Any]] = []
    expected = baseline.get("entries") if isinstance(baseline, dict) else None
    if not isinstance(expected, dict):
        return {"ok": False, "error": "基线缺少 entries", "changed": [], "whitelisted": [], "missing": []}
    for key, item in expected.items():
        try:
            actual = fingerprint(root, key)
        except (OSError, KeyError, SyntaxError) as exc:
            missing.append(f"{key}: {exc}")
            continue
        if actual != item.get("sha256"):
            diff = {"key": key, "expected": item.get("sha256"), "actual": actual}
            if item.get("allow_diff"):
                diff["reason"] = item.get("reason", "")
                whitelisted.append(diff)
            else:
                changed.append(diff)
    newly_defined = sorted(set(_ITEMS) - set(expected))
    return {
        "ok": not changed and not missing,
        "changed": changed,
        "whitelisted": whitelisted,
        "missing": missing,
        "newly_defined": newly_defined,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="账号开通包 F1–F12 冻结门禁")
    parser.add_argument("--update", action="store_true", help="更新基线（必须同时提供 --reason）")
    parser.add_argument("--reason", default="", help="基线更新评审记录")
    parser.add_argument("--baseline", type=Path, default=BASELINE)
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)
    if args.update:
        if not args.reason.strip():
            print("拒绝更新冻结基线：必须提供 --reason 评审记录", file=sys.stderr)
            return 2
        previous: dict[str, Any] = {}
        if args.baseline.exists():
            try:
                previous = json.loads(args.baseline.read_text(encoding="utf-8"))
            except ValueError:
                previous = {}
        baseline = build_baseline(ROOT)
        reviews = list(previous.get("review_records", []))
        changed = sorted(
            key for key, item in baseline["entries"].items()
            if previous.get("entries", {}).get(key, {}).get("sha256") != item["sha256"]
        )
        reviews.append({
            "at": baseline["generated_at"], "reason": args.reason.strip(),
            "changed_entries": changed,
        })
        baseline["review_records"] = reviews
        args.baseline.parent.mkdir(parents=True, exist_ok=True)
        args.baseline.write_text(json.dumps(baseline, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"账号包冻结基线已更新: {len(baseline['entries'])} 项，评审变更 {len(changed)} 项")
        return 0

    result = check(ROOT, args.baseline)
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        if result.get("ok"):
            print(
                f"账号包冻结门禁 PASS: {len(json.loads(args.baseline.read_text(encoding='utf-8'))['entries'])} 项快照未变"
                f"，F9 白名单 diff {len(result['whitelisted'])} 项"
            )
            for diff in result["whitelisted"]:
                print(f"  白名单: {diff['key']}（{diff.get('reason', '')}）")
        else:
            if result.get("error"):
                print("FAIL: " + result["error"])
            for diff in result.get("changed", []):
                print(f"FAIL 冻结面发生变化: {diff['key']}")
            for message in result.get("missing", []):
                print(f"FAIL 冻结面不可读: {message}")
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
