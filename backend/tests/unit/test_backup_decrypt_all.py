"""恢复自动接管双密钥 + 恢复后 PII 解密验证（覆盖全部 EncryptedText 列）。"""

from __future__ import annotations

import json
import sqlite3
import zipfile

import pytest
from cryptography.fernet import Fernet

from app.core import pii_crypto
from app.models import Base
from app.models.base import EncryptedText
from app.services import encryption_service as es
from app.services.backup_service import BackupRestoreError, BackupService


def _first_encrypted_col() -> tuple[str, str]:
    for tname, table in Base.metadata.tables.items():
        for col in table.columns:
            if isinstance(col.type, EncryptedText):
                return tname, col.name
    raise AssertionError("模型中应有 EncryptedText 列")


def _make_db(tmp_path, value: str) -> str:
    tname, cname = _first_encrypted_col()
    db = tmp_path / "restored.db"
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(f'CREATE TABLE "{tname}" (id INTEGER PRIMARY KEY, "{cname}" TEXT)')
        conn.execute(f'INSERT INTO "{tname}" ("{cname}") VALUES (?)', (value,))
        conn.commit()
    finally:
        conn.close()
    return str(db)


def _svc_with_db(path: str) -> BackupService:
    svc = BackupService.__new__(BackupService)
    svc.database_path = path
    return svc


def test_verify_pii_decryptable_passes_on_real_ciphertext(tmp_path):
    db = _make_db(tmp_path, pii_crypto.encrypt_pii("13800138000"))
    _svc_with_db(db)._verify_restored_pii_decryptable()


def test_verify_pii_decryptable_fails_and_asks_rollback(tmp_path, monkeypatch):
    db = _make_db(tmp_path, "enc.v1:undecryptable")
    monkeypatch.setattr(pii_crypto, "decrypt_pii", lambda v: v)
    with pytest.raises(BackupRestoreError) as exc:
        _svc_with_db(db)._verify_restored_pii_decryptable()
    assert "敏感字段解密验证失败" in str(exc.value)
    assert "已自动回滚" in str(exc.value)


def test_fernet_adopt_same_key_skips(tmp_path, monkeypatch):
    zpath = tmp_path / "b.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        from app.services.backup_service import FERNET_KEY_FIELD
        zf.writestr("backup_info.json", json.dumps({FERNET_KEY_FIELD: "k1"}))
    monkeypatch.setattr(es, "export_fernet_secret", lambda: "k1")
    monkeypatch.setattr(es, "adopt_fernet_secret", lambda s: pytest.fail("不应调用"))
    assert BackupService.__new__(BackupService)._adopt_fernet_from_backup(str(zpath)) is None


def test_fernet_adopt_different_key_returns_previous(tmp_path, monkeypatch):
    from app.services.backup_service import FERNET_KEY_FIELD

    zpath = tmp_path / "b.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("backup_info.json", json.dumps({FERNET_KEY_FIELD: "new-key"}))
    monkeypatch.setattr(es, "export_fernet_secret", lambda: "old-key")
    monkeypatch.setattr(es, "adopt_fernet_secret", lambda s: "new-fp")
    monkeypatch.setattr("app.services.backup_service._read_runtime_fernet_secret", lambda: "prev")
    assert BackupService.__new__(BackupService)._adopt_fernet_from_backup(str(zpath)) == "prev"


def test_rollback_adopted_keys_calls_both(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "app.services.backup_service._restore_runtime_pii_secret",
        lambda v: calls.append(("pii", v)),
    )
    monkeypatch.setattr(
        "app.services.backup_service._restore_runtime_fernet_secret",
        lambda v: calls.append(("fernet", v)),
    )
    BackupService._rollback_adopted_keys("p1", "f1")
    assert calls == [("pii", "p1"), ("fernet", "f1")]


def test_fernet_export_and_adopt_roundtrip(monkeypatch):
    key = Fernet.generate_key().decode()
    monkeypatch.setattr("app.core.config.settings", type("S", (), {"ENCRYPTION_KEY": key})())
    assert es.export_fernet_secret() == key
    assert es.fernet_fingerprint(key) == es.fernet_fingerprint(key)
    with pytest.raises(RuntimeError):
        es.adopt_fernet_secret(Fernet.generate_key().decode())

    monkeypatch.setattr("app.core.config.settings", type("S", (), {"ENCRYPTION_KEY": ""})())
    written = []
    monkeypatch.setattr("app.utils.runtime_secrets.set_secret", lambda k, v: written.append((k, v)))
    assert es.adopt_fernet_secret(key) == es.fernet_fingerprint(key)
    assert written == [("ENCRYPTION_FERNET_KEY", key)]
    with pytest.raises(ValueError):
        es.adopt_fernet_secret("not-a-fernet-key")
