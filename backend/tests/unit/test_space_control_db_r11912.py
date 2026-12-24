"""v1.19.12 多数据空间：控制面 SQLite 连接/建表（app.core.control_db）分支补测。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core import control_db as cdb


@pytest.fixture
def tmp_control_url(tmp_path, monkeypatch):
    from app.core.config import settings

    url = f"sqlite:///{(tmp_path / 'cfg' / 'control.db').as_posix()}"
    monkeypatch.setattr(settings, "CONTROL_DATABASE_URL", url)
    cdb.reset_control_db()
    yield url
    cdb.reset_control_db()


def test_sqlite_file_variants():
    assert cdb._sqlite_file("postgresql://u@h/db") is None
    assert cdb._sqlite_file("sqlite:///:memory:") is None
    assert cdb._sqlite_file("sqlite:///") is None
    assert cdb._sqlite_file("sqlite:///C:/x/control.db?check_same_thread=0") == Path(
        "C:/x/control.db"
    )


def test_control_url_missing_raises(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "CONTROL_DATABASE_URL", "")
    cdb.reset_control_db()
    with pytest.raises(RuntimeError) as ei:
        cdb.get_control_engine()
    assert "未配置" in str(ei.value)


def test_engine_rebuilds_when_url_changes(tmp_path, monkeypatch):
    from app.core.config import settings

    url1 = f"sqlite:///{(tmp_path / 'a' / 'control.db').as_posix()}"
    url2 = f"sqlite:///{(tmp_path / 'b' / 'control.db').as_posix()}"
    monkeypatch.setattr(settings, "CONTROL_DATABASE_URL", url1)
    cdb.reset_control_db()
    eng1 = cdb.get_control_engine()
    assert cdb.get_control_engine() is eng1
    monkeypatch.setattr(settings, "CONTROL_DATABASE_URL", url2)
    eng2 = cdb.get_control_engine()
    assert eng2 is not eng1
    assert (tmp_path / "b" / "control.db").parent.is_dir()
    cdb.reset_control_db()


def test_non_sqlite_url_skips_pragma_listener(monkeypatch, tmp_path):
    """非 sqlite URL 不挂 SQLite pragma 监听（走 _build_engine 的 else 分支）。"""
    calls: list[tuple] = []
    monkeypatch.setattr(cdb, "create_engine", lambda url, **kw: SimpleNamespace(url=url, **kw))
    monkeypatch.setattr(cdb.event, "listen", lambda *a, **k: calls.append((a, k)))
    eng = cdb._build_engine("postgresql://user@host/db")
    assert eng.url == "postgresql://user@host/db"
    assert calls == []


def test_init_control_db_creates_meta_and_default_space(tmp_control_url):
    cdb.init_control_db()
    with cdb.control_session() as db:
        from app.models.control import ControlMeta, Space

        meta = db.query(ControlMeta).filter_by(key="schema_version").first()
        assert meta is not None and meta.value == cdb.CONTROL_SCHEMA_VERSION
        default = db.get(Space, "default")
        assert default is not None
        assert default.is_default == 1 and default.storage_key == "default"
        assert default.status == "active"
    # 幂等：重复 init 不报错、不重复建行
    cdb.init_control_db()
    with cdb.control_session() as db:
        from app.models.control import Space

        assert db.query(Space).filter_by(id="default").count() == 1


def test_init_control_db_rejects_unsupported_schema(tmp_control_url):
    db_path = tmp_control_url[len("sqlite:///"):]
    cdb.init_control_db()
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE control_meta SET value='999' WHERE key='schema_version'")
        conn.commit()
    cdb.reset_control_db()
    with pytest.raises(RuntimeError) as ei:
        cdb.init_control_db()
    assert "版本不受支持" in str(ei.value)


def test_ensure_default_space_rejects_tampered_default_row(tmp_control_url):
    from app.core.config import settings  # noqa: F401

    cdb.init_control_db()
    with cdb.control_session() as db:
        from app.models.control import Space

        default = db.get(Space, "default")
        default.storage_key = "other"
        db.commit()
    cdb.reset_control_db()
    with pytest.raises(RuntimeError) as ei:
        cdb.ensure_default_space()
    assert "注册信息异常" in str(ei.value)


def test_ensure_default_space_rejects_second_default_row(tmp_control_url):
    cdb.init_control_db()
    with cdb.control_session() as db:
        from app.models.control import Space

        db.query(Space).filter_by(id="default").delete()
        db.add(
            Space(
                id="sp_0123456789abcdef",
                display_name="faked",
                status="active",
                is_default=1,
                storage_key="sp_0123456789abcdef",
            )
        )
        db.commit()
    cdb.reset_control_db()
    with pytest.raises(RuntimeError) as ei:
        cdb.ensure_default_space()
    assert "注册信息异常" in str(ei.value)


def test_ensure_default_space_commit_conflict_rechecks(monkeypatch, tmp_control_url):
    """并发注册：commit 失败后重查发现默认行已存在则幂等返回。"""
    db_path = tmp_control_url[len("sqlite:///"):]

    class _RacingSession:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._inner.close()
            return False

        def query(self, *args, **kwargs):
            return self._inner.query(*args, **kwargs)

        def add(self, obj):
            return self._inner.add(obj)

        def commit(self):
            # 模拟另一进程抢先提交默认行，然后本会话提交失败
            with sqlite3.connect(db_path) as other:
                other.execute(
                    "INSERT OR IGNORE INTO spaces (id, display_name, status, is_default, storage_key, "
                    "created_at, updated_at) VALUES ('default','D','active',1,'default',"
                    "CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
                )
                other.commit()
            raise RuntimeError("database is locked")

        def rollback(self):
            return self._inner.rollback()

        def __getattr__(self, name):
            return getattr(self._inner, name)

    cdb.get_control_engine()
    from app.models.control import ControlBase

    ControlBase.metadata.create_all(bind=cdb.get_control_engine())
    real_factory = cdb._session_factory

    def factory():
        return _RacingSession(real_factory())

    monkeypatch.setattr(cdb, "get_control_session_factory", lambda: factory)
    cdb.ensure_default_space()
    with cdb.control_session() as db:
        from app.models.control import Space

        assert db.get(Space, "default") is not None


def test_ensure_default_space_commit_conflict_reraises_when_row_missing(monkeypatch, tmp_control_url):
    cdb.get_control_engine()
    from app.models.control import ControlBase

    ControlBase.metadata.create_all(bind=cdb.get_control_engine())
    real_factory = cdb._session_factory

    class _ConflictingSession:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._inner.close()
            return False

        def query(self, *args, **kwargs):
            return self._inner.query(*args, **kwargs)

        def add(self, obj):
            return self._inner.add(obj)

        def commit(self):
            raise RuntimeError("boom")

        def rollback(self):
            return self._inner.rollback()

        def __getattr__(self, name):
            return getattr(self._inner, name)

    def factory():
        return _ConflictingSession(real_factory())

    monkeypatch.setattr(cdb, "get_control_session_factory", lambda: factory)
    with pytest.raises(RuntimeError) as ei:
        cdb.ensure_default_space()
    assert "boom" in str(ei.value)


def test_reset_control_db_is_idempotent(tmp_control_url):
    cdb.get_control_engine()
    cdb.reset_control_db()
    cdb.reset_control_db()
    assert cdb._engine is None and cdb._engine_url is None and cdb._session_factory is None
