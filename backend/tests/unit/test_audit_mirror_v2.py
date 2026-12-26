# -*- coding: utf-8 -*-
"""审计 v2 镜像写入（B3）：通用审计事件同时追加 audit_logs_v2。"""
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from app.core.audit_v2 import verify_chain
from app.models.audit import AuditLog
from app.models.audit_v2 import AuditLogV2
from app.utils.audit_logger import AuditAction, AuditLevel, AuditLogger


def _session(tmp_path, name="mirror.db"):
    engine = sa.create_engine(f"sqlite:///{(tmp_path / name).as_posix()}")
    AuditLog.__table__.create(engine)
    AuditLogV2.__table__.create(engine)
    return engine, sessionmaker(bind=engine)()


def test_log_mirrors_to_v2_with_fields_and_chain(tmp_path, monkeypatch):
    engine, db = _session(tmp_path)
    monkeypatch.setattr("app.core.space_registry.new_space_session", lambda: db)

    AuditLogger.log(
        AuditAction.CREATE,
        user_id=7,
        username="u1",
        resource_type="unit",
        resource_id=42,
        details={"unit_code": "U01"},
        level=AuditLevel.WARNING,
        ip_address="10.0.0.1",
        user_agent="pytest",
        principal_type="unit_admin",
        unit_code="U01",
        trace_id="trace-1",
    )
    AuditLogger.log(
        AuditAction.UPDATE,
        user_id=7,
        username="u1",
        details={"note": None},
        principal_type="unit_admin",
        unit_code="U01",
        trace_id="trace-2",
    )

    rows = db.query(AuditLogV2).order_by(AuditLogV2.id.asc()).all()
    assert len(rows) == 2
    first, second = rows
    assert first.action == "create"
    assert first.user_id == 7
    assert first.username == "u1"
    assert first.principal_type == "unit_admin"
    assert first.unit_code == "U01"
    assert first.resource_type == "unit"
    assert first.resource_id == "42"
    assert first.details == {"unit_code": "U01"}
    assert first.level == "warning"
    assert first.ip_address == "10.0.0.1"
    assert first.user_agent == "pytest"
    assert first.trace_id == "trace-1"
    assert first.prev_hash is None
    assert len(first.payload_hash) == 64

    assert second.resource_id is None
    assert second.prev_hash == first.payload_hash
    ok, broken = verify_chain(rows)
    assert ok is True
    assert broken is None

    # 旧表仍写入（兼容读取保留）
    legacy = db.query(AuditLog).order_by(AuditLog.id.asc()).all()
    assert [row.action for row in legacy] == ["create", "update"]
    db.close()
    engine.dispose()


def test_mirror_failure_does_not_break_legacy_write(tmp_path, monkeypatch, caplog):
    engine, db = _session(tmp_path, "mirror_fail.db")
    monkeypatch.setattr("app.core.space_registry.new_space_session", lambda: db)
    monkeypatch.setattr(
        "app.core.audit_v2.append_audit_v2",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("v2 boom")),
    )

    AuditLogger.log(
        AuditAction.DELETE,
        user_id=1,
        username="admin",
        resource_type="unit",
        resource_id=1,
        details={"k": "v"},
    )

    assert db.query(AuditLog).count() == 1
    assert db.query(AuditLogV2).count() == 0
    assert any("审计 v2 写入失败" in rec.message for rec in caplog.records)
    db.close()
    engine.dispose()


def test_retention_cleanup_never_targets_v2():
    from app.services.audit_retention_service import _RETENTION_TABLES

    labels = {label for _key, label, _model, _col in _RETENTION_TABLES}
    assert "audit_logs_v2" not in labels
    assert "audit_logs" in labels
