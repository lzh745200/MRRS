# -*- coding: utf-8 -*-
"""账号包部署前置检查脚本单测：未配置夹具 / 已配置夹具 / 阻断与警告分级。"""

import importlib.util
import sys
from types import SimpleNamespace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _load():
    name = "check_account_package_readiness_t"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "scripts" / "check_account_package_readiness.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _settings(**overrides):
    base = dict(
        ACCOUNT_PACKAGE_ENABLED=True,
        ACCOUNT_PACKAGE_PUBKEY="",
        ACCOUNT_PACKAGE_MIN_PASSWORD=12,
        ACCOUNT_PACKAGE_KDF_ITERATIONS=600000,
        ACCOUNT_PACKAGE_TTL_DAYS=7,
        ACCOUNT_PACKAGE_CREDENTIAL_VALID_DAYS=30,
        ACCOUNT_PACKAGE_MAX_ATTEMPTS=5,
        ACCOUNT_PACKAGE_ALLOW_UNSIGNED=False,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


READY_KEY = {"ready": True, "source": "runtime", "fingerprint": "AB12-CD34"}
PUB = "aa" * 32


def _eval(module, settings, key_info_fn=None, **kwargs):
    key_info_fn = key_info_fn or (lambda create: dict(READY_KEY))
    params = dict(
        settings_obj=settings,
        signing_key_info_fn=key_info_fn,
        package_dir="D:/pkgs/account_packages",
        secrets_path="D:/data/runtime_secrets.json",
        same_disk_fn=lambda _a, _b: False,
    )
    params.update(kwargs)
    return module.evaluate(**params)


def test_configured_fixture_all_green():
    module = _load()
    report = _eval(module, _settings(ACCOUNT_PACKAGE_PUBKEY=PUB))
    assert report["ready"] is True
    assert report["exit_code"] == 0
    assert report["blocking"] == 0 and report["warnings"] == 0
    assert report["fingerprints"] and report["fingerprints"][0].count("-") == 7
    assert all(item["status"] == "OK" for item in report["checks"])


def test_unconfigured_fixture_warns_but_not_blocking():
    module = _load()
    report = _eval(
        module, _settings(),
        key_info_fn=lambda create: {"ready": False, "source": "none", "fingerprint": ""},
        same_disk_fn=lambda _a, _b: True,
    )
    assert report["ready"] is True
    assert report["exit_code"] == 1
    assert report["blocking"] == 0
    assert report["warnings"] >= 3
    statuses = {item["item"]: item["status"] for item in report["checks"]}
    assert statuses["signing_key"] == "WARN"
    assert statuses["trusted_pubkeys"] == "WARN"
    assert statuses["key_disk_isolation"] == "WARN"


def test_key_error_blocks():
    module = _load()

    def boom(create):
        raise RuntimeError("bad key")

    report = _eval(module, _settings(), key_info_fn=boom)
    assert report["ready"] is False and report["exit_code"] == 2
    statuses = {item["item"]: item["status"] for item in report["checks"]}
    assert statuses["signing_key"] == "BLOCK"


def test_disabled_blocks():
    module = _load()
    report = _eval(module, _settings(ACCOUNT_PACKAGE_ENABLED=False))
    assert report["exit_code"] == 2
    statuses = {item["item"]: item["status"] for item in report["checks"]}
    assert statuses["ACCOUNT_PACKAGE_ENABLED"] == "BLOCK"


def test_invalid_pubkey_blocks():
    module = _load()
    report = _eval(module, _settings(ACCOUNT_PACKAGE_PUBKEY="not-hex"))
    assert report["exit_code"] == 2
    statuses = {item["item"]: item["status"] for item in report["checks"]}
    assert statuses["trusted_pubkeys"] == "BLOCK"


def test_env_key_skips_disk_isolation_check():
    module = _load()
    info = lambda create: {"ready": True, "source": "env", "fingerprint": "X"}
    report = _eval(module, _settings(), key_info_fn=info, same_disk_fn=lambda _a, _b: True)
    statuses = {item["item"]: item["status"] for item in report["checks"]}
    assert statuses["key_disk_isolation"] == "OK"


def test_policy_thresholds():
    module = _load()
    report = _eval(module, _settings(
        ACCOUNT_PACKAGE_MIN_PASSWORD=6,
        ACCOUNT_PACKAGE_KDF_ITERATIONS=50000,
        ACCOUNT_PACKAGE_TTL_DAYS=0,
        ACCOUNT_PACKAGE_CREDENTIAL_VALID_DAYS=0,
        ACCOUNT_PACKAGE_MAX_ATTEMPTS=0,
        ACCOUNT_PACKAGE_ALLOW_UNSIGNED=True,
    ))
    statuses = {item["item"]: item["status"] for item in report["checks"]}
    assert statuses["password_policy"] == "BLOCK"
    assert statuses["kdf_iterations"] == "BLOCK"
    assert statuses["package_ttl"] == "BLOCK"
    assert statuses["credential_validity"] == "BLOCK"
    assert statuses["attempt_lockout"] == "WARN"
    assert statuses["allow_unsigned"] == "WARN"

    report2 = _eval(module, _settings(
        ACCOUNT_PACKAGE_MIN_PASSWORD=10,
        ACCOUNT_PACKAGE_KDF_ITERATIONS=200000,
        ACCOUNT_PACKAGE_TTL_DAYS=90,
        ACCOUNT_PACKAGE_CREDENTIAL_VALID_DAYS=120,
    ))
    statuses2 = {item["item"]: item["status"] for item in report2["checks"]}
    assert statuses2["password_policy"] == "WARN"
    assert statuses2["kdf_iterations"] == "WARN"
    assert statuses2["package_ttl"] == "WARN"
    assert statuses2["credential_validity"] == "WARN"


def test_main_json_and_text(monkeypatch, capsys):
    module = _load()
    monkeypatch.setattr(module, "real_inputs", lambda: dict(
        settings_obj=_settings(ACCOUNT_PACKAGE_PUBKEY=PUB),
        signing_key_info_fn=lambda create: dict(READY_KEY),
        package_dir="D:/pkgs",
        secrets_path="D:/data/runtime_secrets.json",
        same_disk_fn=lambda _a, _b: False,
    ))
    assert module.main(["--json"]) == 0
    data = capsys.readouterr().out
    assert '"ready": true' in data
    assert module.main([]) == 0
    text = capsys.readouterr().out
    assert "结论：阻断 0" in text
    assert "签名私钥可用" in text


def test_real_inputs_returns_paths():
    module = _load()
    inputs = module.real_inputs()
    assert inputs["settings_obj"] is not None
    assert callable(inputs["signing_key_info_fn"])
    assert inputs["package_dir"] and inputs["secrets_path"]
