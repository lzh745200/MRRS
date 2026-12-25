"""备份恢复接管 PII 密钥的失败回滚不变量。

背景：恢复不同密钥机器的备份时，``_enforce_key_fingerprint`` 会先调用
``adopt_secret`` 覆盖本机 PII 密钥（旧密钥已留档到 pii-key-history），再继续
做快照/解包/校验/迁移/写回。若后续任一步失败，``_rollback_to_snapshots`` 只
回滚数据库与上传目录，**不会把 PII 密钥换回旧值** —— 生产库回到旧密钥加密的
状态，而 current key 已是备份里的新密钥，敏感字段全部解不开。

本组用例锁定两条不变量：
1. 备份包内 ``pii_key_secret`` 的实算指纹与 ``key_fingerprint`` 不一致时，
   不得调用 ``adopt_secret``（否则先换 key 再拒绝，现场库立刻不可读）；
2. 接管成功后的恢复若在后续步骤失败（如备份包缺库），必须把运行时 PII 密钥
   还原为接管前的值，使未改动的现场库仍可解密。
"""

from __future__ import annotations

import json
import os
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from app.core import pii_crypto
from app.core.config import settings
from app.services import backup_service as bs
from app.services.backup_service import BackupKeyMismatchError, BackupRestoreError, BackupService

CURRENT_FP = "0123456789abcdef"
OTHER_FP = "fedcba9876543210"


@pytest.fixture(autouse=True)
def _reset_pii_key_cache():
    pii_crypto.reset_key_cache()
    yield
    pii_crypto.reset_key_cache()


def _zip_with_info(tmp_path, info: dict, with_db: bool = False) -> str:
    path = tmp_path / "b.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("backup_info.json", json.dumps(info, ensure_ascii=False))
        if with_db:
            zf.writestr("data/rural_revitalization.db", b"SQLite format 3\x00")
        else:
            zf.writestr("uploads/f.txt", "x")
    return str(path)


def _svc() -> BackupService:
    svc = BackupService.__new__(BackupService)
    svc._audit_key_mismatch = lambda **kwargs: None  # type: ignore[method-assign]
    return svc


def _make_svc(mock_db, backup_dir, db_path, uploads_dir):
    with patch("os.makedirs"), \
         patch("app.utils.paths.get_database_path", return_value=Path(db_path)), \
         patch("app.utils.paths.get_uploads_path", return_value=Path(uploads_dir)), \
         patch("app.utils.paths.get_runtime_uploads_path", return_value=Path(uploads_dir)), \
         patch("os.getenv") as mock_getenv:
        mock_getenv.side_effect = lambda k, d=None: {
            "INCREMENTAL_BACKUP_ENABLED": "true",
            "BACKUP_COMPRESSION_LEVEL": "6",
        }.get(k, d)
        return BackupService(db=mock_db, backup_dir=backup_dir)


# ── 1. 指纹自洽性：secret 与 key_fingerprint 不一致 → 不得接管 ──────────────


def test_mismatched_secret_fingerprint_never_adopts(tmp_path, monkeypatch):
    """备份元数据自相矛盾（secret 实算指纹 ≠ 声明指纹）时不得先改本机密钥。"""
    backup_fp = "1111111111111111"
    secret = "tampered-secret-" + "x" * 32
    assert pii_crypto._fingerprint_of(secret) != backup_fp
    zip_path = _zip_with_info(
        tmp_path,
        {bs.KEY_FINGERPRINT_FIELD: backup_fp, bs.PII_KEY_SECRET_FIELD: secret},
    )
    monkeypatch.setattr(bs, "_current_key_fingerprint", lambda: CURRENT_FP)
    monkeypatch.setattr(bs, "verify_backup_origin", lambda _p: True)
    adopt_calls = []

    def fake_adopt(value):
        adopt_calls.append(value)
        return pii_crypto._fingerprint_of(value)

    monkeypatch.setattr(pii_crypto, "adopt_secret", fake_adopt)
    with pytest.raises(BackupKeyMismatchError):
        _svc()._enforce_key_fingerprint(zip_path, zip_path, allow_key_mismatch=False)

    assert adopt_calls == [], "secret 与声明指纹不自洽时不得调用 adopt_secret"


def test_mismatched_secret_fingerprint_forced_also_does_not_adopt(tmp_path, monkeypatch):
    """即使显式强制恢复，也不能默默把本机密钥换成“自相矛盾”的 secret。"""
    backup_fp = "1111111111111111"
    secret = "tampered-secret-" + "y" * 32
    zip_path = _zip_with_info(
        tmp_path,
        {bs.KEY_FINGERPRINT_FIELD: backup_fp, bs.PII_KEY_SECRET_FIELD: secret},
    )
    monkeypatch.setattr(bs, "_current_key_fingerprint", lambda: CURRENT_FP)
    monkeypatch.setattr(bs, "verify_backup_origin", lambda _p: True)
    adopt_calls = []
    monkeypatch.setattr(
        pii_crypto, "adopt_secret", lambda value: adopt_calls.append(value) or "whatever"
    )

    result = _svc()._enforce_key_fingerprint(zip_path, zip_path, allow_key_mismatch=True)

    assert adopt_calls == []
    assert result is not None and result.get("forced") is True


# ── 2. 接管后恢复失败 → 密钥必须回滚 ───────────────────────────────────────


def test_failed_restore_after_adoption_restores_previous_pii_key(tmp_path, mock_db, monkeypatch):
    secrets_file = tmp_path / "runtime_secrets.json"
    old_secret = "old-secret-" + "a" * 48
    new_secret = "backup-secret-" + "b" * 48
    secrets_file.write_text(json.dumps({"PII_AESSIV_KEY": old_secret}), encoding="utf-8")
    monkeypatch.setenv("RUNTIME_SECRETS_FILE", str(secrets_file))
    monkeypatch.setattr(settings, "ENCRYPTION_KEY", "")
    old_fp = pii_crypto._fingerprint_of(old_secret)
    new_fp = pii_crypto._fingerprint_of(new_secret)

    bdir = str(tmp_path / "backups")
    db_path = str(tmp_path / "data" / "rural_revitalization.db")
    up_dir = str(tmp_path / "uploads")
    os.makedirs(bdir)
    os.makedirs(up_dir)
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    Path(db_path).write_bytes(b"orig-db")
    svc = _make_svc(mock_db, bdir, db_path, up_dir)

    # 备份包缺数据库（后续步骤会失败），但携带可接管的新密钥
    monkeypatch.setattr(bs, "verify_backup_origin", lambda _p: True)
    zip_path = _zip_with_info(
        tmp_path,
        {
            bs.KEY_FINGERPRINT_FIELD: new_fp,
            bs.PII_KEY_SECRET_FIELD: new_secret,
        },
    )

    with pytest.raises(BackupRestoreError):
        svc.restore_backup(zip_path)

    stored = json.loads(secrets_file.read_text(encoding="utf-8"))
    assert stored["PII_AESSIV_KEY"] == old_secret, "恢复失败后运行时 PII 密钥必须回滚为原值"
    assert pii_crypto.key_fingerprint() == old_fp

    # 旧密钥仍可用（现场库未被替换）；旧密钥留档仍可追溯
    assert pii_crypto.encrypt_pii("13800138000").startswith("enc.v1:")
    archive = tmp_path / "pii-key-history" / f"PII_AESSIV_KEY-{old_fp}.json"
    assert archive.exists()


# ── 3. 回滚辅助函数的降级路径（OSError 收窄后的分支） ───────────────────────


def test_read_runtime_pii_secret_returns_none_on_oserror(monkeypatch):
    """读运行时密钥抛 OSError（权限/只读盘）→ 返回 None，调用方据此跳过回滚。"""
    from app.utils import runtime_secrets

    def boom(_key):
        raise OSError("permission denied")

    monkeypatch.setattr(runtime_secrets, "get_secret", boom)
    assert bs._read_runtime_pii_secret() is None


def test_read_runtime_pii_secret_returns_none_when_absent(monkeypatch):
    """本机尚无运行时密钥（get_secret 返回空）→ None，不视为错误。"""
    from app.utils import runtime_secrets

    monkeypatch.setattr(runtime_secrets, "get_secret", lambda _key: "")
    assert bs._read_runtime_pii_secret() is None


def test_read_runtime_pii_secret_returns_stripped_value(monkeypatch):
    from app.utils import runtime_secrets

    monkeypatch.setattr(runtime_secrets, "get_secret", lambda _key: "  secret-value  ")
    assert bs._read_runtime_pii_secret() == "secret-value"


def test_restore_runtime_pii_secret_requires_previous_value():
    """没有记录接管前的密钥时不得写回 None（会把密钥清成空）。"""
    assert bs._restore_runtime_pii_secret(None) is False
    assert bs._restore_runtime_pii_secret("") is False


def test_restore_runtime_pii_secret_writes_back_and_resets_cache(monkeypatch):
    from app.utils import runtime_secrets

    written = []
    resets = []
    monkeypatch.setattr(
        runtime_secrets, "set_secret", lambda k, v: written.append((k, v))
    )
    monkeypatch.setattr(pii_crypto, "reset_key_cache", lambda: resets.append(1))

    assert bs._restore_runtime_pii_secret("old-secret") is True
    assert written == [("PII_AESSIV_KEY", "old-secret")]
    assert resets == [1]


def test_restore_runtime_pii_secret_reports_failure_on_oserror(monkeypatch):
    """写回失败（磁盘满/权限）→ 返回 False，调用方需人工按留档恢复。"""
    from app.utils import runtime_secrets

    def boom(_key, _value):
        raise OSError("disk full")

    monkeypatch.setattr(runtime_secrets, "set_secret", boom)
    assert bs._restore_runtime_pii_secret("old-secret") is False


def test_restore_runtime_pii_secret_reports_failure_on_runtime_error(monkeypatch):
    """set_secret 契约把所有写盘失败包装为 RuntimeError → 不得向上抛顶替回滚流程。"""
    from app.utils import runtime_secrets

    def boom(_key, _value):
        raise RuntimeError("无法持久化密钥 PII_AESSIV_KEY: permission denied")

    monkeypatch.setattr(runtime_secrets, "set_secret", boom)
    assert bs._restore_runtime_pii_secret("old-secret") is False


def test_runtime_error_key_restore_does_not_block_db_rollback(tmp_path, mock_db, monkeypatch):
    """密钥回滚写盘抛 RuntimeError 时，库回滚仍必须执行且异常被包装为 BackupRestoreError。"""
    from app.utils import runtime_secrets

    bdir = str(tmp_path / "backups")
    db_path = str(tmp_path / "data" / "rural_revitalization.db")
    up_dir = str(tmp_path / "uploads")
    os.makedirs(bdir)
    os.makedirs(up_dir)
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    Path(db_path).write_bytes(b"orig-db")
    svc = _make_svc(mock_db, bdir, db_path, up_dir)
    monkeypatch.setattr(
        svc,
        "_enforce_key_fingerprint",
        lambda *_a, **_kw: {
            "adopted": True,
            "backup_fingerprint": "fp",
            "current_fingerprint": "fp",
            "_previous_secret": "old-secret",
        },
    )
    monkeypatch.setattr(svc, "_create_snapshots", lambda: (str(tmp_path / "s.db"), str(tmp_path / "s_up")))
    monkeypatch.setattr(svc, "_cleanup_snapshots", lambda *_a: None)
    monkeypatch.setattr(svc, "_cleanup_temp", lambda *_a: None)
    monkeypatch.setattr(svc, "_validate_backup_schema_version", lambda *_a: None)

    def fail_set_secret(_key, _value):
        raise RuntimeError("无法持久化密钥 PII_AESSIV_KEY: permission denied")

    monkeypatch.setattr(runtime_secrets, "set_secret", fail_set_secret)
    rolled = []
    monkeypatch.setattr(svc, "_rollback_to_snapshots", lambda *_a: rolled.append(True))

    def fail_db_restore(_temp_dir):
        svc._db_replaced = True
        raise RuntimeError("disk full")

    monkeypatch.setattr(svc, "_restore_database_from_backup", fail_db_restore)

    with pytest.raises(BackupRestoreError, match="已回滚到原始状态"):
        svc.restore_backup(_zip_with_info(tmp_path, {}, with_db=True))
    assert rolled == [True], "密钥回滚失败不得跳过快照回滚"


def test_adopted_success_message_does_not_claim_cross_key_unreadable(tmp_path, mock_db, monkeypatch):
    """自动接管成功的恢复结果文案必须说明密钥已接管、敏感字段可读（非"不可读"）。"""
    bdir = str(tmp_path / "backups")
    db_path = str(tmp_path / "data" / "rural_revitalization.db")
    up_dir = str(tmp_path / "uploads")
    os.makedirs(bdir)
    os.makedirs(up_dir)
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    Path(db_path).write_bytes(b"orig-db")
    svc = _make_svc(mock_db, bdir, db_path, up_dir)
    monkeypatch.setattr(
        svc,
        "_enforce_key_fingerprint",
        lambda *_a, **_kw: {
            "adopted": True,
            "backup_fingerprint": "fp",
            "current_fingerprint": "fp",
            "_previous_secret": "old-secret",
        },
    )
    monkeypatch.setattr(svc, "_create_snapshots", lambda: (str(tmp_path / "s.db"), str(tmp_path / "s_up")))
    monkeypatch.setattr(svc, "_cleanup_snapshots", lambda *_a: None)
    monkeypatch.setattr(svc, "_cleanup_temp", lambda *_a: None)
    monkeypatch.setattr(svc, "_validate_backup_schema_version", lambda *_a: None)
    monkeypatch.setattr(svc, "_restore_database_from_backup", lambda _d: True)
    monkeypatch.setattr(svc, "_migrate_restored_database", lambda: None)
    monkeypatch.setattr(svc, "_verify_restored_pii_decryptable", lambda: None)
    monkeypatch.setattr(svc, "_restore_uploads_from_backup", lambda _d: True)

    result = svc.restore_backup(_zip_with_info(tmp_path, {}, with_db=True))
    assert result["success"] is True
    assert result["key_mismatch"]["adopted"] is True
    assert "_previous_secret" not in result["key_mismatch"]
    assert "自动接管" in result["message"]
    assert "不可读" not in result["message"]


# ── 4. 闸门内部的两条回滚分支 ───────────────────────────────────────────────


def test_adopt_raises_restores_previous_secret(tmp_path, monkeypatch):
    """adopt_secret 抛错时，闸门必须先把本机密钥换回去再抛 409。"""
    monkeypatch.setattr(bs, "verify_backup_origin", lambda _p: True)
    secret = "backup-secret-" + "e" * 40
    zip_path = _zip_with_info(
        tmp_path,
        {
            bs.KEY_FINGERPRINT_FIELD: pii_crypto._fingerprint_of(secret),
            bs.PII_KEY_SECRET_FIELD: secret,
        },
    )
    monkeypatch.setattr(bs, "_current_key_fingerprint", lambda: CURRENT_FP)
    monkeypatch.setattr(bs, "_read_runtime_pii_secret", lambda: "old-secret")
    restored = []
    monkeypatch.setattr(
        bs, "_restore_runtime_pii_secret", lambda prev: restored.append(prev) or True
    )

    def boom(_value):
        raise RuntimeError("ENCRYPTION_KEY 冲突")

    monkeypatch.setattr(pii_crypto, "adopt_secret", boom)
    with pytest.raises(BackupKeyMismatchError):
        _svc()._enforce_key_fingerprint(zip_path, zip_path, allow_key_mismatch=False)
    assert restored == ["old-secret"]


def test_adopt_returns_unexpected_fingerprint_rolls_back(tmp_path, monkeypatch):
    """adopt 成功但返回指纹仍与备份不符 → 回滚本机密钥，绝不停留在未验证的新值上。"""
    monkeypatch.setattr(bs, "verify_backup_origin", lambda _p: True)
    secret = "backup-secret-" + "g" * 40
    zip_path = _zip_with_info(
        tmp_path,
        {
            bs.KEY_FINGERPRINT_FIELD: pii_crypto._fingerprint_of(secret),
            bs.PII_KEY_SECRET_FIELD: secret,
        },
    )
    monkeypatch.setattr(bs, "_current_key_fingerprint", lambda: CURRENT_FP)
    monkeypatch.setattr(bs, "_read_runtime_pii_secret", lambda: "old-secret")
    restored = []
    monkeypatch.setattr(
        bs, "_restore_runtime_pii_secret", lambda prev: restored.append(prev) or True
    )
    monkeypatch.setattr(pii_crypto, "adopt_secret", lambda _v: "deadbeefdeadbeef")

    with pytest.raises(BackupKeyMismatchError):
        _svc()._enforce_key_fingerprint(zip_path, zip_path, allow_key_mismatch=False)
    assert restored == ["old-secret"]


def test_key_mismatch_error_after_adoption_restores_secret(tmp_path, mock_db, monkeypatch):
    """闸门接管成功后才抛 409 → 外层 except 必须把密钥换回接管前的值。

    构造方式：让真实闸门先跑完接管分支（写入 _previous_secret 并返回），
    紧接着在解包阶段抛 BackupKeyMismatchError，使 except 分支能读到
    adopted_previous_secret —— 这是唯一能覆盖该兜底分支的路径。
    """
    bdir = str(tmp_path / "backups")
    db_path = str(tmp_path / "data" / "rural_revitalization.db")
    up_dir = str(tmp_path / "uploads")
    os.makedirs(bdir)
    os.makedirs(up_dir)
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    Path(db_path).write_bytes(b"orig-db")
    svc = _make_svc(mock_db, bdir, db_path, up_dir)

    restored = []
    monkeypatch.setattr(
        bs, "_restore_runtime_pii_secret", lambda prev: restored.append(prev) or True
    )
    monkeypatch.setattr(bs, "_read_runtime_pii_secret", lambda: "old-secret")
    # 闸门正常接管成功（返回 adopted + _previous_secret）
    monkeypatch.setattr(
        svc,
        "_enforce_key_fingerprint",
        lambda *_a, **_kw: {
            "adopted": True,
            "backup_fingerprint": "fp",
            "current_fingerprint": "fp",
            "_previous_secret": "old-secret",
        },
    )
    # 随后步骤抛 409（保留原始异常类型，走 except BackupKeyMismatchError）
    monkeypatch.setattr(
        svc, "_create_snapshots", lambda: (_ for _ in ()).throw(BackupKeyMismatchError("late"))
    )

    with pytest.raises(BackupKeyMismatchError):
        svc.restore_backup(_zip_with_info(tmp_path, {}, with_db=True))
    assert restored == ["old-secret"]


def test_adopt_raises_without_previous_secret_skips_rollback(tmp_path, monkeypatch):
    """本机尚无运行时密钥 + 接管失败 → 无可回滚对象，直接抛 409（不写回 None）。"""
    monkeypatch.setattr(bs, "verify_backup_origin", lambda _p: True)
    secret = "backup-secret-" + "h" * 40
    zip_path = _zip_with_info(
        tmp_path,
        {
            bs.KEY_FINGERPRINT_FIELD: pii_crypto._fingerprint_of(secret),
            bs.PII_KEY_SECRET_FIELD: secret,
        },
    )
    monkeypatch.setattr(bs, "_current_key_fingerprint", lambda: CURRENT_FP)
    monkeypatch.setattr(bs, "_read_runtime_pii_secret", lambda: None)
    restored = []
    monkeypatch.setattr(
        bs, "_restore_runtime_pii_secret", lambda prev: restored.append(prev) or True
    )

    def boom(_value):
        raise RuntimeError("ENCRYPTION_KEY 冲突")

    monkeypatch.setattr(pii_crypto, "adopt_secret", boom)
    with pytest.raises(BackupKeyMismatchError):
        _svc()._enforce_key_fingerprint(zip_path, zip_path, allow_key_mismatch=False)
    # 没有旧密钥可写回：绝不能调用回滚（否则会把密钥清成 None）
    assert restored == []
