"""PII 密钥接管前留档（可追溯）—— 覆盖 archive_secret 与 adopt_secret 的留档分支。

背景：`adopt_secret` 覆盖本机 runtime 密钥是**不可逆**的，旧密钥丢了本机既有密文就
永久不可解。本组用例锁定「先留档、再覆盖；留档失败必须中止」这一不变量。

弱断言自查：把 `adopt_secret` 里的 `archive_secret(...)` 一行删掉，
`test_adopt_archives_before_overwrite` / `test_adopt_archives_old_key_to_history_file`
必须失败；把「留档失败即中止」改成吞异常，`test_adopt_aborts_when_archive_fails` 必须失败。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.core import pii_crypto
from app.utils import runtime_secrets as rs


@pytest.fixture(autouse=True)
def _clean_key_cache():
    """每个用例前后清派生密钥缓存，避免跨用例串密钥。"""
    pii_crypto.reset_key_cache()
    yield
    pii_crypto.reset_key_cache()


# ── adopt_secret：留档分支 ────────────────────────────────────────────────


def test_adopt_archives_before_overwrite(monkeypatch):
    """本机有不同旧密钥 → 先留档（带旧指纹）再覆盖，顺序不可颠倒。"""
    monkeypatch.setattr("app.core.config.settings", SimpleNamespace(ENCRYPTION_KEY=""))
    calls: list = []
    monkeypatch.setattr(rs, "get_secret", lambda _k: "old-secret")
    monkeypatch.setattr(
        rs, "archive_secret",
        lambda key, value, *, fingerprint: calls.append(("archive", key, value, fingerprint)),
    )
    monkeypatch.setattr(rs, "set_secret", lambda k, v: calls.append(("set", k, v)))
    monkeypatch.setattr(pii_crypto, "key_fingerprint", lambda: "new-fp")

    assert pii_crypto.adopt_secret("backup-secret") == "new-fp"
    assert [c[0] for c in calls] == ["archive", "set"]
    assert calls[0][1:] == (
        "PII_AESSIV_KEY", "old-secret", pii_crypto._fingerprint_of("old-secret"),
    )
    assert calls[1][1:] == ("PII_AESSIV_KEY", "backup-secret")


def test_adopt_skips_archive_when_same_secret(monkeypatch):
    """旧密钥与新密钥相同 → 无可追溯风险，不留档（避免无意义堆积）。"""
    monkeypatch.setattr("app.core.config.settings", SimpleNamespace(ENCRYPTION_KEY=""))
    archived: list = []
    monkeypatch.setattr(rs, "get_secret", lambda _k: "backup-secret")
    monkeypatch.setattr(rs, "archive_secret", lambda *a, **kw: archived.append(a))
    monkeypatch.setattr(rs, "set_secret", lambda *_a, **_kw: None)
    monkeypatch.setattr(pii_crypto, "key_fingerprint", lambda: "same-fp")

    assert pii_crypto.adopt_secret("backup-secret") == "same-fp"
    assert archived == []


def test_adopt_skips_archive_when_no_existing_secret(monkeypatch):
    """本机还没有 PII 密钥（空库首装）→ 没有旧密钥可留档。"""
    monkeypatch.setattr("app.core.config.settings", SimpleNamespace(ENCRYPTION_KEY=""))
    archived: list = []
    monkeypatch.setattr(rs, "get_secret", lambda _k: "")
    monkeypatch.setattr(rs, "archive_secret", lambda *a, **kw: archived.append(a))
    written: list = []
    monkeypatch.setattr(rs, "set_secret", lambda k, v: written.append((k, v)))
    monkeypatch.setattr(pii_crypto, "key_fingerprint", lambda: "new-fp")

    assert pii_crypto.adopt_secret("backup-secret") == "new-fp"
    assert archived == []
    assert written == [("PII_AESSIV_KEY", "backup-secret")]


def test_adopt_skips_archive_when_env_equals_backup_key(monkeypatch):
    """env 已固定为同一把密钥 → 生效密钥不变，不留档（行为与改造前一致）。"""
    monkeypatch.setattr(
        "app.core.config.settings", SimpleNamespace(ENCRYPTION_KEY="backup-secret")
    )
    archived: list = []
    monkeypatch.setattr(rs, "archive_secret", lambda *a, **kw: archived.append(a))
    monkeypatch.setattr(rs, "get_secret", lambda _k: "runtime-other")
    monkeypatch.setattr(rs, "set_secret", lambda *_a, **_kw: None)
    monkeypatch.setattr(pii_crypto, "key_fingerprint", lambda: "env-fp")

    assert pii_crypto.adopt_secret("backup-secret") == "env-fp"
    assert archived == []


def test_adopt_aborts_when_archive_fails(monkeypatch):
    """留档失败必须中止接管：宁可 409（库未被覆盖）也不让旧密钥无声消失。"""
    monkeypatch.setattr("app.core.config.settings", SimpleNamespace(ENCRYPTION_KEY=""))
    monkeypatch.setattr(rs, "get_secret", lambda _k: "old-secret")

    def _boom(*_a, **_kw):
        raise RuntimeError("disk full")

    monkeypatch.setattr(rs, "archive_secret", _boom)
    written: list = []
    monkeypatch.setattr(rs, "set_secret", lambda k, v: written.append((k, v)))

    with pytest.raises(RuntimeError, match="disk full"):
        pii_crypto.adopt_secret("backup-secret")
    assert written == []


def test_fingerprint_of_matches_key_fingerprint(monkeypatch):
    """留档用的指纹必须与界面/备份展示的 key_fingerprint 同口径。"""
    secret = "s" * 40
    monkeypatch.setattr("app.core.config.settings", SimpleNamespace(ENCRYPTION_KEY=secret))
    assert pii_crypto._fingerprint_of(secret) == pii_crypto.key_fingerprint()


def test_adopt_archives_old_key_to_history_file(tmp_path, monkeypatch):
    """真实文件链路：旧密钥落盘留档、运行时密钥被覆盖、返回新指纹。"""
    secrets_file = tmp_path / "runtime_secrets.json"
    secrets_file.write_text(
        json.dumps({"PII_AESSIV_KEY": "old-secret-value"}), encoding="utf-8"
    )
    monkeypatch.setenv("RUNTIME_SECRETS_FILE", str(secrets_file))
    monkeypatch.setattr("app.core.config.settings", SimpleNamespace(ENCRYPTION_KEY=""))

    new_fp = pii_crypto.adopt_secret("new-secret-value")

    stored = json.loads(secrets_file.read_text(encoding="utf-8"))
    assert stored["PII_AESSIV_KEY"] == "new-secret-value"

    old_fp = pii_crypto._fingerprint_of("old-secret-value")
    archive = tmp_path / "pii-key-history" / ("PII_AESSIV_KEY-%s.json" % old_fp)
    assert archive.exists()
    payload = json.loads(archive.read_text(encoding="utf-8"))
    assert payload["key"] == "PII_AESSIV_KEY"
    assert payload["fingerprint"] == old_fp
    assert payload["value"] == "old-secret-value"
    assert payload["archived_at"]
    assert new_fp == pii_crypto._fingerprint_of("new-secret-value")


# ── archive_secret 本体 ──────────────────────────────────────────────────


def test_archive_secret_writes_json(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNTIME_SECRETS_FILE", str(tmp_path / "runtime_secrets.json"))
    path = rs.archive_secret("PII_AESSIV_KEY", "old", fingerprint="ab12")
    assert path == tmp_path / "pii-key-history" / "PII_AESSIV_KEY-ab12.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload == {
        "key": "PII_AESSIV_KEY",
        "fingerprint": "ab12",
        "archived_at": payload["archived_at"],
        "value": "old",
    }
    assert payload["archived_at"]


def test_archive_secret_is_idempotent(tmp_path, monkeypatch):
    """同指纹重复留档不重写（内容必然相同），避免目录无限膨胀。"""
    monkeypatch.setenv("RUNTIME_SECRETS_FILE", str(tmp_path / "runtime_secrets.json"))
    first = rs.archive_secret("PII_AESSIV_KEY", "old", fingerprint="ab12")
    raw = first.read_text(encoding="utf-8")
    second = rs.archive_secret("PII_AESSIV_KEY", "old", fingerprint="ab12")
    assert second == first
    assert second.read_text(encoding="utf-8") == raw


def test_archive_secret_raises_when_write_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNTIME_SECRETS_FILE", str(tmp_path / "runtime_secrets.json"))

    def _boom(*_a, **_kw):
        raise OSError("read-only fs")

    monkeypatch.setattr(rs, "_atomic_write_json", _boom)
    with pytest.raises(RuntimeError, match="无法留档"):
        rs.archive_secret("PII_AESSIV_KEY", "old", fingerprint="ab12")


@pytest.mark.parametrize("bad", ["", "zz", "ab/12", "../x"])
def test_archive_secret_rejects_non_hex_fingerprint(tmp_path, monkeypatch, bad):
    """指纹进文件名：非十六进制（含路径分隔符）一律拒绝，杜绝写到目录外。"""
    monkeypatch.setenv("RUNTIME_SECRETS_FILE", str(tmp_path / "runtime_secrets.json"))
    with pytest.raises(ValueError):
        rs.archive_secret("PII_AESSIV_KEY", "old", fingerprint=bad)
