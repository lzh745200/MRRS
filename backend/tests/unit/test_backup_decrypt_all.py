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
from app.services import backup_service as bs
from app.services import encryption_service as es
from app.services.backup_service import BackupRestoreError, BackupService


def _first_encrypted_col() -> tuple[str, str]:
    for tname, table in Base.metadata.tables.items():
        for col in table.columns:
            if isinstance(col.type, EncryptedText):
                return tname, col.name
    raise AssertionError("模型中应有 EncryptedText 列")


def _make_db(tmp_path, value: str, *, column_type: str = "TEXT") -> str:
    tname, cname = _first_encrypted_col()
    db = tmp_path / "restored.db"
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(f'CREATE TABLE "{tname}" (id INTEGER PRIMARY KEY, "{cname}" {column_type})')
        conn.execute(f'INSERT INTO "{tname}" ("{cname}") VALUES (?)', (value,))
        conn.commit()
    finally:
        conn.close()
    return str(db)


def _svc_with_db(path: str) -> BackupService:
    svc = BackupService.__new__(BackupService)
    svc.database_path = path
    return svc


def _zip_with_info(path, payload) -> str:
    with zipfile.ZipFile(path, "w") as zf:
        if payload is not None:
            zf.writestr("backup_info.json", json.dumps(payload))
    return str(path)


def test_verify_pii_decryptable_passes_on_real_ciphertext(tmp_path):
    db = _make_db(tmp_path, pii_crypto.encrypt_pii("13800138000"))
    assert _svc_with_db(db)._verify_restored_pii_decryptable() is None


def test_verify_pii_decryptable_fails_and_asks_rollback(tmp_path, monkeypatch):
    db = _make_db(tmp_path, "enc.v1:undecryptable")
    monkeypatch.setattr(pii_crypto, "decrypt_pii", lambda v: v)
    with pytest.raises(BackupRestoreError) as exc:
        _svc_with_db(db)._verify_restored_pii_decryptable()
    assert "敏感字段解密验证失败" in str(exc.value)
    assert "已自动回滚" in str(exc.value)


def test_verify_pii_decryptable_fails_when_decrypt_returns_none(tmp_path, monkeypatch):
    db = _make_db(tmp_path, pii_crypto.encrypt_pii("13800138000"))
    monkeypatch.setattr(pii_crypto, "decrypt_pii", lambda v: None)
    with pytest.raises(BackupRestoreError, match="敏感字段解密验证失败"):
        _svc_with_db(db)._verify_restored_pii_decryptable()


def test_verify_pii_decryptable_skips_missing_table_and_column(tmp_path):
    tname, _cname = _first_encrypted_col()
    db = tmp_path / "restored.db"
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(f'CREATE TABLE "{tname}" (id INTEGER PRIMARY KEY)')
        conn.commit()
    finally:
        conn.close()
    assert _svc_with_db(str(db))._verify_restored_pii_decryptable() is None


def test_verify_pii_decryptable_ignores_non_string_and_plaintext(tmp_path):
    tname, cname = _first_encrypted_col()
    db = tmp_path / "restored.db"
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(f'CREATE TABLE "{tname}" (id INTEGER PRIMARY KEY, "{cname}")')
        conn.execute(f'INSERT INTO "{tname}" ("{cname}") VALUES (?)', (123,))
        conn.execute(f'INSERT INTO "{tname}" ("{cname}") VALUES (?)', ("plain-text",))
        conn.commit()
    finally:
        conn.close()
    assert _svc_with_db(str(db))._verify_restored_pii_decryptable() is None


def test_read_runtime_fernet_secret_paths(monkeypatch):
    monkeypatch.setattr("app.utils.runtime_secrets.get_secret", lambda key: " key ")
    assert bs._read_runtime_fernet_secret() == "key"
    monkeypatch.setattr("app.utils.runtime_secrets.get_secret", lambda key: None)
    assert bs._read_runtime_fernet_secret() is None
    monkeypatch.setattr("app.utils.runtime_secrets.get_secret", lambda key: "   ")
    assert bs._read_runtime_fernet_secret() is None

    def boom(_key):
        raise OSError("disk error")

    monkeypatch.setattr("app.utils.runtime_secrets.get_secret", boom)
    assert bs._read_runtime_fernet_secret() is None


def test_restore_runtime_fernet_secret_paths(monkeypatch):
    assert bs._restore_runtime_fernet_secret(None) is True
    calls = []
    monkeypatch.setattr(
        "app.utils.runtime_secrets.set_secret",
        lambda key, value: calls.append((key, value)),
    )
    monkeypatch.setattr(es, "_reset_cipher_cache", lambda: calls.append("reset"))
    assert bs._restore_runtime_fernet_secret("prev") is True
    assert calls == [("ENCRYPTION_FERNET_KEY", "prev"), "reset"]

    def boom(_key, _value):
        raise RuntimeError("persist failed")

    monkeypatch.setattr("app.utils.runtime_secrets.set_secret", boom)
    assert bs._restore_runtime_fernet_secret("prev") is False


def test_attach_fernet_key_success_and_failure(monkeypatch):
    svc = BackupService.__new__(BackupService)
    info: dict = {}
    monkeypatch.setattr(es, "export_fernet_secret", lambda: "keyval")
    svc._attach_fernet_key(info)
    assert info == {bs.FERNET_KEY_FIELD: "keyval"}

    def boom():
        raise RuntimeError("secrets unavailable")

    monkeypatch.setattr(es, "export_fernet_secret", boom)
    info2: dict = {}
    svc._attach_fernet_key(info2)
    assert info2 == {}


def test_read_backup_fernet_secret_variants(tmp_path):
    zpath = _zip_with_info(tmp_path / "ok.zip", {bs.FERNET_KEY_FIELD: "  secret  "})
    assert BackupService._read_backup_fernet_secret(zpath) == "secret"

    zpath = _zip_with_info(tmp_path / "empty.zip", {bs.FERNET_KEY_FIELD: "   "})
    assert BackupService._read_backup_fernet_secret(zpath) is None

    zpath = _zip_with_info(tmp_path / "nonstr.zip", {bs.FERNET_KEY_FIELD: 123})
    assert BackupService._read_backup_fernet_secret(zpath) is None

    zpath = _zip_with_info(tmp_path / "noinfo.zip", None)
    assert BackupService._read_backup_fernet_secret(zpath) is None

    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"not a zip")
    assert BackupService._read_backup_fernet_secret(str(bad)) is None


def test_fernet_adopt_same_key_skips(tmp_path, monkeypatch):
    zpath = _zip_with_info(tmp_path / "b.zip", {bs.FERNET_KEY_FIELD: "k1"})
    monkeypatch.setattr(es, "export_fernet_secret", lambda: "k1")
    monkeypatch.setattr(es, "adopt_fernet_secret", lambda s: pytest.fail("不应调用"))
    assert BackupService.__new__(BackupService)._adopt_fernet_from_backup(zpath) is None


def test_fernet_adopt_different_key_returns_previous(tmp_path, monkeypatch):
    zpath = _zip_with_info(tmp_path / "b.zip", {bs.FERNET_KEY_FIELD: "new-key"})
    monkeypatch.setattr(es, "export_fernet_secret", lambda: "old-key")
    monkeypatch.setattr(es, "adopt_fernet_secret", lambda s: "new-fp")
    monkeypatch.setattr(bs, "verify_backup_origin", lambda _p: True)
    monkeypatch.setattr("app.services.backup_service._read_runtime_fernet_secret", lambda: "prev")
    assert BackupService.__new__(BackupService)._adopt_fernet_from_backup(zpath) == "prev"


def test_fernet_adopt_rejects_unverified_origin(tmp_path, monkeypatch):
    """来源认证不通过（非本机生成/被篡改/缺签名）→ 不得替换本机 Fernet 密钥。"""
    zpath = _zip_with_info(tmp_path / "b.zip", {bs.FERNET_KEY_FIELD: "new-key"})
    monkeypatch.setattr(es, "export_fernet_secret", lambda: "old-key")
    monkeypatch.setattr(es, "adopt_fernet_secret", lambda s: pytest.fail("不应调用"))
    assert BackupService.__new__(BackupService)._adopt_fernet_from_backup(zpath) is None


def test_fernet_adopt_without_backup_secret_skips(tmp_path):
    zpath = _zip_with_info(tmp_path / "nokey.zip", {"other": "value"})
    assert BackupService.__new__(BackupService)._adopt_fernet_from_backup(zpath) is None


def test_fernet_adopt_export_failure_still_adopts(tmp_path, monkeypatch):
    zpath = _zip_with_info(tmp_path / "b.zip", {bs.FERNET_KEY_FIELD: "new-key"})
    adopted = []

    def boom():
        raise RuntimeError("runtime secrets broken")

    monkeypatch.setattr(es, "export_fernet_secret", boom)
    monkeypatch.setattr(es, "adopt_fernet_secret", lambda s: adopted.append(s) or "fp")
    monkeypatch.setattr(bs, "verify_backup_origin", lambda _p: True)
    monkeypatch.setattr("app.services.backup_service._read_runtime_fernet_secret", lambda: "prev")
    assert BackupService.__new__(BackupService)._adopt_fernet_from_backup(zpath) == "prev"
    assert adopted == ["new-key"]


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


def test_rollback_adopted_keys_skips_missing(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "app.services.backup_service._restore_runtime_pii_secret",
        lambda v: calls.append(("pii", v)),
    )
    monkeypatch.setattr(
        "app.services.backup_service._restore_runtime_fernet_secret",
        lambda v: calls.append(("fernet", v)),
    )
    BackupService._rollback_adopted_keys(None, None)
    assert calls == []
    BackupService._rollback_adopted_keys("p1", None)
    assert calls == [("pii", "p1")]
    BackupService._rollback_adopted_keys(None, "f1")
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


def test_fernet_export_bytes_key_and_fallback(monkeypatch):
    key = Fernet.generate_key()
    monkeypatch.setattr("app.core.config.settings", type("S", (), {"ENCRYPTION_KEY": key})())
    assert es.export_fernet_secret() == key

    monkeypatch.setattr("app.core.config.settings", type("S", (), {"ENCRYPTION_KEY": "bad-key"})())
    seen = {}

    def fake_get_or_create(name, *, generate, require_persisted=False):
        seen["args"] = (name, require_persisted)
        return generate()

    monkeypatch.setattr("app.utils.runtime_secrets.get_or_create_secret", fake_get_or_create)
    exported = es.export_fernet_secret()
    assert seen["args"] == ("ENCRYPTION_FERNET_KEY", True)
    Fernet(exported.encode())

    monkeypatch.setattr("app.core.config.settings", type("S", (), {"ENCRYPTION_KEY": ""})())
    exported_empty = es.export_fernet_secret()
    assert seen["args"] == ("ENCRYPTION_FERNET_KEY", True)
    Fernet(exported_empty.encode())


def test_adopt_fernet_secret_edge_branches(monkeypatch):
    key = Fernet.generate_key().decode()
    written = []
    monkeypatch.setattr("app.utils.runtime_secrets.set_secret", lambda k, v: written.append((k, v)))
    monkeypatch.setattr(es, "_reset_cipher_cache", lambda: None)

    with pytest.raises(ValueError):
        es.adopt_fernet_secret("   ")

    monkeypatch.setattr("app.core.config.settings", type("S", (), {"ENCRYPTION_KEY": "bad-env"})())
    assert es.adopt_fernet_secret(key) == es.fernet_fingerprint(key)
    assert written == [("ENCRYPTION_FERNET_KEY", key)]

    monkeypatch.setattr("app.core.config.settings", type("S", (), {"ENCRYPTION_KEY": key})())
    written.clear()
    assert es.adopt_fernet_secret(key) == es.fernet_fingerprint(key)
    assert written == [("ENCRYPTION_FERNET_KEY", key)]


def test_restore_failure_rolls_back_both_adopted_keys(tmp_path, monkeypatch):
    svc = BackupService.__new__(BackupService)
    svc.database_path = str(tmp_path / "current.db")
    restored_calls = []
    monkeypatch.setattr(
        svc,
        "_enforce_key_fingerprint",
        lambda *_a, **_kw: {
            "adopted": True,
            "backup_fingerprint": "fp",
            "current_fingerprint": "fp",
            "_previous_secret": "old-pii",
        },
    )
    monkeypatch.setattr(svc, "_adopt_fernet_from_backup", lambda _src: "old-fernet")
    monkeypatch.setattr(
        svc, "_create_snapshots", lambda: (str(tmp_path / "s.db"), str(tmp_path / "s_up"))
    )

    def fail_db(_temp_dir):
        raise RuntimeError("disk full")

    monkeypatch.setattr(svc, "_restore_database_from_backup", fail_db)
    monkeypatch.setattr(
        bs, "_restore_runtime_pii_secret", lambda v: restored_calls.append(("pii", v)) or True
    )
    monkeypatch.setattr(
        bs,
        "_restore_runtime_fernet_secret",
        lambda v: restored_calls.append(("fernet", v)) or True,
    )
    zip_path = _zip_with_info(tmp_path / "no_db_info.zip", {})
    with pytest.raises(BackupRestoreError, match="未改动现有数据"):
        svc._restore_backup_impl(zip_path)
    assert restored_calls == [("pii", "old-pii"), ("fernet", "old-fernet")]


def test_restore_verification_failure_rolls_back_data_and_keys(tmp_path, monkeypatch):
    svc = _svc_with_db(_make_db(tmp_path, pii_crypto.MARKER + "not-decryptable"))
    restored_calls = []
    rolled = []
    monkeypatch.setattr(
        svc,
        "_enforce_key_fingerprint",
        lambda *_a, **_kw: {
            "adopted": True,
            "backup_fingerprint": "fp",
            "current_fingerprint": "fp",
            "_previous_secret": "old-pii",
        },
    )
    monkeypatch.setattr(svc, "_adopt_fernet_from_backup", lambda _src: "old-fernet")
    monkeypatch.setattr(
        svc, "_create_snapshots", lambda: (str(tmp_path / "s.db"), str(tmp_path / "s_up"))
    )

    def restore_db(_temp_dir):
        svc._db_replaced = True
        return True

    monkeypatch.setattr(svc, "_restore_database_from_backup", restore_db)
    monkeypatch.setattr(svc, "_migrate_restored_database", lambda: None)
    monkeypatch.setattr(
        bs, "_restore_runtime_pii_secret", lambda v: restored_calls.append(("pii", v)) or True
    )
    monkeypatch.setattr(
        bs,
        "_restore_runtime_fernet_secret",
        lambda v: restored_calls.append(("fernet", v)) or True,
    )
    monkeypatch.setattr(
        svc,
        "_rollback_to_snapshots",
        lambda db, up: rolled.append((db, up)),
    )
    zip_path = _zip_with_info(tmp_path / "bad_pii.zip", {})
    with pytest.raises(BackupRestoreError, match="已回滚到原始状态") as exc:
        svc._restore_backup_impl(zip_path)
    assert "敏感字段解密验证失败" in str(exc.value)
    assert restored_calls == [("pii", "old-pii"), ("fernet", "old-fernet")]
    assert rolled == [(str(tmp_path / "s.db"), str(tmp_path / "s_up"))]
