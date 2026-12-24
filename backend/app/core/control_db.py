"""安装控制面 SQLite 连接与建表。

控制面不是业务库的一部分：它保存空间注册和恢复作业等安装级状态。
本模块只提供引擎/会话与初始化；空间路由、恢复状态机在各自模块中实现。
"""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Generator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.models.control import ControlBase, ControlMeta, Space

logger = logging.getLogger(__name__)

CONTROL_SCHEMA_VERSION = "1"
DEFAULT_SPACE_ID = "default"

_lock = threading.RLock()
_engine: Engine | None = None
_engine_url: str | None = None
_session_factory: sessionmaker | None = None


def _control_url() -> str:
    from app.core.config import settings

    return settings.CONTROL_DATABASE_URL or ""


def _sqlite_file(url: str) -> Path | None:
    if not url.startswith("sqlite:///"):
        return None
    raw = url[len("sqlite:///"):].split("?", 1)[0]
    if not raw or raw == ":memory:":
        return None
    return Path(raw)


def _enable_sqlite_pragmas(dbapi_connection: Any, _connection_record: Any) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=10000")
        # 控制面只保存标识/快照，不存在跨库外键，故保持 SQLite 默认关闭外键。
        cursor.execute("PRAGMA foreign_keys=OFF")
    finally:
        cursor.close()


def _build_engine(url: str) -> Engine:
    path = _sqlite_file(url)
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
    eng = create_engine(
        url,
        connect_args={"check_same_thread": False, "timeout": 30},
        pool_pre_ping=True,
    )
    if url.startswith("sqlite"):
        event.listen(eng, "connect", _enable_sqlite_pragmas)
    return eng


def get_control_engine() -> Engine:
    """Return the process-wide control-plane engine (lazily created)."""
    global _engine, _engine_url, _session_factory
    url = _control_url()
    if not url:
        raise RuntimeError("控制面数据库未配置")
    with _lock:
        if _engine is None or _engine_url != url:
            if _engine is not None:
                _engine.dispose()
            _engine = _build_engine(url)
            _engine_url = url
            _session_factory = sessionmaker(
                autocommit=False, autoflush=False, bind=_engine, expire_on_commit=False
            )
        return _engine


def get_control_session_factory() -> sessionmaker:
    get_control_engine()
    assert _session_factory is not None
    return _session_factory


@contextmanager
def control_session() -> Generator[Session, None, None]:
    """Short-lived control-plane session; callers own commit/rollback."""
    db = get_control_session_factory()()
    try:
        yield db
    finally:
        db.close()


def init_control_db() -> None:
    """Create control tables if needed and verify the supported schema version."""
    with _lock:
        eng = get_control_engine()
        ControlBase.metadata.create_all(bind=eng)
        with get_control_session_factory()() as db:
            row = db.query(ControlMeta).filter(ControlMeta.key == "schema_version").first()
            if row is None:
                db.add(ControlMeta(key="schema_version", value=CONTROL_SCHEMA_VERSION))
                db.commit()
            elif row.value != CONTROL_SCHEMA_VERSION:
                raise RuntimeError("控制面数据库版本不受支持")
        ensure_default_space()


def ensure_default_space() -> None:
    """Idempotently register the default space without moving any existing file."""
    with get_control_session_factory()() as db:
        existing = db.query(Space).filter(Space.id == DEFAULT_SPACE_ID).first()
        if existing is not None:
            if existing.is_default != 1 or existing.storage_key != DEFAULT_SPACE_ID:
                raise RuntimeError("默认空间注册信息异常")
            return
        # 只允许存在一个默认空间；若已有其它默认行，说明控制面被外部篡改。
        another = db.query(Space).filter(Space.is_default == 1).first()
        if another is not None:
            raise RuntimeError("默认空间注册信息异常")
        db.add(
            Space(
                id=DEFAULT_SPACE_ID,
                display_name="默认数据空间",
                status="active",
                is_default=1,
                storage_key=DEFAULT_SPACE_ID,
            )
        )
        try:
            db.commit()
        except Exception:  # nosec:swallow - 并发注册冲突：随后重读确认，仍不存在会重新抛出
            db.rollback()
            # 两个启动进程并发注册时，后到者重新读取确认幂等结果。
            again = db.query(Space).filter(Space.id == DEFAULT_SPACE_ID).first()
            if again is None:
                raise


def reset_control_db() -> None:
    """Dispose cached engine/factory (tests and explicit shutdown only)."""
    global _engine, _engine_url, _session_factory
    with _lock:
        if _engine is not None:
            _engine.dispose()
        _engine = None
        _engine_url = None
        _session_factory = None


__all__ = [
    "CONTROL_SCHEMA_VERSION",
    "DEFAULT_SPACE_ID",
    "get_control_engine",
    "get_control_session_factory",
    "control_session",
    "init_control_db",
    "ensure_default_space",
    "reset_control_db",
]
