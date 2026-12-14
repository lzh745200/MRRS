"""麒麟（Linux）签发账户包"服务器错误"修复的回归测试。

覆盖 2026-12-14 的四处改动：
1. 签发链路异常收敛（密钥生成 / 封装 / 写盘 / 自检 / 落库 / 指纹），不再冒泡裸 500；
2. `/can-issue` 前置自检（数据目录可写性）与 `/signing-keys` 兜底；
3. 审计写入失败不阻断签发；
4. Linux 机器码稳定性（MAC 随机时改用 machine-id / product_uuid）；
5. 备份列表对"DB 有记录、文件已缺失"的健壮性。
"""
from __future__ import annotations

import builtins
import io as _io
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core import account_package_keys
from app.core.account_package import AccountPackageError
from app.services import account_package_service as svc_mod
from app.services.account_package_service import (
    AccountPackageBusinessError,
    AccountPackageService,
    _commit_or_fail,
    _inspect_or_fail,
    _safe_fingerprint,
    _seal_or_fail,
    _write_or_fail,
)
from app.services.machine_code_service import MachineCodeService


# ───────────────────────── 1. 密钥生成异常收敛 ─────────────────────────


def test_local_private_key_wraps_keypair_failure(monkeypatch):
    """密码学库/熵源异常必须转成可读的 AP_SIGNING_MISSING，而不是裸 500。

    必须同时清掉「环境变量私钥」与「已持久化私钥」两条前置短路分支，
    否则同进程内先跑过的用例会留下持久化密钥，本用例永远走不到生成分支
    （顺序相关的假绿/假红）。
    """
    monkeypatch.setattr(
        account_package_keys, "generate_keypair",
        lambda: (_ for _ in ()).throw(RuntimeError("no entropy")),
    )
    monkeypatch.setattr(
        account_package_keys.settings, "ACCOUNT_PACKAGE_SIGNING_KEY", "", raising=False
    )
    monkeypatch.setattr(
        account_package_keys.runtime_secrets, "get_secret", lambda *a, **k: ""
    )
    with pytest.raises(account_package_keys.AccountPackageKeyError) as exc:
        account_package_keys.local_private_key(create=True)
    assert "签发密钥" in str(exc.value)


# ───────────────────────── 1b. bcrypt 二次初始化防护 ─────────────────────────


def test_bcrypt_impl_prefers_module_level(monkeypatch):
    """模块级已导入对象必须优先，避免函数内 import 重新初始化 PyO3 扩展。"""
    import app.core.security as sec

    sentinel = object()
    monkeypatch.setattr(sec, "_bcrypt", sentinel, raising=False)
    assert sec._bcrypt_impl() is sentinel


def _clear_bcrypt_layers(monkeypatch, sec):
    """清掉全部三层 bcrypt 来源（模块级 / builtins 缓存 / sys.modules）。"""
    import builtins
    import sys

    monkeypatch.delattr(sec, "_bcrypt", raising=False)
    monkeypatch.delattr(builtins, sec._BCRYPT_CACHE_KEY, raising=False)
    monkeypatch.delitem(sys.modules, "bcrypt", raising=False)


def test_bcrypt_impl_prefers_builtins_cache(monkeypatch):
    """模块被重新导入、sys.modules 已清空时，必须复用 builtins 进程级缓存。

    这是麒麟/测试隔离场景下「签发账户包提示服务器错误」的核心回归：
    复用缓存可避免 PyO3 扩展二次初始化。
    """
    import sys

    import app.core.security as sec

    monkeypatch.delattr(sec, "_bcrypt", raising=False)
    monkeypatch.delitem(sys.modules, "bcrypt", raising=False)
    sentinel = object()
    monkeypatch.setattr(sec, "_BCRYPT_CACHE_KEY", "_mrrs_bcrypt_module")
    import builtins

    monkeypatch.setattr(builtins, "_mrrs_bcrypt_module", sentinel, raising=False)
    assert sec._bcrypt_impl() is sentinel


def test_bcrypt_impl_falls_back_to_sys_modules(monkeypatch):
    """模块级与 builtins 缓存都缺失、但 sys.modules 仍有时，直接复用，不再触发 import。"""
    import sys

    import app.core.security as sec

    _clear_bcrypt_layers(monkeypatch, sec)
    sentinel = object()
    monkeypatch.setitem(sys.modules, "bcrypt", sentinel)
    assert sec._bcrypt_impl() is sentinel


def test_bcrypt_impl_raises_diagnostic_when_unavailable(monkeypatch):
    """三层皆无时抛可诊断错误（含模块级失败原因），而不是裸 PyO3 ImportError。"""
    import app.core.security as sec

    _clear_bcrypt_layers(monkeypatch, sec)
    monkeypatch.setattr(sec, "_bcrypt_import_error", ImportError("boom"), raising=False)
    with pytest.raises(RuntimeError) as exc:
        sec._bcrypt_impl()
    assert "bcrypt 模块不可用" in str(exc.value)
    assert "ImportError: boom" in str(exc.value)

    # 无模块级失败原因时也要给出可读提示
    monkeypatch.setattr(sec, "_bcrypt_import_error", None, raising=False)
    with pytest.raises(RuntimeError) as exc2:
        sec._bcrypt_impl()
    assert "sys.modules 中不存在且无法重新导入" in str(exc2.value)


def test_bcrypt_impl_no_recursion_on_double_init(monkeypatch):
    """回归：三层皆无时**不得**再执行 `import bcrypt`（会触发 PyO3 二次初始化）。"""
    import builtins

    import app.core.security as sec

    _clear_bcrypt_layers(monkeypatch, sec)
    real_import = builtins.__import__
    called = []

    def guard(name, *a, **k):
        if name == "bcrypt" or name.startswith("bcrypt."):
            called.append(name)
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", guard)
    with pytest.raises(RuntimeError):
        sec._bcrypt_impl()
    assert called == [], f"不应再触发 bcrypt 导入，实际: {called}"


# ───────────────────────── 2. 签发链路异常收敛 ─────────────────────────


def test_seal_or_fail_maps_unexpected_error(monkeypatch):
    monkeypatch.setattr(svc_mod, "seal_package", lambda *a, **k: (_ for _ in ()).throw(ValueError("crypto down")))
    with pytest.raises(AccountPackageBusinessError) as exc:
        _seal_or_fail({"package_id": "x"}, "passw0rd-pass", "ab" * 32)
    assert exc.value.code == "AP_CRYPTO_ERROR"
    assert exc.value.status == 500


def test_seal_or_fail_reraises_business_error(monkeypatch):
    def _boom(*a, **k):
        raise AccountPackageError("账号包必须设置导入口令")

    monkeypatch.setattr(svc_mod, "seal_package", _boom)
    with pytest.raises(AccountPackageError):
        _seal_or_fail({}, "", "ab" * 32)


def test_write_or_fail_maps_oserror(tmp_path):
    target = tmp_path / "sub" / "pkg.apkg"
    target.parent.mkdir(parents=True, exist_ok=True)
    # 目录不可写：用已存在的目录冒充文件路径，触发 OSError
    with pytest.raises(AccountPackageBusinessError) as exc:
        _write_or_fail(tmp_path, b"raw")  # 目标是目录 → IsADirectoryError(OSError)
    assert exc.value.code == "AP_IO_ERROR"
    assert "写入权限" in str(exc.value) or "磁盘空间" in str(exc.value)


def test_inspect_or_fail_maps_unexpected_error(monkeypatch):
    monkeypatch.setattr(svc_mod, "inspect_package", lambda raw: (_ for _ in ()).throw(KeyError("head")))
    with pytest.raises(AccountPackageBusinessError) as exc:
        _inspect_or_fail(b"raw")
    assert exc.value.code == "AP_BAD_PACKAGE"


def test_inspect_or_fail_reraises_account_package_error(monkeypatch):
    def _boom(raw):
        raise AccountPackageError("不是账号开通包")

    monkeypatch.setattr(svc_mod, "inspect_package", _boom)
    with pytest.raises(AccountPackageError):
        _inspect_or_fail(b"raw")


def test_commit_or_fail_maps_db_error():
    class _DB:
        def add(self, _record):
            return None

        def commit(self):  # safe_commit 内部调用
            raise RuntimeError("database is locked")

        def rollback(self):
            return None

    with pytest.raises(AccountPackageBusinessError) as exc:
        _commit_or_fail(_DB(), object())
    assert exc.value.code == "AP_DB_ERROR"


def test_safe_fingerprint_variants(monkeypatch):
    assert _safe_fingerprint("") == ""
    assert _safe_fingerprint(None) == ""
    assert _safe_fingerprint("zz") == ""  # 非法公钥 → 空串，不阻断签发
    real = account_package_keys.key_fingerprint("ab" * 32)
    assert _safe_fingerprint("ab" * 32) == real


# ───────────────────────── 3. API 层兜底 ─────────────────────────


def test_probe_package_dir_writable_ok_and_fail(tmp_path, monkeypatch):
    from app.api.v1 import account_package as api_mod

    monkeypatch.setattr(AccountPackageService, "package_dir", classmethod(lambda cls: tmp_path))
    ok, detail = api_mod._probe_package_dir_writable()
    assert ok is True and detail == ""

    def _boom(cls):
        raise PermissionError("read-only file system")

    monkeypatch.setattr(AccountPackageService, "package_dir", classmethod(_boom))
    ok, detail = api_mod._probe_package_dir_writable()
    # W1-T8：异常类名/文本不得出站，只给固定文案
    assert ok is False and "详见服务端日志" in detail
    assert "PermissionError" not in detail and "read-only" not in detail


def test_can_issue_reports_unwritable_dir(tmp_path, monkeypatch):
    from app.api.v1 import account_package as api_mod

    def _boom(cls):
        raise PermissionError("read-only file system")

    monkeypatch.setattr(AccountPackageService, "package_dir", classmethod(_boom))
    ok, _detail = api_mod._probe_package_dir_writable()
    assert ok is False


def test_signing_keys_endpoint_never_500(monkeypatch):
    """签发密钥信息读取失败时，接口必须返回 ready=False 的可诊断数据，而不是 500。

    直接调用端点函数并断言返回体契约（端点鉴权由集成测试覆盖）。
    """
    from app.api.v1 import account_package as api_mod

    monkeypatch.setattr(
        api_mod.account_package_keys,
        "signing_key_info",
        lambda **k: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    monkeypatch.setattr(
        api_mod.account_package_keys,
        "trusted_key_info",
        lambda: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    response = api_mod.account_package_signing_keys(_current_user=None)
    payload = response["data"] if isinstance(response, dict) and "data" in response else response
    assert payload["ready"] is False
    assert payload["source"] == "none"
    assert payload["public_key"] == ""
    assert payload["trusted_keys"] == []
    assert "详见服务端日志" in payload["error"]
    assert "RuntimeError" not in payload["error"] and "boom" not in payload["error"]


# ───────────────────────── 4. Linux 机器码稳定性 ─────────────────────────


def test_mac_is_random_detection(monkeypatch):
    import uuid as _uuid

    monkeypatch.setattr(_uuid, "getnode", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    assert MachineCodeService._mac_is_random() is True

    monkeypatch.setattr(_uuid, "getnode", lambda: 0x010000000000)  # 多播位置位
    assert MachineCodeService._mac_is_random() is True

    monkeypatch.setattr(_uuid, "getnode", lambda: 0x001122334455)
    assert MachineCodeService._mac_is_random() is False


def test_collect_linux_stable_ids(monkeypatch):
    import platform as _platform

    monkeypatch.setattr(_platform, "system", lambda: "Windows")
    assert MachineCodeService._collect_linux_stable_ids() == []

    monkeypatch.setattr(_platform, "system", lambda: "Linux")
    files = {
        "/etc/machine-id": "abc123\n",
        "/sys/class/dmi/id/product_uuid": "UUID-1\n",
    }

    def _fake_open(path, *a, **k):
        if path in files:
            return _io.StringIO(files[path])
        raise FileNotFoundError(path)

    monkeypatch.setattr(builtins, "open", _fake_open)
    ids = MachineCodeService._collect_linux_stable_ids()
    assert ids == ["machine-id:abc123", "product-uuid:UUID-1"]

    # 两个来源都不可读 → 空列表
    def _all_missing(path, *a, **k):
        raise FileNotFoundError(path)

    monkeypatch.setattr(builtins, "open", _all_missing)
    assert MachineCodeService._collect_linux_stable_ids() == []


def test_get_machine_code_prefers_stable_ids_when_mac_random(monkeypatch):
    import platform as _platform
    import uuid as _uuid

    monkeypatch.setattr(_platform, "system", lambda: "Linux")
    monkeypatch.setattr(_uuid, "getnode", lambda: 0x010000000000)  # 随机 MAC
    monkeypatch.setattr(MachineCodeService, "_collect_wmic_info", staticmethod(lambda: []))
    monkeypatch.setattr(MachineCodeService, "_get_computer_name", staticmethod(lambda: "kylin-host"))
    monkeypatch.setattr(
        MachineCodeService,
        "_collect_linux_stable_ids",
        staticmethod(lambda: ["machine-id:stable-1"]),
    )
    monkeypatch.setattr(MachineCodeService, "_cached_machine_code", None)
    code = MachineCodeService.get_machine_code()
    import hashlib

    assert code == hashlib.sha256("machine-id:stable-1|kylin-host".encode()).hexdigest()


def test_get_machine_code_falls_back_to_mac_when_no_stable_ids(monkeypatch):
    import platform as _platform
    import uuid as _uuid

    monkeypatch.setattr(_platform, "system", lambda: "Linux")
    monkeypatch.setattr(_uuid, "getnode", lambda: 0x010000000000)
    monkeypatch.setattr(MachineCodeService, "_collect_wmic_info", staticmethod(lambda: []))
    monkeypatch.setattr(MachineCodeService, "_get_computer_name", staticmethod(lambda: "kylin-host"))
    monkeypatch.setattr(MachineCodeService, "_collect_linux_stable_ids", staticmethod(lambda: []))
    monkeypatch.setattr(MachineCodeService, "_cached_machine_code", None)
    code = MachineCodeService.get_machine_code()
    assert len(code) == 64  # 仍能产出机器码（退化为 MAC+主机名）


def test_get_machine_code_keeps_mac_when_stable(monkeypatch):
    import platform as _platform
    import uuid as _uuid

    monkeypatch.setattr(_platform, "system", lambda: "Linux")
    monkeypatch.setattr(_uuid, "getnode", lambda: 0x001122334455)
    monkeypatch.setattr(MachineCodeService, "_collect_wmic_info", staticmethod(lambda: []))
    monkeypatch.setattr(MachineCodeService, "_get_computer_name", staticmethod(lambda: "kylin-host"))
    monkeypatch.setattr(MachineCodeService, "_cached_machine_code", None)
    code = MachineCodeService.get_machine_code()
    import hashlib

    mac = MachineCodeService._get_mac_address()
    assert code == hashlib.sha256(f"{mac}|kylin-host".encode()).hexdigest()


# ───────────────────────── 5. 备份缺失文件健壮性 ─────────────────────────


def test_check_database_included_missing_file(tmp_path):
    from app.api.v1.system import backup as backup_mod

    assert backup_mod._check_database_included(str(tmp_path / "nope.zip"), False) is None


def test_check_database_included_real_zip(tmp_path):
    from app.api.v1.system import backup as backup_mod

    good = tmp_path / "b.zip"
    with zipfile.ZipFile(good, "w") as zf:
        zf.writestr("data/rural_revitalization.db", b"x")
    assert backup_mod._check_database_included(str(good), False) is True

    bad = tmp_path / "c.zip"
    with zipfile.ZipFile(bad, "w") as zf:
        zf.writestr("other.txt", b"x")
    assert backup_mod._check_database_included(str(bad), False) is False


# ───────────────────────── 6. 端点级分支（can-issue / 签发审计） ─────────────────────────


def _superuser():
    return SimpleNamespace(id=1, username="admin", role="super_admin", is_superuser=True)


def test_can_issue_reports_unknown_key_error(monkeypatch):
    """读取密钥信息抛未知异常时，接口必须给出可诊断原因而不是 500。"""
    from app.api.v1 import account_package as api_mod

    monkeypatch.setattr(api_mod.settings, "ACCOUNT_PACKAGE_ENABLED", True, raising=False)
    monkeypatch.setattr(
        api_mod.account_package_keys,
        "signing_key_info",
        lambda **k: (_ for _ in ()).throw(RuntimeError("crypto lib missing")),
    )
    payload = api_mod.account_package_can_issue(current_user=_superuser())["data"]
    assert payload["can_issue"] is False
    assert payload["reason_code"] == "AP_SIGNING_MISSING"
    assert "详见服务端日志" not in payload["reason"]  # 密钥不可用走固定文案
    assert "RuntimeError" not in payload["reason"] and "crypto lib missing" not in payload["reason"]
    assert "写入权限" in payload["reason"]


def test_can_issue_reports_unwritable_dir_reason(monkeypatch):
    """数据目录不可写时，reason_code 必须是可操作的 AP_IO_ERROR。"""
    from app.api.v1 import account_package as api_mod

    def _boom(cls):
        raise PermissionError("read-only file system")

    monkeypatch.setattr(api_mod.settings, "ACCOUNT_PACKAGE_ENABLED", True, raising=False)
    monkeypatch.setattr(AccountPackageService, "package_dir", classmethod(_boom))
    payload = api_mod.account_package_can_issue(current_user=_superuser())["data"]
    assert payload["can_issue"] is False
    assert payload["package_dir_writable"] is False
    assert payload["reason_code"] == "AP_IO_ERROR"
    assert "数据目录不可写" in payload["reason"]
    assert "PermissionError" not in payload["reason"] and "read-only" not in payload["reason"]


def test_export_audit_failure_does_not_break_issuance(monkeypatch):
    """审计写入失败不得让"已成功签发"变成 500（否则会误导管理员重签并留下孤儿包）。"""
    from app.api.v1 import account_package as api_mod

    monkeypatch.setattr(
        AccountPackageService, "attempt_subject", staticmethod(lambda kind, ident: "subj")
    )
    monkeypatch.setattr(
        AccountPackageService, "check_attempt_allowed", lambda self, key, **kw: None
    )
    monkeypatch.setattr(AccountPackageService, "record_attempt_success", lambda self, key: None)
    monkeypatch.setattr(
        AccountPackageService,
        "export_package",
        lambda self, **kw: {
            "package_id": kw["package_id"],
            "accounts": [],
            "signer_fingerprint": "AABB",
            "authorization": {},
        },
    )
    monkeypatch.setattr(
        api_mod.AuditLogger,
        "log",
        lambda **kw: (_ for _ in ()).throw(RuntimeError("audit db down")),
    )

    body = api_mod.ExportAccountPackageRequest(
        organization_code="520000",
        target_machine_code="MACHINE-CODE-0001",
        package_password="Abcd1234efgh",
        grants={"dashboard": "operate"},
    )
    result = api_mod.export_account_package(body, _superuser(), None)
    assert result["data"]["signer_fingerprint"] == "AABB"


def test_collect_linux_stable_ids_skips_empty_values(monkeypatch):
    """machine-id / product_uuid 读到空内容时必须跳过，不能产出空标识。"""
    import platform as _platform

    monkeypatch.setattr(_platform, "system", lambda: "Linux")
    files = {
        "/etc/machine-id": "   \n",  # 只有空白 → 视为空
        "/var/lib/dbus/machine-id": "fallback-1\n",
        "/sys/class/dmi/id/product_uuid": "\n",
    }

    def _fake_open(path, *a, **k):
        if path in files:
            return _io.StringIO(files[path])
        raise FileNotFoundError(path)

    monkeypatch.setattr(builtins, "open", _fake_open)
    assert MachineCodeService._collect_linux_stable_ids() == ["machine-id:fallback-1"]


def test_get_computer_name_variants(monkeypatch):
    import platform as _platform

    monkeypatch.setattr(_platform, "node", lambda: "kylin-host")
    assert MachineCodeService._get_computer_name() == "kylin-host"

    monkeypatch.setattr(_platform, "node", lambda: "")
    assert MachineCodeService._get_computer_name() is None


def test_get_machine_code_without_mac_and_name(monkeypatch):
    """MAC 取不到、主机名为空时仍要产出稳定格式的机器码（不抛异常）。"""
    import platform as _platform

    monkeypatch.setattr(_platform, "system", lambda: "Linux")
    monkeypatch.setattr(MachineCodeService, "_collect_wmic_info", staticmethod(lambda: []))
    monkeypatch.setattr(MachineCodeService, "_get_mac_address", staticmethod(lambda: None))
    monkeypatch.setattr(MachineCodeService, "_get_computer_name", staticmethod(lambda: None))
    monkeypatch.setattr(MachineCodeService, "_cached_machine_code", None)
    code = MachineCodeService.get_machine_code()
    assert len(code) == 64

    # 全部来源皆空 → 兜底随机 UUID，仍是 64 位十六进制
    monkeypatch.setattr(MachineCodeService, "_cached_machine_code", None)
    monkeypatch.setattr(
        MachineCodeService, "_collect_wmic_info", staticmethod(lambda: [])
    )
    assert len(MachineCodeService.get_machine_code()) == 64


def test_list_backups_unreadable_file_degrades(tmp_path, monkeypatch):
    """文件存在但读取失败时必须降级为未加密，且不得让整个列表 500。"""
    import asyncio
    import builtins as _builtins
    from datetime import datetime

    from app.api.v1.system import backup as backup_mod

    target = tmp_path / "boom.zip"
    target.write_bytes(b"x")
    record = SimpleNamespace(
        backup_id="b1",
        file_name="boom.zip",
        file_path=str(target),
        file_size=1,
        description="d",
        created_at=datetime(2026, 1, 1),
        backup_type="manual",
    )
    monkeypatch.setattr(
        backup_mod,
        "get_backup_service",
        lambda db: SimpleNamespace(list_backups=lambda: [record]),
    )
    real_open = _builtins.open

    def _fake_open(path, *a, **k):
        if str(path) == str(target):
            raise PermissionError("denied")
        return real_open(path, *a, **k)

    monkeypatch.setattr(_builtins, "open", _fake_open)

    result = asyncio.run(
        backup_mod.list_backups(request=SimpleNamespace(), db=None, operator="test")
    )
    payload = result["data"] if isinstance(result, dict) and "data" in result else result
    item = payload["items"][0]
    assert item["is_encrypted"] is False
    assert item["exists"] is True
    assert item["database_included"] is None  # 读取失败 → 未知，不抛异常
