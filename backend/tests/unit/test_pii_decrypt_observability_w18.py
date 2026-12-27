"""W18-offline P1-1 回归：PII 解密失败必须可观测（不再静默）。

缺陷：换机/重装后密钥漂移，decrypt_pii 解密失败只写日志就原样返回密文 ——
用户在 UI 看到 enc.v1:... 却不知所以，继续编辑保存会把密文固化成永久损坏。
修复：失败计数/首末时间累计 + 诊断包暴露 decrypt_failures。
"""
import pytest
from unittest.mock import patch


@pytest.fixture(autouse=True)
def _reset_stats():
    from app.core.pii_crypto import reset_decrypt_failure_stats

    reset_decrypt_failure_stats()
    yield
    reset_decrypt_failure_stats()


@pytest.fixture
def _isolated_key(monkeypatch):
    """隔离密钥缓存：测试先加密（密钥 A），再强制换缓存密钥（密钥 B）。"""
    import app.core.pii_crypto as pc

    pc.reset_key_cache()
    yield pc
    pc.reset_key_cache()


class TestDecryptFailureObservability:
    def test_failed_decrypt_increments_counter(self, _isolated_key):
        """解密失败必须累计到 decrypt_failure_stats（不再只写日志）。"""
        from app.core import pii_crypto as pc

        ciphertext = pc.encrypt_pii("13800138000")
        assert pc.is_encrypted(ciphertext)

        # 模拟密钥漂移：清掉缓存并 patch 掉真实密钥加载，返回另一把钥匙
        pc.reset_key_cache()
        with patch.object(
            pc, "_load_key",
            side_effect=lambda: b"\\x01" * 64,
        ):
            result = pc.decrypt_pii(ciphertext)
        assert result == ciphertext             # 原样返回（不抛异常）
        stats = pc.decrypt_failure_stats()
        assert stats["count"] == 1
        assert stats["first_seen"] is not None
        assert stats["last_seen"] is not None

    def test_repeated_failure_keeps_first_seen(self, _isolated_key):
        """第二次失败不改写 first_seen（114->116 假弧：仅首次记录）。"""
        from app.core import pii_crypto as pc

        ciphertext = pc.encrypt_pii("13700137000")
        pc.reset_key_cache()
        with patch.object(pc, "_load_key", side_effect=lambda: b"\x02" * 64):
            pc.decrypt_pii(ciphertext)
            first_seen = pc.decrypt_failure_stats()["first_seen"]
            pc.decrypt_pii(ciphertext)
            stats = pc.decrypt_failure_stats()

        assert first_seen is not None
        assert stats["count"] == 2
        assert stats["first_seen"] == first_seen   # 首次时间不被后续失败覆盖
        assert stats["last_seen"] is not None

    def test_success_does_not_increment(self, _isolated_key):
        """解密成功不得计数。"""
        from app.core import pii_crypto as pc

        ct = pc.encrypt_pii("13900139000")
        assert pc.decrypt_pii(ct) == "13900139000"
        assert pc.decrypt_failure_stats()["count"] == 0

    def test_plain_value_bypasses_counter(self, _isolated_key):
        """历史明文（无标记）原样返回，不进解密路径也不计数。"""
        from app.core import pii_crypto as pc

        assert pc.decrypt_pii("13800138000") == "13800138000"
        assert pc.decrypt_failure_stats()["count"] == 0

    def test_failure_stats_are_isolated_by_data_space(self, _isolated_key):
        """恢复出的数据空间解密失败，不得污染默认空间状态卡的统计。"""
        from app.core import pii_crypto as pc
        from app.core.space_context import current_space

        space = "sp_0123456789abcdef"
        ciphertext = pc.encrypt_pii("13800138000")
        try:
            with current_space(space):
                pc.reset_key_cache()
                with patch.object(pc, "_load_key", side_effect=lambda: b"\x01" * 64):
                    pc.decrypt_pii(ciphertext)
                assert pc.decrypt_failure_stats()["distinct_values"] == 1
            assert pc.decrypt_failure_stats()["distinct_values"] == 0
        finally:
            pc.reset_decrypt_failure_stats(space)

    def test_diagnostics_exposes_decrypt_failures(self, db_session=None):
        """诊断包必须暴露 decrypt_failures（P1-1 的消费面）。"""
        import inspect

        import app.api.v1.system.diagnostics as diag

        src = inspect.getsource(diag)
        assert "decrypt_failures" in src
        assert "decrypt_failure_stats" in src


class TestDecryptFailureNoiseAndDedup:
    """2026-12-16 回归：日志降噪 + 去重计数。

    现场缺陷（`GET /messages/unread-count` 触发 ERROR）：`get_current_user` 每请求用 ORM
    加载 User 实体，而 `User.phone` 是 `EncryptedText` → 密钥漂移时**每个请求**都解密失败
    一次。实测 5 次请求产生 5 条 ERROR：前端轮询未读数时日志按请求数线性暴涨，把真正
    有用的信号淹没；且 `count` 反映的是"请求量"而非"数据损坏面"，运维判断不出影响范围。
    """

    def test_repeated_failure_logs_error_only_once(self, _isolated_key, caplog):
        """同一密文重复失败：只在首次打 ERROR，其余降级 DEBUG（消除日志风暴）。

        这是本轮修复的核心守护：若把降噪逻辑改回"每次失败都打 ERROR"，
        5 次失败会产生 5 条 ERROR，本用例转红。
        """
        import logging

        from app.core import pii_crypto as pc

        ciphertext = pc.encrypt_pii("13800138000")
        pc.reset_key_cache()
        with caplog.at_level(logging.DEBUG, logger="app.core.pii_crypto"):
            with patch.object(pc, "_load_key", side_effect=lambda: b"\x01" * 64):
                for _ in range(5):
                    pc.decrypt_pii(ciphertext)

        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        debugs = [r for r in caplog.records if r.levelno == logging.DEBUG]
        assert len(errors) == 1, "同一值重复失败只应产生 1 条 ERROR"
        assert len(debugs) == 4, "其余重复失败应降级为 DEBUG"
        # 调用次数仍如实累计（向后兼容语义不变）
        assert pc.decrypt_failure_stats()["count"] == 5

    def test_distinct_values_counts_unique_ciphertexts(self, _isolated_key):
        """distinct_values 必须按密文去重：3 个值各失败 2 次 → 去重数为 3 而非 6。

        确定性加密下同一明文恒得同一密文，故去重密文数 ≈ 去重明文数，
        这才是诊断包该回答的「解不开多少个字段值」。
        """
        from app.core import pii_crypto as pc

        cts = [pc.encrypt_pii(p) for p in ("13800138000", "13700137000", "13900139000")]
        pc.reset_key_cache()
        with patch.object(pc, "_load_key", side_effect=lambda: b"\x01" * 64):
            for ct in cts:
                pc.decrypt_pii(ct)
                pc.decrypt_pii(ct)

        stats = pc.decrypt_failure_stats()
        assert stats["count"] == 6, "调用次数按实际失败次数计"
        assert stats["distinct_values"] == 3, "受影响值数必须去重"
        assert stats["distinct_capped"] is False

    def test_error_log_includes_exception_type(self, _isolated_key, caplog):
        """ERROR 日志必须带异常类型名。

        cryptography 的 InvalidTag 的 str() 是空串，只写 `%s` 会让日志只剩固定文案，
        运维分不清是「密钥不匹配」还是「密文损坏」。
        """
        import logging

        from app.core import pii_crypto as pc

        ciphertext = pc.encrypt_pii("13800138000")
        pc.reset_key_cache()
        with caplog.at_level(logging.ERROR, logger="app.core.pii_crypto"):
            with patch.object(pc, "_load_key", side_effect=lambda: b"\x01" * 64):
                pc.decrypt_pii(ciphertext)

        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(errors) == 1
        assert "InvalidTag" in errors[0].getMessage()

    def test_distinct_cap_bounds_memory_and_flags_truncation(self, _isolated_key, monkeypatch):
        """去重集合必须有上界并标记截断，防止内存随失败值数量无限增长。"""
        from app.core import pii_crypto as pc

        monkeypatch.setattr(pc, "_DECRYPT_FAILURE_CAP", 3)
        pc.reset_decrypt_failure_stats()
        cts = [pc.encrypt_pii("138001380%02d" % i) for i in range(6)]
        pc.reset_key_cache()
        with patch.object(pc, "_load_key", side_effect=lambda: b"\x01" * 64):
            for ct in cts:
                pc.decrypt_pii(ct)

        stats = pc.decrypt_failure_stats()
        assert stats["count"] == 6, "调用次数不受上界影响"
        assert stats["distinct_values"] == 3, "去重数被上界截断"
        assert stats["distinct_capped"] is True, "必须标记截断，避免把截断值误读成全量"
        assert len(pc._seen_failure_fingerprints) == 3, "内存占用确有上界"

    def test_reset_clears_dedup_state_and_reenables_alert(self, _isolated_key, caplog):
        """reset 必须一并清空去重集合，且清空后同一值能**再次**告警。

        否则运维修好密钥后又出问题（或换一个字段暴露同一缺陷）时，
        告警会被上一次的指纹静默吞掉 —— 这是降噪最危险的回归方向。
        """
        import logging

        from app.core import pii_crypto as pc

        ciphertext = pc.encrypt_pii("13800138000")
        pc.reset_key_cache()
        with patch.object(pc, "_load_key", side_effect=lambda: b"\x01" * 64):
            pc.decrypt_pii(ciphertext)
        assert pc.decrypt_failure_stats()["distinct_values"] == 1
        assert len(pc._seen_failure_fingerprints) == 1

        pc.reset_decrypt_failure_stats()
        stats = pc.decrypt_failure_stats()
        assert stats["distinct_values"] == 0
        assert stats["distinct_capped"] is False
        assert len(pc._seen_failure_fingerprints) == 0, "去重集合必须一并清空"

        # 清空后同一值必须重新打 ERROR（不能被旧指纹吞掉）
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger="app.core.pii_crypto"):
            with patch.object(pc, "_load_key", side_effect=lambda: b"\x01" * 64):
                pc.decrypt_pii(ciphertext)
        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(errors) == 1, "reset 后同一值必须能再次告警"
        assert pc.decrypt_failure_stats()["distinct_values"] == 1

    def test_cap_reached_logs_transition_error_then_new_values_are_debug(
        self, _isolated_key, caplog, monkeypatch
    ):
        """B4：去重集合达上界后，新指纹不得再逐个打 ERROR（只打一条 transition）。

        2026-12-16 的降噪只覆盖「重复值」；达上限后每个**新**密文仍走 logger.error，
        密钥漂移时新值越多 ERROR 越多 —— 每请求 ERROR 风暴只是换了入口。要求：
        cap 内首见各 1 条 ERROR，第 cap+1 个新值打唯一一条「已达上限」ERROR，
        其后的新值全部 DEBUG；count / distinct_capped 语义不变。
        """
        import logging

        from app.core import pii_crypto as pc

        monkeypatch.setattr(pc, "_DECRYPT_FAILURE_CAP", 3)
        pc.reset_decrypt_failure_stats()
        cts = [pc.encrypt_pii("138001380%02d" % i) for i in range(8)]
        pc.reset_key_cache()
        with caplog.at_level(logging.DEBUG, logger="app.core.pii_crypto"):
            with patch.object(pc, "_load_key", side_effect=lambda: b"\x01" * 64):
                for ct in cts:
                    pc.decrypt_pii(ct)

        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        debugs = [r for r in caplog.records if r.levelno == logging.DEBUG]
        assert len(errors) == 4, "cap=3：3 条首见 ERROR + 1 条达上限 transition ERROR"
        assert "上限" in errors[-1].getMessage(), "transition ERROR 必须说明去重已达上限"
        assert len(debugs) == 4, "超上限的后续新值必须降级 DEBUG，不再逐个刷 ERROR"
        stats = pc.decrypt_failure_stats()
        assert stats["count"] == 8, "调用次数必须照常累计"
        assert stats["distinct_values"] == 3
        assert stats["distinct_capped"] is True
        assert len(pc._seen_failure_fingerprints) == 3

        # 已达上限后再次失败这批值（既有值）也不得新增任何 ERROR。
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger="app.core.pii_crypto"):
            with patch.object(pc, "_load_key", side_effect=lambda: b"\x01" * 64):
                for ct in cts:
                    pc.decrypt_pii(ct)
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert pc.decrypt_failure_stats()["count"] == 16

    def test_reset_clears_cap_transition_alert_so_it_can_fire_again(
        self, _isolated_key, caplog, monkeypatch
    ):
        """reset 必须一并清掉「达上限已告警」标记，否则新一批失败永远不再提示截断。"""
        import logging

        from app.core import pii_crypto as pc

        monkeypatch.setattr(pc, "_DECRYPT_FAILURE_CAP", 2)
        cts = [pc.encrypt_pii("137001370%02d" % i) for i in range(4)]
        pc.reset_key_cache()
        with patch.object(pc, "_load_key", side_effect=lambda: b"\x01" * 64):
            with caplog.at_level(logging.ERROR, logger="app.core.pii_crypto"):
                for ct in cts:
                    pc.decrypt_pii(ct)
        first_errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(first_errors) == 3, "cap=2：2 条首见 + 1 条达上限 transition"

        pc.reset_decrypt_failure_stats()
        caplog.clear()
        with patch.object(pc, "_load_key", side_effect=lambda: b"\x01" * 64):
            with caplog.at_level(logging.ERROR, logger="app.core.pii_crypto"):
                for ct in cts:
                    pc.decrypt_pii(ct)
        second_errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(second_errors) == 3, "reset 后达上限 transition 必须能再次告警"
        stats = pc.decrypt_failure_stats()
        assert stats["count"] == 4
        assert stats["distinct_values"] == 2
        assert stats["distinct_capped"] is True
