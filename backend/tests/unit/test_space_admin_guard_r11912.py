"""v1.19.12 多数据空间：影子本地超级管理员守卫（app.core.space_admin_guard）补测。"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.core import space_admin_guard as guard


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


def _add_shadow(space_id: str, user_id: int):
    from app.core.control_db import control_session
    from app.models.control import SpaceLocalAdmin

    with control_session() as db:
        db.add(
            SpaceLocalAdmin(
                space_id=space_id, user_id=user_id, source_space_id="default", source_user_id=1
            )
        )
        db.commit()


def test_is_shadow_local_admin_invalid_inputs(ctl):
    assert guard.is_shadow_local_admin(None, SimpleNamespace(id=1)) is False
    assert guard.is_shadow_local_admin("", SimpleNamespace(id=1)) is False
    assert guard.is_shadow_local_admin("sp_0123456789abcdef", SimpleNamespace(id=0)) is False
    assert guard.is_shadow_local_admin("sp_0123456789abcdef", SimpleNamespace(id=-1)) is False
    assert guard.is_shadow_local_admin("sp_0123456789abcdef", SimpleNamespace(id="abc")) is False
    assert guard.is_shadow_local_admin("sp_0123456789abcdef", SimpleNamespace(id=None)) is False
    assert guard.is_shadow_local_admin("sp_0123456789abcdef", object()) is False
    # 支持直接传 user id（int / 数字字符串）
    assert guard.is_shadow_local_admin("sp_0123456789abcdef", 5) is False


def test_is_shadow_local_admin_detects_mapping(ctl):
    sid = "sp_0123456789abcdef"
    _add_shadow(sid, 42)
    assert guard.is_shadow_local_admin(sid, SimpleNamespace(id=42)) is True
    assert guard.is_shadow_local_admin(sid, 42) is True
    assert guard.is_shadow_local_admin(sid, "42") is True
    assert guard.is_shadow_local_admin(sid, SimpleNamespace(id=43)) is False
    assert guard.is_shadow_local_admin("sp_0000000000000002", SimpleNamespace(id=42)) is False


def test_is_shadow_local_admin_control_db_error_returns_false(monkeypatch, caplog):
    def boom(*a, **k):
        raise RuntimeError("control db down")

    monkeypatch.setattr(guard, "control_session", boom, raising=False)
    import app.core.control_db as cdb

    monkeypatch.setattr(cdb, "control_session", boom)
    with caplog.at_level(logging.WARNING, logger=guard.__name__):
        assert guard.is_shadow_local_admin("sp_0123456789abcdef", SimpleNamespace(id=1)) is False
    assert any("读取影子管理员映射失败" in r.message for r in caplog.records)


def test_assert_not_shadow_passthrough(ctl):
    assert (
        guard.assert_not_shadow_local_admin("sp_0123456789abcdef", SimpleNamespace(id=1), SimpleNamespace(id=2))
        is None
    )


def test_assert_not_shadow_records_block_and_raises(ctl):
    from app.core.control_db import control_session
    from app.models.control import ControlAuditLog

    sid = "sp_0123456789abcdef"
    _add_shadow(sid, 42)
    actor = SimpleNamespace(id=7, username="rootadmin")
    target = SimpleNamespace(id=42, username="local_admin_abc")
    with pytest.raises(HTTPException) as ei:
        guard.assert_not_shadow_local_admin(sid, actor, target, action="重置该用户密码")
    assert ei.value.status_code == 403
    assert ei.value.detail == guard.SHADOW_ADMIN_ERROR_DETAIL

    with control_session() as db:
        rows = db.query(ControlAuditLog).filter_by(action="shadow_admin_protected").all()
        assert len(rows) == 1
        row = rows[0]
        assert row.target_type == "user" and row.target_id == "42"
        assert row.actor_user_id == 7 and row.actor_username == "rootadmin"
        assert row.actor_space_id == sid
        assert guard.SHADOW_ADMIN_PROTECTED in row.detail
        assert "重置该用户密码" in row.detail


def test_assert_not_shadow_default_action_and_missing_attributes(ctl):
    from app.core.control_db import control_session
    from app.models.control import ControlAuditLog

    sid = "sp_0123456789abcdef"
    _add_shadow(sid, 42)
    with pytest.raises(HTTPException):
        guard.assert_not_shadow_local_admin(sid, SimpleNamespace(), SimpleNamespace(id=42))
    with control_session() as db:
        row = db.query(ControlAuditLog).filter_by(action="shadow_admin_protected").one()
        assert row.actor_user_id is None and row.actor_username is None
        assert "修改该用户" in row.detail
        assert row.target_id == "42"


def test_record_block_swallows_control_audit_failure(ctl, monkeypatch, caplog):
    import app.services.space_restore_service as svc

    def boom(**kwargs):
        raise RuntimeError("audit failed")

    monkeypatch.setattr(svc, "write_control_audit", boom)
    with caplog.at_level(logging.WARNING, logger=guard.__name__):
        guard._record_shadow_admin_block(
            space_id="sp_0123456789abcdef",
            current_user=SimpleNamespace(id=1, username="u"),
            target_user=SimpleNamespace(id=2, username="t"),
            action="删除该用户",
        )
    assert any("写入影子管理员拦截控制面审计失败" in r.message for r in caplog.records)


def test_record_block_swallows_business_audit_failure(ctl, monkeypatch, caplog):
    from app.utils import audit_logger

    def boom(**kwargs):
        raise RuntimeError("business audit failed")

    monkeypatch.setattr(audit_logger.AuditLogger, "log_safely", boom)
    with caplog.at_level(logging.WARNING, logger=guard.__name__):
        guard._record_shadow_admin_block(
            space_id=None,
            current_user=SimpleNamespace(id=1, username="u"),
            target_user=SimpleNamespace(id=2, username="t"),
            action="吊销会话",
        )
    assert any("写入影子管理员拦截业务审计失败" in r.message for r in caplog.records)
    # 即使两处审计都失败，assert_* 仍抛 403
    sid = "sp_0123456789abcdef"
    _add_shadow(sid, 9)
    with pytest.raises(HTTPException) as ei:
        guard.assert_not_shadow_local_admin(sid, SimpleNamespace(id=1), SimpleNamespace(id=9))
    assert ei.value.status_code == 403


def test_record_block_business_audit_written(ctl, monkeypatch):
    from app.utils import audit_logger

    captured: list[dict] = []
    monkeypatch.setattr(
        audit_logger.AuditLogger, "log_safely", lambda **kwargs: captured.append(kwargs)
    )
    guard._record_shadow_admin_block(
        space_id="sp_0123456789abcdef",
        current_user=SimpleNamespace(id=3, username="op"),
        target_user=SimpleNamespace(id=4, username="victim"),
        action="禁用该用户",
    )
    assert len(captured) == 1
    call = captured[0]
    assert call["action"] == "shadow_admin_protected"
    assert call["user_id"] == 3 and call["username"] == "op"
    assert call["resource_type"] == "user" and call["resource_id"] == "4"
    assert call["details"]["target_username"] == "victim"
    assert call["details"]["action"] == "禁用该用户"
