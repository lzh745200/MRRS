"""v1.19.12 多数据空间：``app.core.pii_crypto`` 空间密钥分支补测。

覆盖：上下文读取异常回退、空间密钥缓存命中/未命中、控制面行缺失、密钥文件为空、
指纹不匹配、非 RuntimeError 异常兜底、非默认空间导出密钥、禁止全局接管密钥。
"""

from __future__ import annotations

import pytest

from app.core import pii_crypto
from app.core.space_context import current_space

SPACE_ID = "sp_0123456789abcdef"


@pytest.fixture
def ctl(tmp_path, monkeypatch):
    from app.core import control_db as cdb
    from app.core import space_registry as reg
    from app.core.config import settings

    url = f"sqlite:///{(tmp_path / 'ctl' / 'control.db').as_posix()}"
    monkeypatch.setattr(settings, "CONTROL_DATABASE_URL", url)
    monkeypatch.setattr(settings, "SPACES_DIR", str(tmp_path / "spaces"))
    cdb.reset_control_db()
    cdb.init_control_db()
    reg.invalidate_space_cache()
    pii_crypto.reset_key_cache()
    yield tmp_path
    pii_crypto.reset_key_cache()
    for sid in list(reg._engines):
        reg.dispose_space_engine(sid)
    cdb.reset_control_db()


def _write_space_key(space_id: str, secret: str) -> str:
    """落盘空间密钥文件并写入控制面指纹行；返回指纹。"""
    from app.models.control import SpacePiiKey
    from app.core.control_db import control_session
    from app.utils.paths import get_space_paths

    sp = get_space_paths(space_id)
    sp.pii_key.parent.mkdir(parents=True, exist_ok=True)
    sp.pii_key.write_text(secret, encoding="utf-8")
    fp = pii_crypto._fingerprint_of(secret)
    with control_session() as db:
        db.add(
            SpacePiiKey(
                space_id=space_id,
                key_fingerprint=fp,
                key_file_relpath="keys/pii.key",
            )
        )
        db.commit()
    return fp


class TestCurrentSpaceIdFallback:
    def test_context_error_returns_default(self, monkeypatch):
        from app.core import space_context

        def boom():
            raise RuntimeError("context unavailable")

        monkeypatch.setattr(space_context, "get_current_space_id", boom)
        assert pii_crypto._current_space_id() == "default"


class TestLoadKeySpaceBranches:
    def test_cache_hit_returns_cached_bytes(self, ctl):
        cached = b"cached-derived-bytes"
        pii_crypto._space_key_cache[SPACE_ID] = cached
        with current_space(SPACE_ID):
            assert pii_crypto._load_key() is cached

    def test_no_control_row_raises_runtime_error(self, ctl):
        with current_space(SPACE_ID):
            with pytest.raises(RuntimeError, match="未配置 PII 密钥"):
                pii_crypto._load_key()
        # 失败不写入缓存
        assert SPACE_ID not in pii_crypto._space_key_cache

    def test_empty_secret_file_raises_runtime_error(self, ctl):
        _write_space_key(SPACE_ID, "seed-secret-" + "a" * 32)
        from app.utils.paths import get_space_paths

        # 清空文件内容（指纹不匹配之前先命中"为空"判断）
        get_space_paths(SPACE_ID).pii_key.write_text("   \n", encoding="utf-8")
        with current_space(SPACE_ID):
            with pytest.raises(RuntimeError, match="密钥为空"):
                pii_crypto._load_key()

    def test_fingerprint_mismatch_raises_runtime_error(self, ctl):
        _write_space_key(SPACE_ID, "right-secret-" + "b" * 32)
        from app.utils.paths import get_space_paths

        get_space_paths(SPACE_ID).pii_key.write_text(
            "tampered-secret-" + "c" * 32, encoding="utf-8"
        )
        with current_space(SPACE_ID):
            with pytest.raises(RuntimeError, match="指纹不匹配"):
                pii_crypto._load_key()

    def test_non_runtime_exception_wrapped_fail_closed(self, ctl, monkeypatch):
        from app.core import control_db as cdb

        def boom_session():
            raise OSError("control db locked")

        monkeypatch.setattr(cdb, "control_session", boom_session)
        with current_space(SPACE_ID):
            with pytest.raises(RuntimeError, match="密钥不可用"):
                pii_crypto._load_key()

    def test_happy_path_derives_and_caches_key(self, ctl):
        secret = "space-secret-" + "d" * 32
        _write_space_key(SPACE_ID, secret)
        with current_space(SPACE_ID):
            derived = pii_crypto._load_key()
            assert len(derived) == 64
            assert pii_crypto._space_key_cache[SPACE_ID] == derived
            # 第二次命中缓存（覆盖 cached is not None 分支）
            assert pii_crypto._load_key() is derived

    def test_default_space_still_uses_default_key_loader(self, monkeypatch):
        monkeypatch.setattr(pii_crypto, "_load_default_key", lambda: b"default-key")
        assert pii_crypto._load_key() == b"default-key"


class TestExportSecretAndAdoptSpace:
    def test_export_secret_non_default_reads_space_file(self, ctl):
        secret = "export-secret-" + "e" * 32
        _write_space_key(SPACE_ID, secret)
        with current_space(SPACE_ID):
            assert pii_crypto.export_secret() == secret

    def test_export_secret_non_default_empty_file_returns_none(self, ctl):
        from app.utils.paths import get_space_paths

        sp = get_space_paths(SPACE_ID)
        sp.pii_key.parent.mkdir(parents=True, exist_ok=True)
        sp.pii_key.write_text("", encoding="utf-8")
        with current_space(SPACE_ID):
            assert pii_crypto.export_secret() is None

    def test_adopt_secret_forbidden_in_non_default_space(self):
        with current_space(SPACE_ID):
            with pytest.raises(RuntimeError, match="禁止全局接管"):
                pii_crypto.adopt_secret("some-secret")
