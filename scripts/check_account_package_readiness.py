# -*- coding: utf-8 -*-
"""账号开通包部署前置检查（2.4）。

把"代码支持账号包"变成"现场可以开通"：只读检查配置与密钥落盘位置，输出实施清单。

## 检查项

1. ``ACCOUNT_PACKAGE_ENABLED`` 是否开启（关闭=阻断）；
2. 签发私钥是否可用（未配置=警告：首次使用自动生成；格式非法=阻断）；
3. 预置信任公钥格式与指纹（未配置=警告：首次导入人工核对指纹；非法=阻断）；
4. 私钥落盘位置与账号包输出目录是否同盘（同盘=警告）；
5. 口令策略：最小口令长度 / KDF 迭代次数 / 包有效期 / 凭据有效期 / 失败锁定；
6. ``ACCOUNT_PACKAGE_ALLOW_UNSIGNED`` 空壳配置提示（无消费方）。

## 退出码

- ``0``：全部通过（无阻断、无警告）
- ``1``：有警告但无阻断（可开通，建议按清单处理）
- ``2``：存在阻断项（不可开通）

用法::

    python scripts/check_account_package_readiness.py
    python scripts/check_account_package_readiness.py --json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_KEY_SPLIT_RE = re.compile(r"[\s,;]+")

OK = "OK"
WARN = "WARN"
BLOCK = "BLOCK"


def _check(checks: List[Dict[str, str]], key: str, status: str, detail: str) -> None:
    checks.append({"item": key, "status": status, "detail": detail})


def same_drive(first: str | Path, second: str | Path) -> bool:
    """两个路径是否位于同一磁盘/挂载点（Windows 比较盘符，POSIX 比较 drive）。"""
    a = str(Path(first).resolve().anchor or Path(first).anchor).upper()
    b = str(Path(second).resolve().anchor or Path(second).anchor).upper()
    return bool(a) and a == b


def _int_setting(settings_obj: Any, name: str, default: int) -> int:
    try:
        return int(getattr(settings_obj, name, default))
    except (TypeError, ValueError):
        return default


def evaluate(
    settings_obj: Any,
    *,
    signing_key_info_fn: Callable[[bool], Dict[str, Any]],
    package_dir: str | Path,
    secrets_path: str | Path,
    same_disk_fn: Callable[[str | Path, str | Path], bool] = same_drive,
) -> Dict[str, Any]:
    """执行全部检查并返回结构化报告（纯函数，便于夹具测试）。"""
    checks: List[Dict[str, str]] = []

    # 1) 功能开关
    enabled = bool(getattr(settings_obj, "ACCOUNT_PACKAGE_ENABLED", True))
    if enabled:
        _check(checks, "ACCOUNT_PACKAGE_ENABLED", OK, "已开启账号开通包")
    else:
        _check(checks, "ACCOUNT_PACKAGE_ENABLED", BLOCK, "未开启：设为 true 才能签发/导入账号包")

    # 2) 签发私钥
    key_info: Dict[str, Any] = {}
    try:
        key_info = signing_key_info_fn(False) or {}
    except Exception as exc:  # noqa: BLE001 - 脚本只读诊断，任何密钥读取失败都转为阻断项
        _check(checks, "signing_key", BLOCK, f"签名私钥不可用：{exc}")
    else:
        if key_info.get("ready"):
            source = key_info.get("source") or "runtime"
            _check(
                checks, "signing_key", OK,
                f"签名私钥可用（来源 {source}，公钥指纹 {key_info.get('fingerprint', '-')}）",
            )
        else:
            _check(
                checks, "signing_key", WARN,
                "未配置 ACCOUNT_PACKAGE_SIGNING_KEY；首次使用会自动生成并持久化到 runtime_secrets.json",
            )

    # 3) 预置信任公钥
    raw_pub = str(getattr(settings_obj, "ACCOUNT_PACKAGE_PUBKEY", "") or "")
    pub_items = [item for item in _KEY_SPLIT_RE.split(raw_pub) if item]
    pub_fingerprints: List[str] = []
    if not pub_items:
        _check(
            checks, "trusted_pubkeys", WARN,
            "未预置 ACCOUNT_PACKAGE_PUBKEY；导入端首次导入需人工核对签发机指纹并确认",
        )
    else:
        from app.core.account_package_keys import key_fingerprint

        bad = [item for item in pub_items if not _HEX64_RE.match(item)]
        if bad:
            _check(checks, "trusted_pubkeys", BLOCK,
                   f"ACCOUNT_PACKAGE_PUBKEY 含非法公钥（需 64 位 hex）：{len(bad)} 个")
        else:
            pub_fingerprints = [key_fingerprint(item) for item in pub_items]
            _check(checks, "trusted_pubkeys", OK,
                   f"已预置 {len(pub_fingerprints)} 个信任公钥：{', '.join(pub_fingerprints)}")

    # 4) 密钥与账号包输出目录是否同盘
    if str(key_info.get("source") or "") == "env":
        _check(checks, "key_disk_isolation", OK, "私钥由环境变量提供，不落盘")
    elif same_disk_fn(secrets_path, package_dir):
        _check(
            checks, "key_disk_isolation", WARN,
            f"签发私钥（{secrets_path}）与账号包目录（{package_dir}）同盘；"
            "建议把私钥放在受控介质/独立盘，仅携带导出的 .apkg",
        )
    else:
        _check(checks, "key_disk_isolation", OK, "私钥与账号包目录位于不同磁盘")

    # 5) 口令与有效期策略
    min_pw = _int_setting(settings_obj, "ACCOUNT_PACKAGE_MIN_PASSWORD", 12)
    if min_pw < 8:
        _check(checks, "password_policy", BLOCK, f"ACCOUNT_PACKAGE_MIN_PASSWORD={min_pw} < 8")
    elif min_pw < 12:
        _check(checks, "password_policy", WARN, f"ACCOUNT_PACKAGE_MIN_PASSWORD={min_pw} < 12（建议 ≥12）")
    else:
        _check(checks, "password_policy", OK, f"最小口令长度 {min_pw}")

    kdf = _int_setting(settings_obj, "ACCOUNT_PACKAGE_KDF_ITERATIONS", 600000)
    if kdf < 100000:
        _check(checks, "kdf_iterations", BLOCK, f"ACCOUNT_PACKAGE_KDF_ITERATIONS={kdf} < 100000")
    elif kdf < 600000:
        _check(checks, "kdf_iterations", WARN, f"ACCOUNT_PACKAGE_KDF_ITERATIONS={kdf} < 600000（建议 ≥600000）")
    else:
        _check(checks, "kdf_iterations", OK, f"KDF 迭代次数 {kdf}")

    ttl = _int_setting(settings_obj, "ACCOUNT_PACKAGE_TTL_DAYS", 7)
    if ttl <= 0:
        _check(checks, "package_ttl", BLOCK, f"ACCOUNT_PACKAGE_TTL_DAYS={ttl} 必须 > 0")
    elif ttl > 30:
        _check(checks, "package_ttl", WARN, f"ACCOUNT_PACKAGE_TTL_DAYS={ttl} > 30（建议缩短）")
    else:
        _check(checks, "package_ttl", OK, f"账号包有效期 {ttl} 天")

    valid_days = _int_setting(settings_obj, "ACCOUNT_PACKAGE_CREDENTIAL_VALID_DAYS", 30)
    if valid_days <= 0:
        _check(checks, "credential_validity", BLOCK,
               f"ACCOUNT_PACKAGE_CREDENTIAL_VALID_DAYS={valid_days} 必须 > 0")
    elif valid_days > 90:
        _check(checks, "credential_validity", WARN,
               f"ACCOUNT_PACKAGE_CREDENTIAL_VALID_DAYS={valid_days} > 90（建议缩短）")
    else:
        _check(checks, "credential_validity", OK, f"初始凭据有效期 {valid_days} 天")

    max_attempts = _int_setting(settings_obj, "ACCOUNT_PACKAGE_MAX_ATTEMPTS", 5)
    if max_attempts <= 0:
        _check(checks, "attempt_lockout", WARN, "ACCOUNT_PACKAGE_MAX_ATTEMPTS<=0：已关闭失败锁定")
    else:
        _check(checks, "attempt_lockout", OK, f"连续失败 {max_attempts} 次锁定")

    # 6) 空壳配置提示
    if bool(getattr(settings_obj, "ACCOUNT_PACKAGE_ALLOW_UNSIGNED", False)):
        _check(
            checks, "allow_unsigned", WARN,
            "ACCOUNT_PACKAGE_ALLOW_UNSIGNED 当前无消费方（账号包始终要求签名），改 true 不会生效",
        )
    else:
        _check(checks, "allow_unsigned", OK, "未开启空壳的 ALLOW_UNSIGNED")

    blocking = sum(1 for item in checks if item["status"] == BLOCK)
    warnings = sum(1 for item in checks if item["status"] == WARN)
    exit_code = 2 if blocking else (1 if warnings else 0)
    return {
        "ready": blocking == 0,
        "exit_code": exit_code,
        "blocking": blocking,
        "warnings": warnings,
        "checks": checks,
        "fingerprints": pub_fingerprints,
        "package_dir": str(package_dir),
        "secrets_path": str(secrets_path),
    }


def real_inputs():
    """读取真实运行配置（CLI 用；单测直接测 evaluate）。"""
    os.environ.setdefault("SECRET_KEY", "account-package-readiness-secret-32!!")
    os.environ.setdefault("ENVIRONMENT", "test")
    from app.core import account_package_keys
    from app.core.config import settings
    from app.utils.paths import get_data_path, get_runtime_uploads_path

    return {
        "settings_obj": settings,
        "signing_key_info_fn": lambda create: account_package_keys.signing_key_info(create=create),
        "package_dir": get_runtime_uploads_path("account_packages"),
        "secrets_path": get_data_path("runtime_secrets.json"),
    }


def _print_text(report: Dict[str, Any]) -> None:
    icons = {OK: "✓", WARN: "!", BLOCK: "✗"}
    for item in report["checks"]:
        print(f"  {icons[item['status']]} [{item['status']}] {item['item']}: {item['detail']}")
    print(
        f"结论：阻断 {report['blocking']} / 警告 {report['warnings']} / "
        f"exit={report['exit_code']}（{'可开通' if report['ready'] else '不可开通'}）"
    )
    if report["fingerprints"]:
        print("信任公钥指纹：" + "、".join(report["fingerprints"]))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="账号开通包部署前置检查（只读）")
    parser.add_argument("--json", action="store_true", help="JSON 输出")
    args = parser.parse_args(argv)
    report = evaluate(**real_inputs())
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_text(report)
    return int(report["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
