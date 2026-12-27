# -*- coding: utf-8 -*-
"""审计链状态服务（状态卡 audit_chain 项数据源）回归测试。

锁定：流式校验（不 ``all()``）、断链定位、TTL 缓存命中与过期重算。
"""

import time

import pytest

from app.services import audit_chain_status as acs


@pytest.fixture(autouse=True)
def _reset_cache():
    acs.reset_cache()
    yield
    acs.reset_cache()


@pytest.fixture
def db(client):
    from app.core.database import SessionLocal

    session = SessionLocal()
    yield session
    session.close()


class TestCheck:
    def test_empty_table_is_ok(self, db):
        result = acs._check(db)
        assert result["ok"] is True
        assert result["broken_id"] is None
        assert result["rows_checked"] == 0
        assert result["checked_at"].endswith("+00:00")

    def test_valid_chain_counts_rows(self, db):
        from app.core.audit_v2 import append_audit_v2

        append_audit_v2(action="a", session=db, username="u")
        append_audit_v2(action="b", session=db, username="u")
        result = acs._check(db)
        assert result["ok"] is True
        assert result["rows_checked"] == 2

    def test_tampered_row_reports_broken_id(self, db):
        from app.core.audit_v2 import append_audit_v2

        row = append_audit_v2(action="a", session=db, username="u")
        row.payload_hash = "0" * 64
        db.commit()
        result = acs._check(db)
        assert result["ok"] is False
        assert result["broken_id"] == row.id


class TestCache:
    def test_second_call_uses_cache(self, db, monkeypatch):
        calls = {"n": 0}

        def fake_check(_db):
            calls["n"] += 1
            return {"ok": True, "broken_id": None, "rows_checked": 0, "checked_at": "t"}

        monkeypatch.setattr(acs, "_check", fake_check)
        first = acs.get_chain_status(db)
        second = acs.get_chain_status(db)
        assert calls["n"] == 1
        assert first == second
        assert first is not second  # 返回副本，调用方改不动缓存

    def test_stale_cache_recomputes(self, db, monkeypatch):
        calls = {"n": 0}

        def fake_check(_db):
            calls["n"] += 1
            return {"ok": True, "broken_id": None, "rows_checked": 0, "checked_at": "t"}

        monkeypatch.setattr(acs, "_check", fake_check)
        acs.get_chain_status(db)
        acs._cache["at"] = time.monotonic() - acs.TTL_SECONDS - 1
        acs.get_chain_status(db)
        assert calls["n"] == 2

    def test_cache_isolated_between_spaces(self, db, monkeypatch):
        """A 空间的缓存结果不能泄漏给 B 空间（反之亦然）。"""
        from app.core.space_context import current_space

        seen = []

        def fake_check(_db):
            from app.core.space_context import get_current_space_id

            seen.append(get_current_space_id())
            return {"ok": True, "broken_id": None, "rows_checked": 0, "checked_at": "t"}

        monkeypatch.setattr(acs, "_check", fake_check)
        with current_space("default"):
            first = acs.get_chain_status(db)
        with current_space("sp_0123456789abcdef"):
            second = acs.get_chain_status(db)

        assert seen == ["default", "sp_0123456789abcdef"]
        assert first == second

    def test_reset_cache_clears(self):
        acs._cache["status"] = {"ok": True}
        acs.reset_cache()
        assert acs._cache == {}
