"""备份携带 PII 密钥 + 恢复时自动接管（跨机恢复不再 409 / 敏感字段可读）。

验证：
1. 备份含 pii_key_secret 且指纹不一致 → 自动接管并返回 adopted=True（不抛错）；
2. 旧备份（无 pii_key_secret）指纹不一致 → 仍抛 BackupKeyMismatchError；
3. 接管失败（如本机 ENCRYPTION_KEY 冲突）→ 仍抛 BackupKeyMismatchError；
4. adopt_secret 在 ENCRYPTION_KEY 冲突时拒绝；export_secret 返回当前生效 secret。
"""

from __future__ import annotations

import json
import zipfile
from types import SimpleNamespace

import pytest

from app.core import pii_crypto
from app.services import backup_service as bs
from app.services.backup_service import BackupKeyMismatchError, BackupService

CURRENT_FP = "0123456789abcdef"
OTHER_FP = "fedcba9876543210"


def _zip_with_info(tmp_path, info: dict) -> str:
    path = tmp_path / "b.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("backup_info.json", json.dumps(info, ensure_ascii=False))
    return str(path)


def _svc():
    svc = BackupService.__new__(BackupService)
    svc._audit_key_mismatch = lambda **kwargs: None  # type: ignore[method-assign]
    return svc


def test_backup_with_pii_key_adopts_on_mismatch(tmp_path, monkeypatch):
    # 备份包内 secret 与声明的 key_fingerprint 必须自洽（真实备份写入时同源），
    # 否则闸门会拒绝接管（见 test_backup_pii_key_rollback.py 的自相矛盾用例）。
    secret = "backup-secret-" + "s" * 40
    backup_fp = pii_crypto._fingerprint_of(secret)
    zip_path = _zip_with_info(
        tmp_path, {bs.KEY_FINGERPRINT_FIELD: backup_fp, bs.PII_KEY_SECRET_FIELD: secret}
    )
    monkeypatch.setattr(bs, "_current_key_fingerprint", lambda: CURRENT_FP)
    # 显式替身：不读开发机真实密钥文件，保证断言与本机状态无关
    monkeypatch.setattr(bs, "_read_runtime_pii_secret", lambda: "local-old-secret")
    calls = []

    def fake_adopt(value):
        calls.append(value)
        return backup_fp

    monkeypatch.setattr(pii_crypto, "adopt_secret", fake_adopt)
    # 本机来源认证通过（来源绑定/完整性/防篡改）才允许自动接管密钥
    monkeypatch.setattr(bs, "verify_backup_origin", lambda _p: True)
    result = _svc()._enforce_key_fingerprint(zip_path, zip_path, allow_key_mismatch=False)
    assert result is not None and result.get("adopted") is True
    assert calls == [secret]
    # 接管成功必须回传接管前的本机密钥，供恢复流程失败时回滚
    assert result.get("_previous_secret") == "local-old-secret"


def test_old_backup_without_secret_still_rejects(tmp_path, monkeypatch):
    zip_path = _zip_with_info(tmp_path, {bs.KEY_FINGERPRINT_FIELD: OTHER_FP})
    monkeypatch.setattr(bs, "_current_key_fingerprint", lambda: CURRENT_FP)
    with pytest.raises(BackupKeyMismatchError) as exc:
        _svc()._enforce_key_fingerprint(zip_path, zip_path, allow_key_mismatch=False)
    # F7：409 文案必须带两个指纹（原实现只回固定文案，用户不知该导入哪把密钥）
    message = str(exc.value)
    assert OTHER_FP in message and CURRENT_FP in message
    assert "备份指纹" in message and "本机指纹" in message


def test_adopt_failure_still_rejects(tmp_path, monkeypatch):
    secret = "backup-secret-" + "f" * 40
    zip_path = _zip_with_info(
        tmp_path,
        {
            bs.KEY_FINGERPRINT_FIELD: pii_crypto._fingerprint_of(secret),
            bs.PII_KEY_SECRET_FIELD: secret,
        },
    )
    monkeypatch.setattr(bs, "_current_key_fingerprint", lambda: CURRENT_FP)
    # 显式替身，避免读到开发机真实密钥而触发意外回滚写入
    monkeypatch.setattr(bs, "_read_runtime_pii_secret", lambda: "local-old-secret")
    monkeypatch.setattr(bs, "_restore_runtime_pii_secret", lambda _prev: True)

    def boom(_secret):
        raise RuntimeError("ENCRYPTION_KEY 冲突")

    monkeypatch.setattr(pii_crypto, "adopt_secret", boom)
    monkeypatch.setattr(bs, "verify_backup_origin", lambda _p: True)
    with pytest.raises(BackupKeyMismatchError):
        _svc()._enforce_key_fingerprint(zip_path, zip_path, allow_key_mismatch=False)


def test_export_secret_returns_env_secret(monkeypatch):
    monkeypatch.setattr("app.core.config.settings", SimpleNamespace(ENCRYPTION_KEY="env-secret"))
    assert pii_crypto.export_secret() == "env-secret"


def test_adopt_secret_rejects_conflicting_env(monkeypatch):
    monkeypatch.setattr("app.core.config.settings", SimpleNamespace(ENCRYPTION_KEY="env-secret"))
    with pytest.raises(RuntimeError) as excinfo:
        pii_crypto.adopt_secret("other-secret")
    message = str(excinfo.value)
    assert "secrets.json" in message and "不要删除 secrets.json" in message
    assert "删除该字段让系统改用运行时密钥" not in message


def test_adopt_secret_writes_runtime_secret_and_resets_cache(monkeypatch):
    monkeypatch.setattr("app.core.config.settings", SimpleNamespace(ENCRYPTION_KEY=""))
    written = []
    # 本机无既有密钥 → 无需留档（同时避免测试读到开发机真实密钥文件）
    monkeypatch.setattr("app.utils.runtime_secrets.get_secret", lambda _k: "")
    monkeypatch.setattr("app.utils.runtime_secrets.set_secret", lambda k, v: written.append((k, v)))
    monkeypatch.setattr(pii_crypto, "key_fingerprint", lambda: "new-fp")
    assert pii_crypto.adopt_secret(" backup-secret ") == "new-fp"
    assert written == [("PII_AESSIV_KEY", "backup-secret")]


def test_export_secret_uses_runtime_store_when_env_empty(monkeypatch):
    monkeypatch.setattr("app.core.config.settings", SimpleNamespace(ENCRYPTION_KEY=""))
    seen = {}

    def fake_get(name, generate=None, require_persisted=None):
        seen["name"] = name
        return "runtime-secret"

    monkeypatch.setattr("app.utils.runtime_secrets.get_or_create_secret", fake_get)
    assert pii_crypto.export_secret() == "runtime-secret"
    assert seen["name"] == "PII_AESSIV_KEY"


def test_export_secret_returns_none_on_error(monkeypatch):
    monkeypatch.setattr("app.core.config.settings", SimpleNamespace(ENCRYPTION_KEY=""))

    def boom(*_a, **_k):
        raise RuntimeError("persist failed")

    monkeypatch.setattr("app.utils.runtime_secrets.get_or_create_secret", boom)
    assert pii_crypto.export_secret() is None


def test_adopt_secret_rejects_blank():
    with pytest.raises(RuntimeError, match="为空"):
        pii_crypto.adopt_secret("   ")


def test_read_backup_pii_secret_returns_none_on_bad_zip(tmp_path):
    assert BackupService._read_backup_pii_secret(str(tmp_path / "absent.zip")) is None


def test_mismatch_message_handles_missing_fingerprints():
    """F7：指纹缺失时文案仍完整（占位「未知」），不出现 None。"""
    from app.services.backup_service import _mismatch_message

    msg = _mismatch_message(None, None)
    assert "备份指纹 未知" in msg and "本机指纹 未知" in msg
    assert "None" not in msg


def test_read_backup_pii_secret_returns_none_on_unparsable_info(tmp_path):
    path = tmp_path / "badinfo.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("backup_info.json", "not-json")
    assert BackupService._read_backup_pii_secret(str(path)) is None


def test_write_backup_zip_degrades_when_export_secret_fails(tmp_path, monkeypatch):
    svc = _svc()
    dbp = tmp_path / "src.db"
    dbp.write_bytes(b"x")
    up = tmp_path / "uploads"
    up.mkdir()
    svc.database_path = str(dbp)
    svc.uploads_dir = str(up)
    monkeypatch.setattr(bs, "_current_key_fingerprint", lambda: CURRENT_FP)

    def boom():
        raise RuntimeError("secret unavailable")

    monkeypatch.setattr(pii_crypto, "export_secret", boom)
    out = tmp_path / "out.zip"
    svc._write_backup_zip(str(out), None, "2026-12-17T00:00:00", "d", False)
    with zipfile.ZipFile(out) as zf:
        info = json.loads(zf.read("backup_info.json"))
    assert bs.PII_KEY_SECRET_FIELD not in info
    assert info[bs.KEY_FINGERPRINT_FIELD] == CURRENT_FP
