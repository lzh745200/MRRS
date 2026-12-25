"""备份包「本机来源认证」：自动接管本机运行时密钥的前置校验（来源绑定/完整性/防篡改）。

评审要求：自动回退（接管）本机运行时备份密钥仅适用于**可认证为本机生成**且
通过来源绑定、完整性和防篡改校验的备份包。本文件覆盖：
- 身份生成/幂等；
- 签名 → 验签往返；
- 缺来源字段、跨机（installation_id 不同）、篡改密钥/绑定字段、缺身份、坏包 CRC；
- 闸门集成：未通过来源认证的包不得调用 adopt_secret（直接 409）。
"""

from __future__ import annotations

import json
import zipfile

import pytest

from app.core import pii_crypto
from app.services import backup_origin as bo
from app.services import backup_service as bs
from app.services.backup_service import BackupKeyMismatchError, BackupService

CURRENT_FP = "0123456789abcdef"


def _identity(tmp_path, name="id.json"):
    """把本机身份文件定向到临时目录（不污染真实数据目录）。"""
    return tmp_path / name


def _use_identity(monkeypatch, tmp_path, name="id.json"):
    monkeypatch.setattr(bo, "_identity_path", lambda: _identity(tmp_path, name))


def _write_zip(path, info):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("backup_info.json", json.dumps(info, ensure_ascii=False))
    return str(path)


def _signed_zip(tmp_path, monkeypatch, **extra):
    _use_identity(monkeypatch, tmp_path)
    info = {
        "format_version": 2,
        "created_at": "2026-12-25T20:00:00",
        "key_fingerprint": CURRENT_FP,
        "pii_key_secret": "s" * 48,
        "fernet_key": "f" * 44,
    }
    info.update(extra)
    bo.sign_backup_origin(info)
    return _write_zip(tmp_path / "b.zip", info), info


def _svc():
    svc = BackupService.__new__(BackupService)
    svc._audit_key_mismatch = lambda **kwargs: None  # type: ignore[method-assign]
    return svc


# ── 身份 ──────────────────────────────────────────────────────────────────


def test_identity_created_once_and_reused(tmp_path, monkeypatch):
    _use_identity(monkeypatch, tmp_path)
    first = bo.get_or_create_identity()
    second = bo.get_or_create_identity()
    assert first is not None and second is not None
    assert first == second
    data = json.loads(_identity(tmp_path).read_text(encoding="utf-8"))
    assert data["installation_id"] == first["installation_id"]
    assert len(data["secret"]) >= 32


def test_read_identity_does_not_create(tmp_path, monkeypatch):
    _use_identity(monkeypatch, tmp_path)
    assert bo._read_identity() is None
    assert not _identity(tmp_path).exists()


def test_read_identity_rejects_corrupt_file(tmp_path, monkeypatch):
    _use_identity(monkeypatch, tmp_path)
    _identity(tmp_path).write_text("{not json", encoding="utf-8")
    assert bo._read_identity() is None


def test_get_or_create_identity_returns_none_when_unwritable(tmp_path, monkeypatch):
    """数据目录不可写（磁盘满/只读盘）→ 返回 None，不阻断备份创建。"""
    target = _identity(tmp_path, "sub/id.json")
    monkeypatch.setattr(bo, "_identity_path", lambda: target)

    def boom(self, *a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr("pathlib.Path.write_text", boom)
    assert bo.get_or_create_identity() is None


# ── 验签 ──────────────────────────────────────────────────────────────────


def test_sign_and_verify_roundtrip(tmp_path, monkeypatch):
    zip_path, _info = _signed_zip(tmp_path, monkeypatch)
    assert bo.verify_backup_origin(zip_path) is True


def test_verify_rejects_missing_origin_field(tmp_path, monkeypatch):
    _use_identity(monkeypatch, tmp_path)
    zip_path = _write_zip(tmp_path / "old.zip", {"format_version": 2, "key_fingerprint": CURRENT_FP})
    assert bo.verify_backup_origin(zip_path) is False


def test_verify_rejects_missing_identity(tmp_path, monkeypatch):
    zip_path, _info = _signed_zip(tmp_path, monkeypatch)
    # 切到另一个从未生成身份的位置 → 本机身份缺失 → fail-closed
    _use_identity(monkeypatch, tmp_path, "absent.json")
    assert bo.verify_backup_origin(zip_path) is False


def test_verify_rejects_other_machine_identity(tmp_path, monkeypatch):
    zip_path, _info = _signed_zip(tmp_path, monkeypatch)
    # 另一把本机身份（不同 installation_id + 不同 secret）→ 即"其它机器的备份包"
    _use_identity(monkeypatch, tmp_path, "other.json")
    bo.get_or_create_identity()
    assert bo.verify_backup_origin(zip_path) is False


def test_verify_rejects_tampered_pii_secret(tmp_path, monkeypatch):
    zip_path, info = _signed_zip(tmp_path, monkeypatch)
    info[bs.PII_KEY_SECRET_FIELD] = "tampered" + "s" * 40
    tampered = _write_zip(tmp_path / "t.zip", info)
    assert bo.verify_backup_origin(tampered) is False


def test_verify_rejects_tampered_fernet_key(tmp_path, monkeypatch):
    zip_path, info = _signed_zip(tmp_path, monkeypatch)
    info[bs.FERNET_KEY_FIELD] = "x" * 44
    tampered = _write_zip(tmp_path / "t.zip", info)
    assert bo.verify_backup_origin(tampered) is False


def test_verify_rejects_tampered_binding_fields(tmp_path, monkeypatch):
    _zip_path, info = _signed_zip(tmp_path, monkeypatch)
    info[bo.ORIGIN_FIELD]["backup_id"] = "0" * 32
    tampered = _write_zip(tmp_path / "t.zip", info)
    assert bo.verify_backup_origin(tampered) is False


def test_verify_rejects_binding_with_wrong_types(tmp_path, monkeypatch):
    _use_identity(monkeypatch, tmp_path)
    bo.get_or_create_identity()
    info = {"origin_binding": {"installation_id": 1, "backup_id": None}}
    assert bo.verify_backup_origin(_write_zip(tmp_path / "t.zip", info)) is False


def test_verify_rejects_corrupted_member_crc(tmp_path, monkeypatch):
    """完整性：zip 成员 CRC 校验失败 → 不通过（即使签名区本身未被改）。"""
    path = tmp_path / "crc.zip"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("backup_info.json", "{}")
        zf.writestr("data/payload.bin", b"ABCDEFGH" * 4)
    raw = bytearray(path.read_bytes())
    idx = raw.find(b"ABCDEFGHABCDEFGH")
    assert idx > 0
    raw[idx] = ord("Z")
    path.write_bytes(bytes(raw))
    with zipfile.ZipFile(path, "r") as zf:
        assert zf.testzip() is not None  # 前置确认：确实已被破坏
    _use_identity(monkeypatch, tmp_path)
    monkeypatch.setattr(bo, "_read_identity", lambda: {"installation_id": "x", "secret": "y" * 32})
    assert bo.verify_backup_origin(str(path)) is False


def test_read_backup_info_handles_bad_zip_and_oversize(tmp_path, monkeypatch):
    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"not-zip")
    assert bo.read_backup_info(str(bad)) is None
    monkeypatch.setattr(bo, "_MAX_INFO_BYTES", 4)
    big = _write_zip(tmp_path / "big.zip", {"a": "x" * 32})
    assert bo.read_backup_info(big) is None


def test_sign_without_identity_leaves_info_unsigned(tmp_path, monkeypatch):
    monkeypatch.setattr(bo, "get_or_create_identity", lambda: None)
    info = {"created_at": "x"}
    bo.sign_backup_origin(info)
    assert bo.ORIGIN_FIELD not in info
    # 非 dict 不报错（防御）
    bo.sign_backup_origin(None)  # type: ignore[arg-type]


# ── 闸门集成 ──────────────────────────────────────────────────────────────


def test_gate_rejects_auto_adopt_for_unverified_origin(tmp_path, monkeypatch):
    """来源认证不通过 → 不调用 adopt_secret，按 409 拒绝（不静默替换本机密钥）。"""
    secret = "backup-secret-" + "q" * 40
    backup_fp = pii_crypto._fingerprint_of(secret)
    zip_path = _write_zip(
        tmp_path / "unsigned.zip",
        {bs.KEY_FINGERPRINT_FIELD: backup_fp, bs.PII_KEY_SECRET_FIELD: secret},
    )
    monkeypatch.setattr(bs, "_current_key_fingerprint", lambda: CURRENT_FP)
    monkeypatch.setattr(
        pii_crypto, "adopt_secret", lambda _s: pytest.fail("未通过来源认证不得接管密钥")
    )
    with pytest.raises(BackupKeyMismatchError):
        _svc()._enforce_key_fingerprint(zip_path, zip_path, allow_key_mismatch=False)


def test_gate_adopts_when_origin_verified_end_to_end(tmp_path, monkeypatch):
    """真实签名 + 真实验签 → 自动接管成功（含 _previous_secret 回传）。"""
    secret = "backup-secret-" + "z" * 40
    backup_fp = pii_crypto._fingerprint_of(secret)
    zip_path, _info = _signed_zip(
        tmp_path,
        monkeypatch,
        key_fingerprint=backup_fp,
        pii_key_secret=secret,
    )
    monkeypatch.setattr(bs, "_current_key_fingerprint", lambda: CURRENT_FP)
    monkeypatch.setattr(bs, "_read_runtime_pii_secret", lambda: "old-secret")
    monkeypatch.setattr(pii_crypto, "adopt_secret", lambda _s: backup_fp)
    result = _svc()._enforce_key_fingerprint(zip_path, zip_path, allow_key_mismatch=False)
    assert result is not None and result.get("adopted") is True
    assert result.get("_previous_secret") == "old-secret"


def test_read_identity_rejects_malformed_shapes(tmp_path, monkeypatch):
    """身份文件结构异常（非字典/缺字段/密钥非字符串或过短）一律按无身份处理。"""
    _use_identity(monkeypatch, tmp_path)
    path = tmp_path / "id.json"
    for raw in (
        "[]",
        '{"installation_id": "abc"}',
        '{"installation_id": "abc", "secret": 123}',
        '{"installation_id": "abc", "secret": "short"}',
        '{"installation_id": "   ", "secret": "' + "s" * 40 + '"}',
    ):
        path.write_text(raw, encoding="utf-8")
        assert bo._read_identity() is None


def test_get_or_create_identity_warns_when_chmod_fails(tmp_path, monkeypatch):
    """chmod 失败只告警不阻断：身份仍创建成功并落盘。"""
    _use_identity(monkeypatch, tmp_path)

    def _deny(*_args, **_kwargs):
        raise OSError("denied")

    monkeypatch.setattr(bo.os, "chmod", _deny)
    data = bo.get_or_create_identity()
    assert data is not None
    assert (tmp_path / "id.json").is_file()


def test_get_or_create_identity_cleans_up_when_write_and_unlink_fail(tmp_path, monkeypatch):
    """写入与清理都失败时返回 None（不阻断备份创建），覆盖双层 OSError 分支。"""
    _use_identity(monkeypatch, tmp_path)
    (tmp_path / "id.json.tmp").mkdir()
    assert bo.get_or_create_identity() is None


def test_verify_backup_origin_rejects_non_dict_binding(tmp_path, monkeypatch):
    """origin_binding 不是字典时 fail-closed。"""
    _use_identity(monkeypatch, tmp_path)
    assert bo.get_or_create_identity() is not None
    path = _write_zip(tmp_path / "bad-binding.zip", {"origin_binding": "not-a-dict"})
    assert bo.verify_backup_origin(path) is False


def test_fernet_adopt_rejected_for_unverified_origin(tmp_path, monkeypatch):
    """未通过来源认证的备份包不得替换本机 Fernet 密钥。"""
    from app.services import encryption_service as enc

    zip_path = _write_zip(
        tmp_path / "unsigned-fernet.zip",
        {"format_version": 2, "created_at": "x", "fernet_key": "f" * 44},
    )
    monkeypatch.setattr(enc, "export_fernet_secret", lambda: "old-fernet")
    monkeypatch.setattr(enc, "fernet_fingerprint", lambda v: "cur" if v == "old-fernet" else "other")
    monkeypatch.setattr(enc, "adopt_fernet_secret", lambda _v: pytest.fail("未认证不得接管 Fernet 密钥"))
    assert _svc()._adopt_fernet_from_backup(zip_path) is None


def test_fernet_adopt_succeeds_for_verified_origin(tmp_path, monkeypatch):
    """本机签名且验签通过的备份包：接管 Fernet 密钥并返回接手前值供回滚。"""
    from app.services import encryption_service as enc

    zip_path, _info = _signed_zip(tmp_path, monkeypatch)
    adopted: list[str] = []
    monkeypatch.setattr(enc, "export_fernet_secret", lambda: "old-fernet")
    monkeypatch.setattr(enc, "fernet_fingerprint", lambda v: "cur" if v == "old-fernet" else "backup-fp")
    monkeypatch.setattr(enc, "adopt_fernet_secret", lambda v: adopted.append(v))
    monkeypatch.setattr(bs, "_read_runtime_fernet_secret", lambda: "old-runtime")
    assert _svc()._adopt_fernet_from_backup(zip_path) == "old-runtime"
    assert adopted == ["f" * 44]
