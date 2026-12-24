"""权限包分级、信任签名、授予边界与加密包明文边界测试（v1.19.12 §4.1）。"""

from __future__ import annotations

import io
import json
import os
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from app.core import permission_package_trust as ppt
from app.core.grant_signing import generate_keypair, sign_payload
from app.services.permission_package_service import PermissionPackageService

NOW = datetime.now(timezone.utc).replace(microsecond=0)
KEYS = generate_keypair()
PRIV, PUB = KEYS
_ORIG_CANDIDATE_KEYS = ppt._candidate_public_keys


def _ts(delta_hours: int = 0, *, naive: bool = False) -> str:
    value = NOW + timedelta(hours=delta_hours)
    if naive:
        value = value.replace(tzinfo=None)
    return value.isoformat()


def _security(**overrides):
    sec = {
        "schema": ppt.SECURITY_SCHEMA,
        "package_id": "pkg-12345678",
        "issued_at": _ts(-1),
        "expires_at": _ts(1),
        "trust_level": "trusted",
        "source": {
            "space_id": "default",
            "user_id": 1,
            "username": "admin",
            "role": "super_admin",
            "is_superuser": True,
            "all_permissions": True,
            "permissions": [],
        },
    }
    sec.update(overrides)
    return sec


def _signed_manifest(*, security=None, version="1.3", private_key=PRIV, extra=None, sign=True):
    sec = security if security is not None else _security()
    manifest = {
        "version": version,
        "content_checksum": "sha256:abc",
        "security": sec,
        "trust_level": sec.get("trust_level") if isinstance(sec, dict) else None,
    }
    if extra:
        manifest.update(extra)
    if sign:
        manifest["signature"] = sign_payload(manifest, private_key)
    return manifest


@pytest.fixture(autouse=True)
def _trust_pub(monkeypatch):
    monkeypatch.setattr(ppt, "_candidate_public_keys", lambda: [PUB])


def _eval(manifest, now=NOW):
    return ppt.evaluate_manifest_trust(manifest, now=now)


# --------------------------------------------------------------------------
# trust 基础工具
# --------------------------------------------------------------------------


def test_trust_error_and_parse_iso():
    exc = ppt.PermissionPackageTrustError("坏包")
    assert exc.code == "trust_error"
    assert exc.status_code == 400
    assert ppt._parse_iso_datetime(None) is None
    assert ppt._parse_iso_datetime("") is None
    assert ppt._parse_iso_datetime(123) is None
    assert ppt._parse_iso_datetime("not-a-date") is None
    naive = ppt._parse_iso_datetime("2026-06-01T00:00:00")
    assert naive is not None and naive.tzinfo == timezone.utc
    aware = ppt._parse_iso_datetime("2026-06-01T08:00:00+08:00")
    assert aware == datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc)
    assert ppt._parse_iso_datetime("2026-06-01T00:00:00Z") == datetime(
        2026, 6, 1, 0, 0, tzinfo=timezone.utc
    )


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, True),
        ("", True),
        ("   ", True),
        ("*:*", True),
        ("%", True),
        ("all", True),
        ("admin:all", True),
        ("roles:write", True),
        ("foo:delete", True),
        ("foo:manage_roles", True),
        ("my-admin-view", True),
        ("system:read", False),
        ("users:view", False),
    ],
)
def test_is_high_risk_permission(value, expected):
    assert ppt.is_high_risk_permission(value) is expected


def test_build_security_metadata_variants():
    db = MagicMock()
    meta = ppt.build_security_metadata(db, None, now=NOW.replace(tzinfo=None), ttl_hours=0)
    assert meta["trust_level"] == "trusted"
    assert meta["source"]["username"] == "system"
    assert meta["source"]["all_permissions"] is True
    assert meta["source"]["user_id"] is None
    assert meta["source"]["is_superuser"] is True
    assert meta["issued_at"].startswith(NOW.replace(tzinfo=None).isoformat()[:19])
    assert meta["expires_at"].startswith((NOW.replace(tzinfo=None) + timedelta(hours=1)).isoformat()[:19])


class _FakeQuery:
    def __init__(self, rows):
        self._rows = rows

    def filter(self, *a, **k):
        return self

    def join(self, *a, **k):
        return self

    def all(self):
        return self._rows


class _FakeDB:
    def __init__(self, results):
        self._results = list(results)
        self.calls = 0

    def query(self, *cols):
        self.calls += 1
        return _FakeQuery(self._results.pop(0) if self._results else [])


def test_build_security_metadata_collects_exporter_permissions():
    exporter = SimpleNamespace(
        id=7, username="alice", role="user", is_superuser=False
    )
    db = _FakeDB(
        [
            [(None,), ("system:read",), ("  ",), ("Users:View",)],
            [],
        ]
    )
    meta = ppt.build_security_metadata(db, exporter, now=NOW)
    assert meta["source"]["all_permissions"] is False
    assert meta["source"]["permissions"] == ["system:read", "users:view"]
    assert meta["source"]["user_id"] == 7
    assert meta["source"]["username"] == "alice"

    # 导出者 id 缺失 → 不查询
    meta2 = ppt.build_security_metadata(
        _FakeDB([]),
        SimpleNamespace(id=None, username="x", role="user", is_superuser=False),
        now=NOW,
    )
    assert meta2["source"]["all_permissions"] is False

    # 角色行含提权角色 → 视为全量
    db2 = _FakeDB([[], [(1, "admin")]])
    meta3 = ppt.build_security_metadata(db2, exporter, now=NOW)
    assert meta3["source"]["all_permissions"] is True

    # 角色权限汇总含 admin:all → 视为全量
    db3 = _FakeDB([[], [(1, "custom")], [("system:read",), ("admin:all",)]])
    meta4 = ppt.build_security_metadata(db3, exporter, now=NOW)
    assert meta4["source"]["all_permissions"] is True

    # 超级管理员直接全量
    meta5 = ppt.build_security_metadata(
        MagicMock(),
        SimpleNamespace(id=1, username="root", role="super_admin", is_superuser=False),
        now=NOW,
    )
    assert meta5["source"]["all_permissions"] is True
    meta6 = ppt.build_security_metadata(
        MagicMock(),
        SimpleNamespace(id=1, username="root", role="user", is_superuser=True),
        now=NOW,
    )
    assert meta6["source"]["all_permissions"] is True


def test_sign_manifest_paths(monkeypatch):
    manifest = {"a": 1}
    sig = ppt.sign_manifest(manifest, private_key=PRIV)
    assert isinstance(sig, str) and sig

    from app.core.config import settings

    monkeypatch.setattr(settings, "PACKAGE_SIGNING_KEY", PRIV, raising=False)
    assert ppt.sign_manifest(manifest)

    import app.core.account_package_keys as apk

    monkeypatch.setattr(settings, "PACKAGE_SIGNING_KEY", "", raising=False)
    monkeypatch.setattr(apk, "local_private_key", lambda create=True: "")
    with pytest.raises(ppt.PermissionPackageTrustError) as exc_info:
        ppt.sign_manifest(manifest)
    assert exc_info.value.code == "signing_key_missing"
    assert exc_info.value.status_code == 500


def test_candidate_public_keys(monkeypatch):
    import app.core.account_package_keys as apk
    from app.core.config import settings

    monkeypatch.setattr(ppt, "_candidate_public_keys", _ORIG_CANDIDATE_KEYS)
    monkeypatch.setattr(apk, "trusted_public_keys", lambda: ["same", "same"])
    monkeypatch.setattr(settings, "PACKAGE_PUBKEY", "configured", raising=False)
    monkeypatch.setattr(settings, "PACKAGE_SIGNING_KEY", PRIV, raising=False)
    keys = ppt._candidate_public_keys()
    assert keys[0] == "same"
    assert keys.count("same") == 1
    assert "configured" in keys
    assert PUB in keys

    monkeypatch.setattr(apk, "trusted_public_keys", lambda: [])
    monkeypatch.setattr(settings, "PACKAGE_PUBKEY", "", raising=False)
    monkeypatch.setattr(settings, "PACKAGE_SIGNING_KEY", "bad-key", raising=False)
    assert ppt._candidate_public_keys() == []

    monkeypatch.setattr(settings, "PACKAGE_SIGNING_KEY", "", raising=False)
    assert ppt._candidate_public_keys() == []


def test_fail_keeps_first_error():
    result = ppt._new_result()
    ppt._fail(result, "first", "first_code", 400)
    ppt._fail(result, "second", "second_code", 403)
    assert result["error_code"] == "first_code"
    assert result["status_code"] == 400
    assert result["errors"] == ["first", "second"]


# --------------------------------------------------------------------------
# evaluate_manifest_trust 分支
# --------------------------------------------------------------------------


def test_evaluate_non_dict_and_legacy_variants():
    res = _eval(["not", "dict"])
    assert res["error_code"] == "manifest_invalid"

    res = _eval({"version": "1.0", "security": None, "signature": "sig"})
    assert res["error_code"] == "security_missing"

    res = _eval({"version": "1.3"})
    assert res["error_code"] == "downgrade_rejected"

    res = _eval({"version": "1.0", "trust_level": "trusted"})
    assert res["error_code"] == "trust_incomplete"

    res = _eval({"version": "1.0"})
    assert res["errors"] == []
    assert res["trust_level"] == "standard"
    assert any("旧版" in w for w in res["warnings"])
    assert res["trusted"] is False


def test_evaluate_security_header_failures():
    cases = [
        ({**_signed_manifest(sign=False), "security": "bad"}, "security_invalid"),
        (
            _signed_manifest(security=_security(schema="other/v1")),
            "security_schema_unsupported",
        ),
        (
            _signed_manifest(security=_security(package_id="bad id")),
            "package_id_invalid",
        ),
        (
            _signed_manifest(security=_security(package_id=None)),
            "package_id_invalid",
        ),
    ]
    for manifest, code in cases:
        res = _eval(manifest)
        assert res["error_code"] == code, res

    no_sig = _signed_manifest(sign=False)
    assert _eval(no_sig)["error_code"] == "signature_missing"

    no_checksum = _signed_manifest(sign=False, extra={"content_checksum": None})
    no_checksum["signature"] = sign_payload(no_checksum, PRIV)
    assert _eval(no_checksum)["error_code"] == "checksum_missing"


def test_evaluate_validity_failures():
    base = _signed_manifest(security=_security(issued_at=None))
    assert _eval(base)["error_code"] == "expiry_invalid"

    bad_interval = _signed_manifest(
        security=_security(issued_at=_ts(2), expires_at=_ts(1))
    )
    assert _eval(bad_interval)["error_code"] == "expiry_invalid"

    too_long = _signed_manifest(
        security=_security(issued_at=_ts(-1), expires_at=_ts(24 * 31))
    )
    assert _eval(too_long)["error_code"] == "expiry_invalid"

    future = _signed_manifest(
        security=_security(issued_at=_ts(1), expires_at=_ts(2))
    )
    assert _eval(future)["error_code"] == "issued_in_future"

    expired = _signed_manifest(
        security=_security(issued_at=_ts(-2), expires_at=_ts(-1))
    )
    assert _eval(expired)["error_code"] == "package_expired"

    # 传入 naive now 也按 UTC 处理
    ok = _signed_manifest()
    res = _eval(ok, now=NOW.replace(tzinfo=None))
    assert res["errors"] == []
    assert res["trusted"] is True


def test_evaluate_source_failures(monkeypatch):
    bad_source = _signed_manifest(security=_security(source="bad"))
    assert _eval(bad_source)["error_code"] == "source_missing"

    for source_space in (None, "", 123):
        sec = _security()
        sec["source"] = {**sec["source"], "space_id": source_space}
        assert _eval(_signed_manifest(security=sec))["error_code"] == "source_space_missing"

    sec = _security()
    sec["source"] = {**sec["source"], "space_id": "other-space"}
    assert _eval(_signed_manifest(security=sec))["error_code"] == "cross_space_rejected"

    for field, value in (
        ("username", ""),
        ("all_permissions", "yes"),
        ("permissions", "system:read"),
        ("permissions", ["ok", 1]),
    ):
        sec = _security()
        sec["source"] = {**sec["source"], field: value}
        res = _eval(_signed_manifest(security=sec))
        expected = "source_identity_missing" if field == "username" else "source_permissions_invalid"
        assert res["error_code"] == expected

    # 多个候选公钥：第一个验签失败、第二个成功（覆盖循环继续分支）
    other_priv, other_pub = generate_keypair()
    manifest = _signed_manifest(private_key=PRIV)
    monkeypatch.setattr(ppt, "_candidate_public_keys", lambda: [other_pub, PUB])
    res = _eval(manifest)
    assert res["errors"] == []
    assert res["signed"] is True


def test_evaluate_signature_invalid(monkeypatch):
    monkeypatch.setattr(ppt, "_candidate_public_keys", lambda: [])
    res = _eval(_signed_manifest())
    assert res["error_code"] == "signature_invalid"
    assert res["signed"] is False


def test_apply_manifest_trust_branches():
    # 非法声明
    r = ppt._new_result()
    ppt._apply_manifest_trust(
        r, claimed_trust="gold", declared=None, source_space="default", current_space="default"
    )
    assert r["error_code"] == "trust_level_invalid"

    # 声明不一致
    r = ppt._new_result()
    ppt._apply_manifest_trust(
        r,
        claimed_trust="trusted",
        declared="standard",
        source_space="default",
        current_space="default",
    )
    assert r["error_code"] == "trust_level_mismatch"

    # 非默认空间：受信降级为普通信任（仅 merge）
    r = ppt._new_result()
    ppt._apply_manifest_trust(
        r,
        claimed_trust="trusted",
        declared="trusted",
        source_space="space-a",
        current_space="space-a",
    )
    assert r["trust_level"] == "standard"
    assert r["trusted"] is False
    assert r["warnings"]

    # 受信声明但来源空间不是默认空间（防御性分支）
    r = ppt._new_result()
    ppt._apply_manifest_trust(
        r,
        claimed_trust="trusted",
        declared=None,
        source_space="other",
        current_space="default",
    )
    assert r["error_code"] == "trust_downgrade_rejected"
    assert r["status_code"] == 403

    # 标准信任
    r = ppt._new_result()
    ppt._apply_manifest_trust(
        r,
        claimed_trust="standard",
        declared="standard",
        source_space="default",
        current_space="default",
    )
    assert r["trust_level"] == "standard"
    assert r["trusted"] is False
    assert any("普通信任" in w for w in r["warnings"])

    # 受信声明正常生效
    r = ppt._new_result()
    ppt._apply_manifest_trust(
        r,
        claimed_trust="trusted",
        declared="trusted",
        source_space="default",
        current_space="default",
    )
    assert r["trusted"] is True


def test_evaluate_trusted_ok(monkeypatch):
    res = _eval(_signed_manifest())
    assert res["errors"] == []
    assert res["trusted"] is True
    assert res["trust_level"] == "trusted"
    assert res["source"]["space_id"] == "default"

    # 非默认空间内受信声明降为普通信任
    monkeypatch.setattr(ppt, "_current_space_id", lambda: "space-x")
    sec = _security()
    sec["source"] = {**sec["source"], "space_id": "space-x"}
    res2 = _eval(_signed_manifest(security=sec))
    assert res2["trust_level"] == "standard"
    assert any("不是默认数据空间" in w for w in res2["warnings"])

    # 标准信任声明
    monkeypatch.setattr(ppt, "_current_space_id", lambda: "default")
    sec = _security(trust_level="standard")
    res3 = _eval(_signed_manifest(security=sec))
    assert res3["trust_level"] == "standard"
    assert res3["trusted"] is False


def test_evaluate_declared_mismatch_via_manifest():
    manifest = _signed_manifest()
    manifest["trust_level"] = "standard"
    manifest["signature"] = sign_payload(manifest, PRIV)
    assert _eval(manifest)["error_code"] == "trust_level_mismatch"


# --------------------------------------------------------------------------
# validate_grant_boundaries 分支
# --------------------------------------------------------------------------


def _trust(level="standard", *, trusted=False, source=None):
    return {
        "trust_level": level,
        "trusted": trusted,
        "source": source if source is not None else {},
    }


def test_grant_boundaries_high_risk_permission_paths():
    # 普通信任 + 通配/空权限
    res = ppt.validate_grant_boundaries(
        trust_result=_trust(),
        roles_data=[
            "not-dict",
            {"name": "r", "permissions": [None, "", "*:*", "system:read"]},
        ],
        user_roles_data=[],
        user_permissions_data=[],
    )
    assert any("格式非法" in e for e in res.errors)
    assert any("禁止授予提权权限" in e for e in res.errors)

    # 受信但调用者无特权：提权权限被拒；source_all=False 子集边界
    res2 = ppt.validate_grant_boundaries(
        trust_result=_trust("trusted", trusted=True, source={"all_permissions": False, "permissions": ["System:Read"]}),
        roles_data=[{"name": "admin", "id": "r1", "permissions": ["admin:all", "system:read"]}],
        user_roles_data=[],
        user_permissions_data=[{"username": "u", "permission": "secrets:read"}],
        allow_privileged=False,
    )
    assert any("无权授予提权权限" in e for e in res2.errors)
    assert any("无权授予超级管理员角色" in e for e in res2.errors)
    assert any("不在导出者自身权限范围内" in e for e in res2.errors)

    # 受信 + 调用者有特权 + 来源全量：允许
    res3 = ppt.validate_grant_boundaries(
        trust_result=_trust("trusted", trusted=True, source={"all_permissions": True, "permissions": []}),
        roles_data=[{"name": "admin", "id": "r1", "permissions": ["admin:all"]}],
        user_roles_data=[{"username": "a", "role_name": "admin"}],
        user_permissions_data=[],
        allow_privileged=True,
    )
    assert res3.errors == ()

    # 普通信任禁止导入提权角色
    res4 = ppt.validate_grant_boundaries(
        trust_result=_trust(),
        roles_data=[{"name": "admin", "permissions": []}],
        user_roles_data=[],
        user_permissions_data=[],
    )
    assert any("普通信任权限包禁止导入提权角色" in e for e in res4.errors)


def test_grant_boundaries_role_binding_and_shapes():
    res = ppt.validate_grant_boundaries(
        trust_result=_trust(),
        roles_data=None,
        user_roles_data=[
            "not-dict",
            {"username": "a", "role_name": "super_admin"},
            {"username": "b", "role_id": "rid"},
        ],
        user_permissions_data="not-list",
    )
    assert any("普通信任权限包禁止绑定提权角色" in e for e in res.errors)

    res2 = ppt.validate_grant_boundaries(
        trust_result=_trust("trusted", trusted=True, source={"all_permissions": True}),
        roles_data=[{"name": "admin", "id": "rid"}],
        user_roles_data=[
            "not-dict",
            {"username": "a", "role_name": "admin"},
            {"username": "b", "role_id": "rid"},
        ],
        user_permissions_data=["not-dict", "bad", {"username": "u", "permission": "x"}],
        allow_privileged=False,
    )
    assert any("当前调用者无权授予超级管理员角色" in e for e in res2.errors)
    assert any("当前调用者无权授予超级管理员角色" in e and "b" in e for e in res2.errors)

    # user_permissions 非 list / 元素非 dict 均被忽略
    res3 = ppt.validate_grant_boundaries(
        trust_result=_trust(),
        roles_data=[],
        user_roles_data="bad",
        user_permissions_data=["not-dict", {"username": "u", "permission": "system:read"}],
    )
    assert res3.errors == ()

    # _collect_privileged_role_ids 非 list / 非 dict 分支
    assert ppt._collect_privileged_role_ids("bad") == set()
    assert ppt._collect_privileged_role_ids(["x", {"name": "admin", "id": "1"}]) == {"1"}


def test_grant_boundaries_legacy_paths():
    # 未开启遗留权限恢复：只提示
    res = ppt.validate_grant_boundaries(
        trust_result=_trust(),
        roles_data=[],
        user_roles_data=[],
        user_permissions_data=[],
        user_legacy_data=[{"username": "u", "role": "super_admin"}],
        apply_legacy_privileges=False,
    )
    assert res.errors == ()
    assert res.warnings

    # 非受信包开启遗留权限恢复
    res2 = ppt.validate_grant_boundaries(
        trust_result=_trust(),
        roles_data=[],
        user_roles_data=[],
        user_permissions_data=[],
        user_legacy_data=[],
        apply_legacy_privileges=True,
    )
    assert any("只有平台受信签名权限包" in e for e in res2.errors)

    # 受信但调用者无特权
    res3 = ppt.validate_grant_boundaries(
        trust_result=_trust("trusted", trusted=True, source={}),
        roles_data=[],
        user_roles_data=[],
        user_permissions_data=[],
        user_legacy_data=[],
        apply_legacy_privileges=True,
        allow_privileged=False,
    )
    assert any("当前调用者无权启用账号级遗留权限恢复" in e for e in res3.errors)

    # 受信 + 特权 + 非 list / 含非 dict 与提权账号
    res4 = ppt.validate_grant_boundaries(
        trust_result=_trust("trusted", trusted=True, source={}),
        roles_data=[],
        user_roles_data=[],
        user_permissions_data=[],
        user_legacy_data="bad",
        apply_legacy_privileges=True,
        allow_privileged=True,
    )
    assert res4.errors == ()

    res5 = ppt.validate_grant_boundaries(
        trust_result=_trust("trusted", trusted=True, source={}),
        roles_data=[],
        user_roles_data=[],
        user_permissions_data=[],
        user_legacy_data=[
            "not-dict",
            {
                "username": "u",
                "role": "super_admin",
                "permissions": "system:read,admin:all",
                "is_superuser": True,
                "data_scope": "all",
            },
        ],
        apply_legacy_privileges=True,
        allow_privileged=True,
    )
    assert res5.errors == ()

    # 受信 + 无特权遗留条目（直接调用 _check_legacy_entry 覆盖各提权拒绝分支）
    errors: list[str] = []
    ppt._check_legacy_entry(
        {
            "username": "u",
            "role": "super_admin",
            "permissions": " admin:all,",
            "is_superuser": True,
            "data_scope": "all",
        },
        errors,
        is_trusted=True,
        allow_privileged=False,
        source_all=True,
        source_perms=set(),
    )
    assert any("无权授予 super_admin 账号角色" in e for e in errors)
    assert any("无权授予超级管理员账号" in e for e in errors)
    assert any("无权授予全局数据范围" in e for e in errors)

    # source 非 dict 防御
    res6 = ppt.validate_grant_boundaries(
        trust_result={"trust_level": "standard", "trusted": False, "source": "bad"},
        roles_data=[],
        user_roles_data=[],
        user_permissions_data=[],
    )
    assert res6.errors == ()


def test_misc_helpers():
    assert ppt._normalize_perm(None) == ""
    assert ppt.source_permission_denied_message([]) == "权限包授予边界校验失败"
    assert "x" in ppt.source_permission_denied_message(["x"])
    assert len(ppt.package_id_digest("pkg-12345678")) == 32


# --------------------------------------------------------------------------
# service 分级 / 明文边界分支
# --------------------------------------------------------------------------


def _zip_bytes(manifest=None, segments=None):
    seg = {
        "roles": [],
        "user_roles": [],
        "user_permissions": [],
        "user_menus": [],
        "user_legacy": [],
        "organizations": [],
    }
    if segments:
        seg.update(segments)
    if manifest is not None:
        if isinstance(manifest, dict) and "content_checksum" not in manifest:
            manifest["content_checksum"] = PermissionPackageService._calculate_content_checksum(seg)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        if manifest is not None:
            zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("data/roles.json", json.dumps(seg["roles"]))
        zf.writestr("data/user_roles.json", json.dumps(seg["user_roles"]))
        zf.writestr("data/user_permissions.json", json.dumps(seg["user_permissions"]))
        zf.writestr("data/user_menus.json", json.dumps(seg["user_menus"]))
        zf.writestr("data/user_legacy.json", json.dumps(seg["user_legacy"]))
        zf.writestr("data/organizations.json", json.dumps(seg["organizations"]))
    return buf.getvalue()


def _write(path: Path, data: bytes) -> str:
    path.write_bytes(data)
    return str(path)


def _signed_package(path, *, security=None, segments=None, version="1.3", mutate=None, sign=True):
    seg = {
        "roles": [],
        "user_roles": [],
        "user_permissions": [],
        "user_menus": [],
        "user_legacy": [],
        "organizations": [],
    }
    if segments:
        seg.update(segments)
    sec = security if security is not None else _security()
    manifest = {
        "version": version,
        "content_checksum": PermissionPackageService._calculate_content_checksum(seg),
        "security": sec,
        "trust_level": sec.get("trust_level") if isinstance(sec, dict) else None,
    }
    if mutate:
        mutate(manifest)
    if sign:
        manifest["signature"] = sign_payload(manifest, PRIV)
    return _write(path, _zip_bytes(manifest, segments=seg))


def test_preview_rejects_trust_error_and_legacy_unverified(tmp_path):
    svc = PermissionPackageService(MagicMock())
    good = _signed_package(tmp_path / "good.zip")
    with zipfile.ZipFile(good, "r") as zf:
        real_manifest = json.loads(zf.read("manifest.json"))
    real_manifest["signature"] = "00" * 64
    bad = _write(tmp_path / "bad.zip", _zip_bytes(real_manifest))
    res = svc.import_package(bad)
    assert res["success"] is False
    assert res.get("error_code") == "signature_invalid"

    # 旧包：无 manifest / 无 checksum → 只读预览允许并标注
    legacy = _write(tmp_path / "legacy.zip", _zip_bytes(None))
    res2 = svc.import_package(legacy)
    assert res2["success"] is True
    assert res2["integrity"] == "legacy_unverified"
    assert any("缺少 manifest.json" in w for w in res2["warnings"])


def test_preview_other_failure_branches(tmp_path, monkeypatch):
    svc = PermissionPackageService(MagicMock())
    assert svc.import_package(str(tmp_path / "missing.zip"))["success"] is False
    empty = _write(tmp_path / "empty.zip", b"")
    assert svc.import_package(empty)["success"] is False
    notzip = _write(tmp_path / "not.zip", b"hello")
    assert "ZIP" in svc.import_package(notzip)["message"]

    # 缺必要文件
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", "{}")
    missing = _write(tmp_path / "missing_req.zip", buf.getvalue())
    assert svc.import_package(missing)["success"] is False

    # manifest 非 dict
    bad_manifest = _write(tmp_path / "bad_manifest.zip", _zip_bytes(["x"]))
    assert svc.import_package(bad_manifest)["message"] == "文件内容格式错误"

    # 版本不匹配警告（兼容尽力）
    import app.services.permission_package_service as _pps

    # 版本不匹配警告（兼容尽力）：用平台受信签名包避免信任校验失败
    old_version = _signed_package(tmp_path / "version.zip", version="0.1")
    res = svc.import_package(old_version)
    assert res["success"] is True
    assert any("支持范围" in w for w in res["warnings"])

    # 旧版本 v1.0 警告（当前版本不同）
    old_v10 = _signed_package(tmp_path / "v10.zip", version="1.0")
    res_v10 = svc.import_package(old_v10)
    assert res_v10["success"] is True
    if _pps.CURRENT_VERSION != "1.0":
        assert any("旧版" in w or "支持范围" in w for w in res_v10["warnings"])

    # 加密包缺口令 / 错口令
    from app.utils.package_crypto import encrypt_bytes

    enc = _write(tmp_path / "enc.zip", encrypt_bytes(_zip_bytes(None), "Passw0rd!"))
    assert "已加密" in svc.import_package(enc)["message"]
    assert svc.import_package(enc, password="wrong")["message"] == "密码错误"

    # 机器码不匹配
    mc_manifest = {"version": "1.3", "machine_codes": ["OTHER"]}
    mc_zip = _write(tmp_path / "mc.zip", _zip_bytes(mc_manifest))
    # manifest 未签名/无 security → trust 评测也会失败，这里只验证机器码先拒绝
    assert svc.import_package(mc_zip, current_machine_code="MINE")["message"] == "机器码校验失败"


def test_preview_bad_json_and_unexpected(tmp_path, monkeypatch):
    svc = PermissionPackageService(MagicMock())
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", "{}")
        zf.writestr("data/roles.json", "{bad json")
        zf.writestr("data/user_legacy.json", "[]")
    bad_json = _write(tmp_path / "bad_json.zip", buf.getvalue())
    res = svc.import_package(bad_json)
    assert res["message"] == "文件内容格式错误"

    # 任意异常 → 泛化文案
    import app.services.permission_package_service as mod

    monkeypatch.setattr(mod, "ensure_zip_within_limit", lambda zf: (_ for _ in ()).throw(RuntimeError("boom")))
    res2 = svc.import_package(bad_json)
    assert res2["message"] == "文件解析错误"


def test_confirm_invalid_and_privilege_gate(tmp_path):
    svc = PermissionPackageService(MagicMock())
    assert svc.confirm_import(str(tmp_path / "missing.zip"))["success"] is False
    invalid = _write(tmp_path / "invalid.zip", b"not-zip")
    assert svc.confirm_import(invalid)["message"] == "无效的文件"

    # 非特权 + overwrite 默认 → 直接拒绝
    pkg = _write(tmp_path / "pkg.zip", _zip_bytes({"version": "1.3"}))
    res = svc.confirm_import(pkg, overwrite_existing=True, allow_privileged=False)
    assert res["success"] is False
    assert "仅超级管理员" in res["message"]


def test_verify_overwrite_and_checksum_helpers(tmp_path):
    manifest = {"encryption": {"encrypted": False}}
    trust = _trust("trusted", trusted=True)
    err = PermissionPackageService._verify_overwrite_requirements(manifest, False, trust)
    assert err["error_code"] == "super_admin_required"
    err2 = PermissionPackageService._verify_overwrite_requirements(manifest, True, trust)
    assert err2["error_code"] == "encrypted_trusted_required"

    ok = PermissionPackageService._verify_overwrite_requirements(
        {"encryption": {"encrypted": True}}, True, trust
    )
    assert ok is None

    svc = PermissionPackageService(MagicMock())
    legacy = _write(tmp_path / "legacy.zip", _zip_bytes(None))
    assert svc._verify_content_checksum(legacy, {"roles": []}) is not None
    assert svc._verify_content_checksum(legacy, {"roles": []}, mode="preview") is None

    bad_shape = _write(tmp_path / "shape.zip", _zip_bytes(["bad"]))
    assert svc._verify_content_checksum(bad_shape, {}) is not None
    assert svc._verify_content_checksum(bad_shape, {}, mode="preview") is not None

    no_checksum = _write(
        tmp_path / "nocheck.zip",
        _zip_bytes({"version": "1.3", "content_checksum": None}),
    )
    assert svc._verify_content_checksum(no_checksum, {}) is not None
    assert svc._verify_content_checksum(no_checksum, {}, mode="preview") is None


def test_confirm_trust_gate_branches(tmp_path):
    svc = PermissionPackageService(MagicMock())

    # 未签名篡改：evaluate_manifest_trust 失败 → 写入前拒绝
    trusted = _signed_package(tmp_path / "good.zip")
    with zipfile.ZipFile(trusted, "r") as zf:
        tampered_manifest = json.loads(zf.read("manifest.json"))
    tampered_manifest["signature"] = "00" * 64
    pkg = _write(tmp_path / "tampered.zip", _zip_bytes(tampered_manifest, segments=None))
    # 保留原数据段以让校验和匹配
    with zipfile.ZipFile(trusted, "r") as zf:
        with zipfile.ZipFile(pkg, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zf.namelist():
                data = zf.read(item)
                if item == "manifest.json":
                    data = json.dumps(tampered_manifest).encode("utf-8")
                zout.writestr(item, data)
    res = svc.confirm_import(pkg)
    assert res["success"] is False
    assert res.get("status_code") == 400

    # 受信签名但 trust_level=standard 且加密：overwrite 被要求 trusted
    standard_sec = _security(trust_level="standard")
    pkg2 = _signed_package(tmp_path / "standard.zip", security=standard_sec, mutate=lambda m: m.__setitem__("encryption", {"encrypted": True}))
    res2 = svc.confirm_import(pkg2)
    assert res2["success"] is False
    assert res2.get("error_code") == "trusted_required_for_overwrite"

    # 受信签名但明文包：走 _verify_confirm_trust 的 overwrite_error（encrypted_trusted_required）
    pkg3 = _signed_package(tmp_path / "trusted_plain.zip")
    res3 = svc.confirm_import(pkg3, overwrite_existing=True, allow_privileged=True)
    assert res3["success"] is False
    assert res3.get("error_code") == "encrypted_trusted_required"

    # merge 模式 + apply_legacy_privileges + 普通信任 → 授予边界错误
    pkg4 = _signed_package(
        tmp_path / "legacy_priv.zip",
        version="1.1",
        segments={"user_legacy": [{"username": "u", "role": "user"}]},
    )
    # 旧包无 security 才是普通信任：移除 security 与签名
    with zipfile.ZipFile(pkg4, "r") as zf:
        entries = {n: zf.read(n) for n in zf.namelist()}
    legacy_manifest = json.loads(entries["manifest.json"])
    legacy_manifest.pop("security", None)
    legacy_manifest.pop("signature", None)
    legacy_manifest.pop("trust_level", None)
    entries["manifest.json"] = json.dumps(legacy_manifest).encode("utf-8")
    with zipfile.ZipFile(pkg4, "w", zipfile.ZIP_DEFLATED) as zf:
        for n, data in entries.items():
            zf.writestr(n, data)
    res4 = svc.confirm_import(
        pkg4, mode="merge", apply_legacy_privileges=True
    )
    assert res4["success"] is False
    assert res4.get("error_code") == "grant_boundary_violation"


# --------------------------------------------------------------------------
# API 确认导入：加密包口令重传 / 临时区清理 / 审计
# --------------------------------------------------------------------------


def _req(host="127.0.0.1"):
    return SimpleNamespace(client=SimpleNamespace(host=host))


def _admin():
    return SimpleNamespace(id=1, username="admin", role="super_admin", is_superuser=True)


def test_materialize_confirm_package_paths(tmp_path):
    from app.api.v1.permission_package import _materialize_confirm_package
    from app.core.private_tmp import remove_private_temp
    from app.utils.package_crypto import encrypt_bytes

    plain_path = _write(tmp_path / "plain.zip", b"PKPLAIN")
    path, temp_dir = _materialize_confirm_package(plain_path, None)
    assert path == plain_path and temp_dir is None

    enc_path = _write(tmp_path / "enc.zip", encrypt_bytes(b"PLAINTEXT", "Passw0rd!"))
    with pytest.raises(HTTPException) as exc_info:
        _materialize_confirm_package(enc_path, None)
    assert exc_info.value.status_code == 400
    assert "口令" in exc_info.value.detail

    with pytest.raises(HTTPException) as exc_info:
        _materialize_confirm_package(enc_path, "wrong")
    assert exc_info.value.status_code == 400

    work_path, temp_dir = _materialize_confirm_package(enc_path, "Passw0rd!")
    try:
        assert Path(work_path).read_bytes() == b"PLAINTEXT"
        assert Path(temp_dir).exists()
    finally:
        remove_private_temp(temp_dir)

    with pytest.raises(HTTPException) as exc_info:
        _materialize_confirm_package(str(tmp_path / "missing.zip"), None)
    assert exc_info.value.status_code == 404


def test_confirm_api_encrypted_requires_password_and_cleans_temp(tmp_path):
    import app.api.v1.permission_package as pp
    import app.api.v1.deps as deps
    from app.utils.package_crypto import encrypt_bytes

    enc_path = tmp_path / "enc.zip"
    enc_path.write_bytes(encrypt_bytes(b"PLAINTEXT", "Passw0rd!"))

    body = SimpleNamespace(mode="merge", password=None, overwrite_existing=False)
    with patch("app.utils.paths.get_runtime_uploads_path", return_value=tmp_path), \
            patch.object(deps, "verify_confirm_password_value", lambda *a, **k: None), \
            patch.object(pp, "_audit_package_confirm") as audit:
        with pytest.raises(HTTPException) as exc_info:
            pp.confirm_import_permission_package(
                "enc.zip", body, _admin(), MagicMock(), _req()
            )
    assert exc_info.value.status_code == 400
    assert "口令" in exc_info.value.detail
    assert audit.call_args.kwargs["reason"] == "request_rejected"

    # 正确口令：解密到私有临时区，service 收到明文路径；结束后临时目录/上传文件清理
    enc_path.write_bytes(encrypt_bytes(b"PLAINTEXT", "Passw0rd!"))
    body2 = SimpleNamespace(mode="merge", password="Passw0rd!", overwrite_existing=False)
    seen = {}

    def _fake_confirm(work_path, **kwargs):
        seen["work_path"] = work_path
        seen["kwargs"] = kwargs
        seen["bytes"] = Path(work_path).read_bytes()
        seen["temp_dir"] = Path(work_path).parent
        return {"success": True}

    fake_service = MagicMock()
    fake_service.confirm_import.side_effect = _fake_confirm
    with patch("app.utils.paths.get_runtime_uploads_path", return_value=tmp_path), \
            patch.object(deps, "verify_confirm_password_value", lambda *a, **k: None), \
            patch.object(pp, "_audit_package_confirm") as audit, \
            patch.object(pp, "PermissionPackageService", return_value=fake_service), \
            patch.object(pp, "assert_not_duplicate", return_value="sha256:x"), \
            patch.object(pp, "write_work_log"), \
            patch.object(pp, "record_import"):
        resp = pp.confirm_import_permission_package(
            "enc.zip", body2, _admin(), MagicMock(), _req()
        )
    assert resp.status_code == 200
    assert seen["bytes"] == b"PLAINTEXT"
    assert not seen["temp_dir"].exists()
    assert not enc_path.exists()
    assert seen["kwargs"]["allow_privileged"] is True
    assert audit.call_args.kwargs["success"] is True


def test_confirm_api_early_audit_and_unexpected_exception(tmp_path):
    import app.api.v1.permission_package as pp
    import app.api.v1.deps as deps

    pkg = tmp_path / "pkg.zip"
    pkg.write_bytes(b"PK")

    # 非管理员 → 早期拒绝也写审计
    body = SimpleNamespace(mode="merge", password=None, overwrite_existing=False)
    normal = SimpleNamespace(id=2, username="u", role="user", is_superuser=False)
    with patch("app.utils.paths.get_runtime_uploads_path", return_value=tmp_path), \
            patch.object(pp, "_audit_package_confirm") as audit:
        with pytest.raises(HTTPException) as exc_info:
            pp.confirm_import_permission_package(
                "pkg.zip", body, normal, MagicMock(), _req()
            )
    assert exc_info.value.status_code == 403
    assert audit.call_args.kwargs["reason"] == "request_rejected"

    # 文件不存在 → 404 + 审计
    with patch("app.utils.paths.get_runtime_uploads_path", return_value=tmp_path), \
            patch.object(deps, "verify_confirm_password_value", lambda *a, **k: None), \
            patch.object(pp, "_audit_package_confirm") as audit:
        with pytest.raises(HTTPException) as exc_info:
            pp.confirm_import_permission_package(
                "missing.zip", body, _admin(), MagicMock(), _req()
            )
    assert exc_info.value.status_code == 404
    assert audit.call_args.kwargs["reason"] == "request_rejected"

    # 非预期异常：审计 unexpected_error 并原样上抛
    with patch("app.utils.paths.get_runtime_uploads_path", return_value=tmp_path), \
            patch.object(deps, "verify_confirm_password_value", lambda *a, **k: None), \
            patch.object(pp, "_audit_package_confirm") as audit, \
            patch.object(pp, "PermissionPackageService", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError):
            pp.confirm_import_permission_package(
                "pkg.zip", body, _admin(), MagicMock(), _req()
            )
    assert audit.call_args.kwargs["reason"] == "unexpected_error"


def test_confirm_api_rejection_status_and_audit(tmp_path):
    import app.api.v1.permission_package as pp
    import app.api.v1.deps as deps

    (tmp_path / "pkg.zip").write_bytes(b"PK")
    body = SimpleNamespace(mode="merge", password=None, overwrite_existing=False)
    fake_service = MagicMock()
    fake_service.confirm_import.return_value = {
        "success": False,
        "message": "签名校验失败",
        "error_code": "signature_invalid",
        "status_code": 400,
    }
    with patch("app.utils.paths.get_runtime_uploads_path", return_value=tmp_path), \
            patch.object(deps, "verify_confirm_password_value", lambda *a, **k: None), \
            patch.object(pp, "_audit_package_confirm") as audit, \
            patch.object(pp, "PermissionPackageService", return_value=fake_service), \
            patch.object(pp, "assert_not_duplicate", return_value="sha256:x"):
        with pytest.raises(HTTPException) as exc_info:
            pp.confirm_import_permission_package(
                "pkg.zip", body, _admin(), MagicMock(), _req()
            )
    assert exc_info.value.status_code == 400
    assert audit.call_args.kwargs["success"] is False
    assert audit.call_args.kwargs["reason"] == "signature_invalid"
    assert not (tmp_path / "pkg.zip").exists()

    # 无 status_code 的失败 → 422（integrity_failed）/ 500
    fake_service.confirm_import.return_value = {
        "success": False,
        "message": "校验和失败",
        "integrity_failed": True,
    }
    (tmp_path / "pkg2.zip").write_bytes(b"PK")
    with patch("app.utils.paths.get_runtime_uploads_path", return_value=tmp_path), \
            patch.object(deps, "verify_confirm_password_value", lambda *a, **k: None), \
            patch.object(pp, "_audit_package_confirm") as audit, \
            patch.object(pp, "PermissionPackageService", return_value=fake_service), \
            patch.object(pp, "assert_not_duplicate", return_value="sha256:x"):
        with pytest.raises(HTTPException) as exc_info:
            pp.confirm_import_permission_package(
                "pkg2.zip", body, _admin(), MagicMock(), _req()
            )
    assert exc_info.value.status_code == 422

    fake_service.confirm_import.return_value = {"success": False, "message": "失败"}
    (tmp_path / "pkg3.zip").write_bytes(b"PK")
    with patch("app.utils.paths.get_runtime_uploads_path", return_value=tmp_path), \
            patch.object(deps, "verify_confirm_password_value", lambda *a, **k: None), \
            patch.object(pp, "_audit_package_confirm") as audit, \
            patch.object(pp, "PermissionPackageService", return_value=fake_service), \
            patch.object(pp, "assert_not_duplicate", return_value="sha256:x"):
        with pytest.raises(HTTPException) as exc_info:
            pp.confirm_import_permission_package(
                "pkg3.zip", body, _admin(), MagicMock(), _req()
            )
    assert exc_info.value.status_code == 500


def test_confirm_api_apply_legacy_requires_admin(tmp_path):
    import app.api.v1.permission_package as pp

    body = SimpleNamespace(mode="merge", password=None, overwrite_existing=False)
    normal = SimpleNamespace(id=2, username="u", role="user", is_superuser=False)
    with patch("app.utils.paths.get_runtime_uploads_path", return_value=tmp_path), \
            patch.object(pp, "_audit_package_confirm") as audit:
        with pytest.raises(HTTPException) as exc_info:
            pp.confirm_import_permission_package(
                "pkg.zip", body, normal, MagicMock(), _req(),
                apply_legacy_privileges=True,
            )
    assert exc_info.value.status_code == 403
    assert audit.called


def test_export_api_passes_exporter(monkeypatch):
    import app.api.v1.permission_package as pp

    admin = _admin()
    fake_service = MagicMock()
    fake_service.export_package.return_value = {"success": True, "file_name": "x.zip"}
    with patch.object(pp, "PermissionPackageService", return_value=fake_service):
        pp.export_permission_package(body=SimpleNamespace(
            password=None, description=None, role_names=None, bind_machine_code=False
        ), current_user=admin, db=MagicMock())
    kwargs = fake_service.export_package.call_args.kwargs
    assert kwargs["exporter"] is admin


def test_export_signing_failure_falls_back_to_unsigned(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.models import Base

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(autocommit=False, autoflush=False, bind=engine)()
    try:
        monkeypatch.setattr(
            ppt,
            "sign_manifest",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no signing key")),
        )
        svc = PermissionPackageService(db)
        res = svc.export_package(description="fallback")
        assert res["success"] is True
        assert res["trust_level"] == "standard"
        assert res["signed"] is False
        zip_path = res["file_path"]
        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                manifest = json.loads(zf.read("manifest.json"))
            assert manifest["version"] == "1.1"
            assert manifest["trust_level"] == "standard"
            assert "security" not in manifest
            assert "signature" not in manifest
        finally:
            os.unlink(zip_path)
    finally:
        db.close()
        engine.dispose()


def test_load_manifest_variants(tmp_path):
    svc = PermissionPackageService(MagicMock())
    assert svc._load_manifest(str(tmp_path / "missing.zip")) is None

    no_manifest = _write(tmp_path / "no_manifest.zip", _zip_bytes(None))
    assert svc._load_manifest(no_manifest) is None

    list_manifest = _write(tmp_path / "list_manifest.zip", _zip_bytes(["x"]))
    assert svc._load_manifest(list_manifest) is None

    ok_manifest = _write(tmp_path / "ok_manifest.zip", _zip_bytes({"version": "1.3"}))
    assert svc._load_manifest(ok_manifest)["version"] == "1.3"


def test_confirm_generic_exception_rolls_back(tmp_path):
    pkg = _signed_package(tmp_path / "boom.zip")
    db = MagicMock()
    svc = PermissionPackageService(db)
    svc._import_roles = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    res = svc.confirm_import(pkg, mode="merge")
    assert res["success"] is False
    assert res["message"] == "导入失败，请稍后重试或联系管理员"
    db.rollback.assert_called_once()


def test_import_organizations_non_dict_and_source_id():
    db = MagicMock()
    query = db.query.return_value
    query.filter.return_value = query
    org = SimpleNamespace(
        code="522601", org_type="镇", is_active=True, sort_order=1
    )
    query.first.return_value = org
    svc = PermissionPackageService(db)
    stats = svc._init_import_stats()
    errors: list = []
    stats, errors = svc._import_organizations(
        ["not-dict", {"name": "B", "code": "522601", "id": 99, "sort_order": 2}],
        stats,
        errors,
    )
    assert errors == []
    assert stats["organizations_updated"] == 1
    assert org.sort_order == 2


def test_api_optional_current_user_and_helpers(monkeypatch, tmp_path):
    import asyncio

    import app.api.v1.permission_package as pp

    db = MagicMock()
    assert asyncio.run(pp._optional_current_user(MagicMock(), db=db, authorization=None)) is None
    assert asyncio.run(pp._optional_current_user(MagicMock(), db=db, authorization="  ")) is None

    calls = []

    async def fake_get_current_user(credentials, db, request):
        calls.append(credentials)
        if credentials.credentials == "bad":
            raise HTTPException(status_code=401, detail="bad")
        return SimpleNamespace(id=1, username="admin")

    monkeypatch.setattr(pp, "get_current_user", fake_get_current_user)
    user = asyncio.run(
        pp._optional_current_user(MagicMock(), db=db, authorization="Bearer good")
    )
    assert user.username == "admin"
    assert calls[-1].scheme == "Bearer"
    # 无 "Bearer " 前缀也按裸 token 解析
    user2 = asyncio.run(
        pp._optional_current_user(MagicMock(), db=db, authorization="rawtoken")
    )
    assert user2.username == "admin"
    assert calls[-1].credentials == "rawtoken"
    assert asyncio.run(
        pp._optional_current_user(MagicMock(), db=db, authorization="bearer ")
    ) is None
    with pytest.raises(HTTPException):
        asyncio.run(
            pp._optional_current_user(MagicMock(), db=db, authorization="Bearer bad")
        )

    # download：非法文件名 / 越界 / 文件不存在
    admin = _admin()
    with patch("app.utils.paths.get_runtime_uploads_path", return_value=tmp_path):
        with pytest.raises(HTTPException) as exc_info:
            pp.download_permission_package("../evil.zip", current_user=admin)
        assert exc_info.value.status_code == 400
        (tmp_path / "ok.zip").write_bytes(b"PK")
        resp = pp.download_permission_package("ok.zip", current_user=admin)
        assert resp.path == str(tmp_path / "ok.zip")

        # realpath 越界：上传目录指向符号链接外 / 通过 monkeypatch join 难模拟，
        # 直接令 get_runtime_uploads_path 返回一个不存在的目录 + 构造已存在文件不可达，
        # 改用 monkeypatch realpath 制造越界。
        orig_realpath = os.path.realpath

        def fake_realpath(p):
            if str(p).endswith("escape.zip"):
                return str(tmp_path.parent / "outside_escape.zip")
            return orig_realpath(p)

        monkeypatch.setattr(pp.os.path, "realpath", fake_realpath)
        with pytest.raises(HTTPException) as exc_info:
            pp.download_permission_package("escape.zip", current_user=admin)
        assert exc_info.value.status_code == 400


def test_safe_unlink_edges(tmp_path):
    import app.api.v1.permission_package as pp

    assert pp._safe_unlink("") is None
    assert pp._safe_unlink(str(tmp_path / "missing.zip")) is None
    assert pp._safe_unlink(str(tmp_path)) is None  # 目录 unlink 失败被吞掉
    assert tmp_path.is_dir()
    target = tmp_path / "gone.zip"
    target.write_bytes(b"PK")
    pp._safe_unlink(str(target))
    assert not target.exists()
    assert tmp_path.is_dir()


def test_confirm_api_success_survives_work_log_failure(tmp_path):
    import app.api.v1.permission_package as pp
    import app.api.v1.deps as deps

    (tmp_path / "ok.zip").write_bytes(b"PK")
    body = SimpleNamespace(mode="merge", password=None, overwrite_existing=False)
    fake_service = MagicMock()
    fake_service.confirm_import.return_value = {"success": True}
    with patch("app.utils.paths.get_runtime_uploads_path", return_value=tmp_path), \
            patch.object(deps, "verify_confirm_password_value", lambda *a, **k: None), \
            patch.object(pp, "_audit_package_confirm"), \
            patch.object(pp, "PermissionPackageService", return_value=fake_service), \
            patch.object(pp, "assert_not_duplicate", return_value="sha256:x"), \
            patch.object(pp, "write_work_log", side_effect=RuntimeError("log fail")), \
            patch.object(pp, "record_import"):
        resp = pp.confirm_import_permission_package(
            "ok.zip", body, _admin(), MagicMock(), _req()
        )
    assert resp.status_code == 200
    assert not (tmp_path / "ok.zip").exists()
