"""v1.19.12 多数据空间：空间注册表与引擎缓存（app.core.space_registry）分支补测。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import SQLAlchemyError

from app.core import space_registry as reg
from app.core.config import settings


@pytest.fixture
def ctl(tmp_path, monkeypatch):
    from app.core import control_db as cdb

    url = f"sqlite:///{(tmp_path / 'ctl' / 'control.db').as_posix()}"
    monkeypatch.setattr(settings, "CONTROL_DATABASE_URL", url)
    monkeypatch.setattr(settings, "SPACES_DIR", str(tmp_path / "spaces"))
    cdb.reset_control_db()
    cdb.init_control_db()
    reg.invalidate_space_cache()
    yield tmp_path
    reg.invalidate_space_cache()
    for sid in list(reg._engines):
        reg.dispose_space_engine(sid)
    cdb.reset_control_db()


def test_get_space_invalid_id_raises(ctl):
    with pytest.raises(ValueError):
        reg.get_space("bad-id")


def test_get_space_returns_none_on_db_error(monkeypatch, ctl):
    from contextlib import contextmanager

    @contextmanager
    def broken_session():
        raise SQLAlchemyError("db down")
        yield  # pragma: no cover

    monkeypatch.setattr(reg, "control_session", broken_session)
    assert reg.get_space("sp_0123456789abcdef") is None


def test_get_space_caches_and_invalidates(ctl):
    row = reg.register_space("sp_0123456789abcdef", "空间A")
    assert row.id == "sp_0123456789abcdef"
    reg.invalidate_space_cache()
    first = reg.get_space("sp_0123456789abcdef")
    assert first is not None
    assert reg.get_space("sp_0123456789abcdef") is first  # 命中缓存
    reg.invalidate_space_cache("sp_0123456789abcdef")
    second = reg.get_space("sp_0123456789abcdef")
    assert second is not None and second is not first
    assert reg.get_space("sp_ffffffffffffffff") is None


def test_register_space_rejects_default_and_duplicate(ctl):
    with pytest.raises(ValueError):
        reg.register_space("default", "x")
    reg.register_space("sp_0123456789abcdef", "A")
    with pytest.raises(ValueError) as ei:
        reg.register_space("sp_0123456789abcdef", "B")
    assert "已存在" in str(ei.value)


def test_set_space_status_paths(ctl):
    with pytest.raises(ValueError):
        reg.set_space_status("default", "disabled")
    with pytest.raises(reg.SpaceUnavailableError):
        reg.set_space_status("sp_0123456789abcdef", "disabled")
    reg.register_space("sp_0123456789abcdef", "A")
    reg.set_space_status("sp_0123456789abcdef", "quarantined")
    row = reg.get_space("sp_0123456789abcdef")
    assert row is not None and row.status == "quarantined"


def test_list_spaces_active_only_ordering(ctl):
    reg.register_space("sp_0000000000000001", "one")
    reg.register_space("sp_0000000000000002", "two", status="disabled")
    all_rows = reg.list_spaces()
    assert [r.id for r in all_rows][0] == "default"
    active = reg.list_spaces(active_only=True)
    assert {r.id for r in active} == {"default", "sp_0000000000000001"}


def test_get_space_engine_default_delegates(monkeypatch, ctl):
    sentinel = object()
    import app.core.database as database

    monkeypatch.setattr(database, "engine", sentinel)
    assert reg.get_space_engine("default") is sentinel


def test_get_space_engine_cache_and_conflict(monkeypatch, ctl):
    reg.register_space("sp_0123456789abcdef", "A")
    paths = ctl / "spaces" / "sp_0123456789abcdef" / "database" / "rural_revitalization.db"
    paths.parent.mkdir(parents=True, exist_ok=True)
    eng = reg.get_space_engine("sp_0123456789abcdef")
    assert reg.get_space_engine("sp_0123456789abcdef") is eng
    assert "sp_0123456789abcdef" in reg._factories
    assert reg.get_space_session_factory("sp_0123456789abcdef") is reg._factories[
        "sp_0123456789abcdef"
    ]

    # 模拟缓存竞争：清掉 engines 但保留 setdefault 命中旧引擎
    real_new = reg._new_space_engine
    created: list[object] = []

    class FakeEngine:
        disposed = False

        def dispose(self):
            self.disposed = True

    def fake_new(path):
        e = FakeEngine()
        created.append(e)
        return e

    monkeypatch.setattr(reg, "_new_space_engine", fake_new)
    reg._engines.pop("sp_0123456789abcdef", None)
    old = FakeEngine()
    real_get_space = reg.get_space

    def racing_get_space(space_id):
        row = real_get_space(space_id)
        # 模拟另一线程在缓存检查之后、setdefault 之前抢先写入引擎
        reg._engines[space_id] = old
        return row

    monkeypatch.setattr(reg, "get_space", racing_get_space)
    got = reg.get_space_engine("sp_0123456789abcdef")
    assert got is old
    assert created and created[0].disposed is True
    monkeypatch.setattr(reg, "get_space", real_get_space)
    monkeypatch.setattr(reg, "_new_space_engine", real_new)
    reg.dispose_space_engine("sp_0123456789abcdef")


def test_get_space_engine_unavailable_states(ctl):
    with pytest.raises(reg.SpaceUnavailableError):
        reg.get_space_engine("sp_0123456789abcdef")
    reg.register_space("sp_0123456789abcdef", "A", status="disabled")
    with pytest.raises(reg.SpaceUnavailableError):
        reg.get_space_engine("sp_0123456789abcdef")
    # allow_activating 允许 activating
    reg.set_space_status("sp_0123456789abcdef", "activating")
    with pytest.raises(reg.SpaceUnavailableError):
        reg.get_space_engine("sp_0123456789abcdef")
    eng = reg.get_space_engine("sp_0123456789abcdef", allow_activating=True)
    assert eng is not None
    reg.dispose_space_engine("sp_0123456789abcdef")


def test_dispose_space_engine_noop_and_cleanup(ctl):
    reg.dispose_space_engine("sp_0123456789abcdef")  # 不存在时不抛
    reg.register_space("sp_0123456789abcdef", "A")
    (ctl / "spaces" / "sp_0123456789abcdef" / "database").mkdir(parents=True, exist_ok=True)
    reg.get_space_engine("sp_0123456789abcdef")
    reg.dispose_space_engine("sp_0123456789abcdef")
    assert "sp_0123456789abcdef" not in reg._engines
    assert "sp_0123456789abcdef" not in reg._factories


def test_space_session_default_and_error_rollback(monkeypatch, ctl):
    import app.core.database as database

    events: list[str] = []

    class FakeSession:
        def rollback(self):
            events.append("rollback")

        def close(self):
            events.append("close")

    monkeypatch.setattr(database, "SessionLocal", lambda: FakeSession())
    with reg.space_session() as db:
        assert isinstance(db, FakeSession)
    assert events == ["close"]

    events.clear()
    with pytest.raises(RuntimeError):
        with reg.space_session("default"):
            raise RuntimeError("boom")
    assert events == ["rollback", "close"]


def test_space_session_non_default_paths(ctl):
    with pytest.raises(reg.SpaceUnavailableError):
        with reg.space_session("sp_0123456789abcdef"):
            pass  # pragma: no cover
    reg.register_space("sp_0123456789abcdef", "A")
    (ctl / "spaces" / "sp_0123456789abcdef" / "database").mkdir(parents=True, exist_ok=True)
    with reg.space_session("sp_0123456789abcdef") as db:
        assert db is not None
        db.execute(__import__("sqlalchemy").text("SELECT 1"))
    reg.dispose_space_engine("sp_0123456789abcdef")
    # 请求上下文空间：通过 ContextVar 选中非默认空间
    from app.core.space_context import current_space

    with current_space("sp_0123456789abcdef"):
        with reg.space_session() as db:
            assert db is not None
    reg.dispose_space_engine("sp_0123456789abcdef")


def test_new_space_session_paths(monkeypatch, ctl):
    import app.core.database as database

    sentinel = SimpleNamespace(name="default-session")
    monkeypatch.setattr(database, "SessionLocal", lambda: sentinel)
    assert reg.new_space_session() is sentinel
    assert reg.new_space_session("default") is sentinel
    with pytest.raises(reg.SpaceUnavailableError):
        reg.new_space_session("sp_0123456789abcdef")
    reg.register_space("sp_0123456789abcdef", "A")
    (ctl / "spaces" / "sp_0123456789abcdef" / "database").mkdir(parents=True, exist_ok=True)
    session = reg.new_space_session("sp_0123456789abcdef")
    assert session is not None
    session.close()
    reg.dispose_space_engine("sp_0123456789abcdef")


def test_invalidate_all_and_new_engine_pragmas(ctl):
    reg.register_space("sp_0123456789abcdef", "A")
    reg.get_space("sp_0123456789abcdef")
    assert reg._space_cache
    reg.invalidate_space_cache()
    assert reg._space_cache == {}

    eng = reg._new_space_engine(ctl / "x" / "y" / "db.sqlite")
    with eng.connect() as conn:
        mode = conn.execute(__import__("sqlalchemy").text("PRAGMA journal_mode")).scalar()
        fk = conn.execute(__import__("sqlalchemy").text("PRAGMA foreign_keys")).scalar()
    assert str(mode).lower() == "wal"
    assert fk == 1
    eng.dispose()
