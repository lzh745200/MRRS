"""v1.19.12 已停用特性统一拒绝入口（app.core.disabled_features）边缘分支补测。"""

from __future__ import annotations

import logging
import types
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.core import disabled_features as df


@pytest.fixture
def ctl(tmp_path, monkeypatch):
    from app.core import control_db as cdb
    from app.core.config import settings

    url = f"sqlite:///{(tmp_path / 'control.db').as_posix()}"
    monkeypatch.setattr(settings, "CONTROL_DATABASE_URL", url)
    cdb.reset_control_db()
    cdb.init_control_db()
    yield tmp_path
    cdb.reset_control_db()


def test_is_real_int():
    assert df._is_real_int(1) is True
    assert df._is_real_int(0) is True
    assert df._is_real_int(True) is False
    assert df._is_real_int("1") is False
    assert df._is_real_int(None) is False


def test_actor_from_user_variants():
    assert df._actor_from_user(None) == (None, None)
    assert df._actor_from_user(5) == (5, None)
    assert df._actor_from_user(True) == (None, None)
    assert df._actor_from_user(SimpleNamespace(id=5, username="u")) == (5, "u")
    assert df._actor_from_user(SimpleNamespace(id="5", username="u")) == (None, "u")
    assert df._actor_from_user(SimpleNamespace(id=5, username="")) == (5, None)
    assert df._actor_from_user(SimpleNamespace(id=5, username=123)) == (5, None)
    assert df._actor_from_user(object()) == (None, None)


def test_resolve_actor_uses_context_and_db_lookup(ctl, monkeypatch):
    from app.core.database import SessionLocal
    from app.models.user import User

    db = SessionLocal()
    try:
        # 不存在 id=99999：用户名保持 None
        assert df._resolve_actor(None, db) == (None, None)
    finally:
        db.close()

    # 用现有用户验证补查用户名：创建后查询
    from app.core.database import SessionLocal as SL

    session = SL()
    try:
        user = User(
            username="df_actor_probe",
            hashed_password="x",
            role="user",
            is_active=True,
            data_scope="org",
        )
        session.add(user)
        session.commit()
        session.refresh(user)
        uid = user.id
        assert df._resolve_actor(None, session) == (None, None)
        import app.middleware.audit_context as audit_ctx

        monkeypatch.setattr(audit_ctx, "get_current_user", lambda: uid)
        assert df._resolve_actor(None, session) == (uid, "df_actor_probe")
        # current_user 给了 id 但没 username：补查
        assert df._resolve_actor(SimpleNamespace(id=uid), session) == (uid, "df_actor_probe")
    finally:
        session.close()


def test_resolve_actor_context_and_db_errors_are_swallowed(monkeypatch, caplog):
    import app.middleware.audit_context as audit_ctx

    monkeypatch.setattr(audit_ctx, "get_current_user", lambda: (_ for _ in ()).throw(RuntimeError("ctx")))
    with caplog.at_level(logging.DEBUG, logger=df.__name__):
        assert df._resolve_actor(None, None) == (None, None)
    assert any("读取审计上下文用户失败" in r.message for r in caplog.records)

    class BadDB:
        def query(self, *a, **k):
            raise RuntimeError("db down")

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=df.__name__):
        assert df._resolve_actor(SimpleNamespace(id=5), BadDB()) == (5, None)
    assert any("补查操作人用户名失败" in r.message for r in caplog.records)


def test_resolve_actor_context_non_int_and_user_not_found(ctl, monkeypatch):
    import app.middleware.audit_context as audit_ctx

    monkeypatch.setattr(audit_ctx, "get_current_user", lambda: "abc")
    assert df._resolve_actor(None, None) == (None, None)

    monkeypatch.setattr(audit_ctx, "get_current_user", lambda: 999999)
    from app.core.database import SessionLocal

    db = SessionLocal()
    try:
        assert df._resolve_actor(None, db) == (999999, None)
    finally:
        db.close()


def test_resolve_space_id_paths(monkeypatch):
    import app.core.space_context as sc

    monkeypatch.setattr(sc, "get_current_space_id", lambda: "sp_0123456789abcdef")
    assert df._resolve_space_id() == "sp_0123456789abcdef"
    monkeypatch.setattr(sc, "get_current_space_id", lambda: "")
    assert df._resolve_space_id() is None
    monkeypatch.setattr(sc, "get_current_space_id", lambda: 42)
    assert df._resolve_space_id() is None
    monkeypatch.setattr(sc, "get_current_space_id", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    assert df._resolve_space_id() is None


def test_resolve_ip_paths():
    assert df._resolve_ip(None) is None
    assert df._resolve_ip(SimpleNamespace(client=SimpleNamespace(host="1.2.3.4"))) == "1.2.3.4"
    assert df._resolve_ip(SimpleNamespace(client=None)) is None
    assert df._resolve_ip(SimpleNamespace(client=SimpleNamespace(host=""))) is None
    assert df._resolve_ip(SimpleNamespace(client=SimpleNamespace(host=123))) is None

    class Boom:
        @property
        def client(self):
            raise RuntimeError("boom")

    assert df._resolve_ip(Boom()) is None


def test_write_control_audit_import_failure(monkeypatch, caplog):
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "app.models.control":
            raise ImportError("gone")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with caplog.at_level(logging.WARNING, logger=df.__name__):
        assert df._write_control_audit("k", "d", user_id=None, username=None, space_id=None, ip_address=None) is False
    assert any("控制面审计不可用" in r.message for r in caplog.records)


def test_write_control_audit_db_failure(ctl, monkeypatch, caplog):
    import app.core.control_db as cdb

    def boom():
        raise RuntimeError("db")

    monkeypatch.setattr(cdb, "control_session", boom)
    with caplog.at_level(logging.WARNING, logger=df.__name__):
        assert df._write_control_audit("k", "d", user_id=1, username="u", space_id="default", ip_address="1.1.1.1") is False
    assert any("控制面审计写入失败" in r.message for r in caplog.records)


def test_write_control_audit_success(ctl):
    assert (
        df._write_control_audit(
            "feature", "detail", user_id=1, username="u", space_id="default", ip_address="1.1.1.1"
        )
        is True
    )
    from app.core.control_db import control_session
    from app.models.control import ControlAuditLog

    with control_session() as db:
        row = db.query(ControlAuditLog).filter_by(action=df.DISABLED_FEATURE_ACTION).one()
        assert row.target_id == "feature" and row.target_type == "feature"
        assert row.ip_address == "1.1.1.1" and row.actor_space_id == "default"


def test_raise_feature_disabled_defaults_and_unknown_key(ctl):
    with pytest.raises(HTTPException) as ei:
        df.raise_feature_disabled(None, None, "")
    assert ei.value.status_code == 403
    assert ei.value.detail == "该功能已停用"
    with pytest.raises(HTTPException) as ei2:
        df.raise_feature_disabled(None, "not_registered_key", "   ")
    assert ei2.value.detail == "该功能已停用"
    with pytest.raises(HTTPException) as ei3:
        df.raise_feature_disabled(None, "   ", "已停用")
    assert ei3.value.detail == "已停用"
    from app.core.control_db import control_session
    from app.models.control import ControlAuditLog

    with control_session() as db:
        keys = {r.target_id for r in db.query(ControlAuditLog).all()}
    assert keys == {"unknown_feature", "not_registered_key"}


def test_raise_feature_disabled_strips_key_and_keeps_detail(ctl):
    with pytest.raises(HTTPException) as ei:
        df.raise_feature_disabled(
            None, "  admin_restore  ", "旧入口已停用", request=SimpleNamespace(client=SimpleNamespace(host="9.9.9.9"))
        )
    assert ei.value.detail == "旧入口已停用"
    from app.core.control_db import control_session
    from app.models.control import ControlAuditLog

    with control_session() as db:
        row = db.query(ControlAuditLog).filter_by(target_id="admin_restore").one()
        assert row.ip_address == "9.9.9.9"
        assert row.detail == "旧入口已停用"  # 控制面 detail 即面向用户的中文说明
    # 业务审计 details JSON 里有 feature_name（中文标签）
    from app.core.database import SessionLocal
    from app.models.audit import AuditLog

    db2 = SessionLocal()
    try:
        log = (
            db2.query(AuditLog)
            .filter_by(action=df.DISABLED_FEATURE_ACTION, resource_id="admin_restore")
            .order_by(AuditLog.id.desc())
            .first()
        )
        assert log is not None
        assert log.new_value["feature_name"] == "旧管理员直连恢复"
        assert log.new_value["detail"] == "旧入口已停用"
        assert log.new_value["status_code"] == 403
    finally:
        db2.close()


def test_raise_feature_disabled_business_audit_failure_preserves_403(ctl, monkeypatch, caplog):
    import app.utils.audit_logger as audit_logger

    def boom(*a, **k):
        raise RuntimeError("audit down")

    monkeypatch.setattr(audit_logger.AuditLogger, "log_safely", boom)
    with caplog.at_level(logging.WARNING, logger=df.__name__):
        with pytest.raises(HTTPException) as ei:
            df.raise_feature_disabled(None, df.FEATURE_OFFLINE_MAP_DOWNLOAD, "已停用")
    assert ei.value.status_code == 403
    assert any("禁用特性业务审计写入失败" in r.message for r in caplog.records)


def test_raise_feature_disabled_with_current_user_and_db_lookup(ctl):
    from app.core.database import SessionLocal
    from app.models.user import User

    db = SessionLocal()
    try:
        user = User(
            username="df_probe_user",
            hashed_password="x",
            role="user",
            is_active=True,
            data_scope="org",
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        with pytest.raises(HTTPException):
            df.raise_feature_disabled(
                db,
                df.FEATURE_BACKUP_RESTORE,
                "已停用",
                current_user=SimpleNamespace(id=user.id),
            )
        from app.core.control_db import control_session
        from app.models.control import ControlAuditLog

        with control_session() as cdb:
            row = (
                cdb.query(ControlAuditLog)
                .filter_by(target_id=df.FEATURE_BACKUP_RESTORE)
                .one()
            )
            assert row.actor_user_id == user.id and row.actor_username == "df_probe_user"
    finally:
        db.close()


def test_raise_feature_disabled_int_current_user(ctl):
    with pytest.raises(HTTPException):
        df.raise_feature_disabled(None, df.FEATURE_MACHINE_CODE_ORGANIZATION, "已停用", current_user=12)
    from app.core.control_db import control_session
    from app.models.control import ControlAuditLog

    with control_session() as db:
        row = db.query(ControlAuditLog).filter_by(target_id=df.FEATURE_MACHINE_CODE_ORGANIZATION).one()
        assert row.actor_user_id == 12 and row.actor_username is None


def test_feature_labels_and_unknown_label(ctl):
    with pytest.raises(HTTPException):
        df.raise_feature_disabled(None, "custom_key", "已停用")
    from app.core.control_db import control_session
    from app.models.control import ControlAuditLog

    with control_session() as db:
        row = db.query(ControlAuditLog).filter_by(target_id="custom_key").one()
        assert row.detail == "已停用"
    from app.core.database import SessionLocal
    from app.models.audit import AuditLog

    db2 = SessionLocal()
    try:
        log = (
            db2.query(AuditLog)
            .filter_by(action=df.DISABLED_FEATURE_ACTION, resource_id="custom_key")
            .order_by(AuditLog.id.desc())
            .first()
        )
        assert log is not None
        assert log.new_value["feature_key"] == "custom_key"
        assert log.new_value["feature_name"] == "custom_key"
    finally:
        db2.close()
    assert set(df.FEATURE_LABELS) == {
        df.FEATURE_ADMIN_RESTORE,
        df.FEATURE_BACKUP_RESTORE,
        df.FEATURE_BACKUP_UPLOAD_RESTORE,
        df.FEATURE_OFFLINE_MAP_DOWNLOAD,
        df.FEATURE_MACHINE_CODE_ORGANIZATION,
    }
