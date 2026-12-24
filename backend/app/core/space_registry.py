"""Registry lookup and SQLAlchemy engine cache for data spaces.

The default space deliberately delegates to the existing engine/SessionLocal
objects so legacy tests that monkeypatch ``app.core.database.SessionLocal``
continue to work unchanged. New spaces get isolated SQLite engines under their
own directory and share the same context-routed session API.
"""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Generator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import QueuePool

from app.core.control_db import control_session
from app.core.space_context import get_current_space_id, validate_space_id
from app.models.control import Space
from app.utils.paths import get_space_paths

logger = logging.getLogger(__name__)

_cache_lock = threading.RLock()
_space_cache: dict[str, Space] = {}
_engines: dict[str, Engine] = {}
_factories: dict[str, sessionmaker] = {}


class SpaceUnavailableError(RuntimeError):
    """Generic error for missing, disabled or quarantined spaces."""


def invalidate_space_cache(space_id: str | None = None) -> None:
    with _cache_lock:
        if space_id is None:
            _space_cache.clear()
        else:
            _space_cache.pop(space_id, None)


def get_space(space_id: str) -> Space | None:
    validate_space_id(space_id)
    with _cache_lock:
        cached = _space_cache.get(space_id)
        if cached is not None:
            return cached
    try:
        with control_session() as db:
            row = db.query(Space).filter(Space.id == space_id).first()
            if row is not None:
                db.expunge(row)
    except SQLAlchemyError:
        return None
    if row is not None:
        with _cache_lock:
            _space_cache[space_id] = row
    return row


def list_spaces(active_only: bool = False) -> list[Space]:
    with control_session() as db:
        query = db.query(Space)
        if active_only:
            query = query.filter(Space.status == "active")
        rows = query.order_by(Space.is_default.desc(), Space.created_at.asc()).all()
        for row in rows:
            db.expunge(row)
    return rows


def register_space(
    space_id: str,
    display_name: str,
    *,
    status: str = "active",
    schema_revision: str | None = None,
    restored_from_backup_name: str | None = None,
    restored_from_backup_sha256: str | None = None,
    created_by_user_id: int | None = None,
) -> Space:
    validate_space_id(space_id)
    if space_id == "default":
        raise ValueError("默认空间由初始化流程注册")
    with control_session() as db:
        existing = db.query(Space).filter(Space.id == space_id).first()
        if existing is not None:
            raise ValueError("数据空间已存在")
        row = Space(
            id=space_id,
            display_name=display_name,
            status=status,
            is_default=0,
            storage_key=space_id,
            schema_revision=schema_revision,
            restored_from_backup_name=restored_from_backup_name,
            restored_from_backup_sha256=restored_from_backup_sha256,
            created_by_user_id=created_by_user_id,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        db.expunge(row)
    invalidate_space_cache(space_id)
    return row


def set_space_status(space_id: str, status: str) -> None:
    validate_space_id(space_id)
    if space_id == "default":
        raise ValueError("默认空间状态不可在此修改")
    with control_session() as db:
        row = db.query(Space).filter(Space.id == space_id).first()
        if row is None:
            raise SpaceUnavailableError("数据空间不存在")
        row.status = status
        row.updated_at = datetime.utcnow()
        db.commit()
    invalidate_space_cache(space_id)


def _new_space_engine(path: Path) -> Engine:
    path.parent.mkdir(parents=True, exist_ok=True)
    eng = create_engine(
        f"sqlite:///{path.as_posix()}",
        poolclass=QueuePool,
        pool_pre_ping=True,
        connect_args={"check_same_thread": False, "timeout": 30},
    )

    @event.listens_for(eng, "connect")
    def _pragmas(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=10000")
            cursor.execute("PRAGMA synchronous=NORMAL")
        finally:
            cursor.close()

    return eng


def get_space_engine(space_id: str, *, allow_activating: bool = False) -> Engine:
    validate_space_id(space_id)
    if space_id == "default":
        from app.core.database import engine

        return engine
    with _cache_lock:
        cached = _engines.get(space_id)
        if cached is not None:
            return cached
    space = get_space(space_id)
    allowed = ("active", "activating") if allow_activating else ("active",)
    if space is None or space.status not in allowed:
        raise SpaceUnavailableError("数据空间当前不可用")
    paths = get_space_paths(space_id)
    eng = _new_space_engine(paths.database)
    with _cache_lock:
        old = _engines.setdefault(space_id, eng)
        if old is eng:
            _factories.setdefault(
                space_id, sessionmaker(autocommit=False, autoflush=False, bind=eng)
            )
        else:
            eng.dispose()
        return old


def get_space_session_factory(space_id: str) -> sessionmaker:
    get_space_engine(space_id)
    with _cache_lock:
        return _factories[space_id]


def dispose_space_engine(space_id: str) -> None:
    with _cache_lock:
        eng = _engines.pop(space_id, None)
        _factories.pop(space_id, None)
    if eng is not None:
        eng.dispose()


@contextmanager
def space_session(space_id: str | None = None) -> Generator[Session, None, None]:
    """Yield a session bound to ``space_id`` (or the context's active space)."""
    sid = space_id or get_current_space_id()
    validate_space_id(sid)
    if sid == "default":
        # Deliberate late lookup: pytest fixtures replace this symbol globally.
        from app.core.database import SessionLocal

        db = SessionLocal()
    else:
        space = get_space(sid)
        if space is None or space.status != "active":
            raise SpaceUnavailableError("数据空间当前不可用")
        db = get_space_session_factory(sid)()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def new_space_session(space_id: str | None = None) -> Session:
    """Create a caller-owned session in the active/requested data space."""
    sid = space_id or get_current_space_id()
    validate_space_id(sid)
    if sid == "default":
        from app.core.database import SessionLocal

        return SessionLocal()
    space = get_space(sid)
    if space is None or space.status != "active":
        raise SpaceUnavailableError("数据空间当前不可用")
    return get_space_session_factory(sid)()


__all__ = [
    "SpaceUnavailableError",
    "get_space",
    "list_spaces",
    "register_space",
    "set_space_status",
    "invalidate_space_cache",
    "get_space_engine",
    "get_space_session_factory",
    "dispose_space_engine",
    "space_session",
    "new_space_session",
]
