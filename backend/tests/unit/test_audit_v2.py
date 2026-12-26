"""B3：审计 v2（只追加 + 哈希链 + 并发串行）测试。"""
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from app.core.audit_v2 import (
    TRIGGER_SQL,
    append_audit_v2,
    append_audit_v2_safe,
    compute_payload_hash,
    verify_chain,
)
from app.models.audit_v2 import AuditLogV2


def _make_engine(tmp_path, name="audit_v2.db"):
    engine = sa.create_engine(
        f"sqlite:///{(tmp_path / name).as_posix()}",
        connect_args={"check_same_thread": False},
    )
    AuditLogV2.__table__.create(engine)
    with engine.begin() as conn:
        for _, sql in TRIGGER_SQL:
            conn.execute(sa.text(sql))
    return engine


class TestAppendAndChain:
    def test_append_with_session_builds_chain(self, tmp_path):
        engine = _make_engine(tmp_path)
        Session = sessionmaker(bind=engine)
        session = Session()
        try:
            append_audit_v2(action="a", session=session, username="u1", resource_id="1")
            append_audit_v2(action="b", session=session, username="u1", resource_id="2")
            append_audit_v2(action="c", session=session, username="u2", resource_id="3")
            rows = session.query(AuditLogV2).order_by(AuditLogV2.id.asc()).all()
        finally:
            session.close()
        assert len(rows) == 3
        assert rows[0].prev_hash is None
        assert rows[1].prev_hash == rows[0].payload_hash
        assert rows[2].prev_hash == rows[1].payload_hash
        ok, bad = verify_chain(rows)
        assert ok is True and bad is None
        engine.dispose()

    def test_append_with_explicit_status_and_level(self, tmp_path):
        engine = _make_engine(tmp_path, "explicit.db")
        Session = sessionmaker(bind=engine)
        session = Session()
        try:
            append_audit_v2(action="fail", session=session, status="failed", level="warning")
            rows = session.query(AuditLogV2).all()
        finally:
            session.close()
        assert rows[0].status == "failed"
        assert rows[0].level == "warning"
        ok, bad = verify_chain(rows)
        assert ok is True and bad is None
        engine.dispose()

    def test_append_uses_own_session_when_missing(self, tmp_path):
        engine = _make_engine(tmp_path, "own.db")
        Session = sessionmaker(bind=engine)
        with patch("app.core.space_registry.new_space_session", side_effect=lambda: Session()):
            entry = append_audit_v2(action="own", username="u")
        assert entry.id is not None
        session = Session()
        try:
            rows = session.query(AuditLogV2).all()
        finally:
            session.close()
        assert [r.action for r in rows] == ["own"]
        engine.dispose()

    def test_chain_continues_after_reopen(self, tmp_path):
        engine = _make_engine(tmp_path, "reopen.db")
        Session = sessionmaker(bind=engine)
        s = Session()
        append_audit_v2(action="a", session=s)
        append_audit_v2(action="b", session=s)
        s.close()
        engine.dispose()

        engine2 = sa.create_engine(f"sqlite:///{(tmp_path / 'reopen.db').as_posix()}")
        Session2 = sessionmaker(bind=engine2)
        s2 = Session2()
        append_audit_v2(action="c", session=s2)
        rows = s2.query(AuditLogV2).order_by(AuditLogV2.id.asc()).all()
        s2.close()
        ok, bad = verify_chain(rows)
        assert ok is True and bad is None and len(rows) == 3
        engine2.dispose()

    def test_concurrent_appends_are_serialized(self, tmp_path):
        engine = _make_engine(tmp_path, "concurrent.db")
        Session = sessionmaker(bind=engine)

        def worker(worker_id):
            session = Session()
            try:
                for i in range(5):
                    append_audit_v2(
                        action=f"t{worker_id}",
                        session=session,
                        username=f"u{worker_id}",
                        resource_id=str(i),
                    )
            finally:
                session.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        session = Session()
        try:
            rows = session.query(AuditLogV2).order_by(AuditLogV2.id.asc()).all()
        finally:
            session.close()
        ok, bad = verify_chain(rows)
        assert len(rows) == 20
        assert ok is True and bad is None
        engine.dispose()


class TestVerifyChain:
    def _row(self, id_, prev, payload):
        return SimpleNamespace(id=id_, prev_hash=prev, payload_hash=payload)

    def test_payload_mismatch(self):
        row = SimpleNamespace(
            id=7, user_id=None, username="u", principal_type=None, unit_code=None,
            action="a", resource_type=None, resource_id=None, details=None,
            status="success", level="info", prev_hash=None, payload_hash="bad",
        )
        ok, bad_id = verify_chain([row])
        assert ok is False and bad_id == 7

    def test_prev_hash_mismatch(self):
        first = SimpleNamespace(
            id=1, user_id=None, username="u", principal_type=None, unit_code=None,
            action="a", resource_type=None, resource_id=None, details=None,
            status="success", level="info", prev_hash=None,
        )
        first.payload_hash = compute_payload_hash(first)
        second = SimpleNamespace(
            id=2, user_id=None, username="u", principal_type=None, unit_code=None,
            action="b", resource_type=None, resource_id=None, details=None,
            status="success", level="info", prev_hash="wrong",
        )
        second.payload_hash = compute_payload_hash(second)
        ok, bad_id = verify_chain([first, second])
        assert ok is False and bad_id == 2


class _FakeQuery:
    def __init__(self, first_value):
        self._first = first_value

    def order_by(self, *args):
        return self

    def first(self):
        return self._first


class _FakeSession:
    def __init__(
        self, first_value=None, commit_error=False, rollback_error=False,
        close_error=False, integrity_failures=0,
    ):
        self._first = first_value
        self.commit_error = commit_error
        self.rollback_error = rollback_error
        self.close_error = close_error
        self.integrity_failures = integrity_failures
        self.commit_attempts = 0
        self.rolled_back = False
        self.closed = False

    def query(self, *args):
        return _FakeQuery(self._first)

    def add(self, obj):
        self.added = obj

    def commit(self):
        from sqlalchemy.exc import IntegrityError

        self.commit_attempts += 1
        if self.integrity_failures > 0:
            self.integrity_failures -= 1
            raise IntegrityError("stmt", {}, Exception("chain tail conflict"))
        if self.commit_error:
            raise RuntimeError("commit boom")

    def refresh(self, obj):
        pass

    def rollback(self):
        self.rolled_back = True
        if self.rollback_error:
            raise RuntimeError("rollback boom")

    def close(self):
        self.closed = True
        if self.close_error:
            raise RuntimeError("close boom")


class TestErrorPaths:
    def test_commit_failure_rolls_back_and_raises(self):
        fake = _FakeSession(commit_error=True)
        with pytest.raises(RuntimeError, match="commit boom"):
            append_audit_v2(action="x", session=fake)
        assert fake.rolled_back is True

    def test_rollback_failure_does_not_mask_original_error(self):
        fake = _FakeSession(commit_error=True, rollback_error=True)
        with pytest.raises(RuntimeError, match="commit boom"):
            append_audit_v2(action="x", session=fake)
        assert fake.rolled_back is True

    def test_own_session_close_failure_is_ignored(self):
        fake = _FakeSession(close_error=True)
        with patch("app.core.space_registry.new_space_session", return_value=fake):
            entry = append_audit_v2(action="x")
        assert entry.action == "x"
        assert fake.closed is True

    def test_safe_returns_false_on_failure(self):
        with patch("app.core.audit_v2.append_audit_v2", side_effect=RuntimeError("boom")):
            assert append_audit_v2_safe(action="x") is False

    def test_safe_returns_true_on_success(self):
        with patch("app.core.audit_v2.append_audit_v2", return_value=SimpleNamespace(id=1)):
            assert append_audit_v2_safe(action="x") is True

    def test_integrity_conflict_retries_then_succeeds(self):
        fake = _FakeSession(integrity_failures=1)
        entry = append_audit_v2(action="retry", session=fake)
        assert entry.action == "retry"
        assert fake.commit_attempts == 2
        assert fake.rolled_back is True

    def test_integrity_conflict_exhausted_raises(self):
        from sqlalchemy.exc import IntegrityError

        fake = _FakeSession(integrity_failures=10)
        with pytest.raises(IntegrityError):
            append_audit_v2(action="retry-fail", session=fake)
        assert fake.commit_attempts == 3


class TestChainTailUniqueIndex:
    def test_unique_chain_tail_index_rejects_fork(self, tmp_path):
        engine = _make_engine(tmp_path, "fork.db")
        Session = sessionmaker(bind=engine)
        s = Session()
        try:
            append_audit_v2(action="a", session=s)
            # 第二条根记录（prev_hash 归一后同样为 <root>）被唯一索引拒绝
            with pytest.raises(sa.exc.IntegrityError):
                s.execute(
                    sa.text(
                        "INSERT INTO audit_logs_v2 (action, status, level, prev_hash, payload_hash, created_at) "
                        "VALUES ('fork', 'success', 'info', NULL, 'x', CURRENT_TIMESTAMP)"
                    )
                )
            s.rollback()
        finally:
            s.close()
            engine.dispose()


class TestRetentionWhitelist:
    def test_audit_v2_not_in_cleanup_tables(self):
        from app.services import audit_retention_service

        labels = {row[1] for row in audit_retention_service._RETENTION_TABLES}
        assert "audit_logs_v2" not in labels
        assert "audit_logs_v2" not in audit_retention_service.DEFAULT_RETENTION_DAYS
