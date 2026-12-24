"""v1.19.12 多数据空间：恢复服务（space_restore_service）最后 9 处行/分支补测。

覆盖：_claim_restore_lock 已完成持有者接管、_create_job_record 提交冲突回滚、
fail_restore_job 保留已有 started_at、_migrate_staging_database 升级异常、
_create_shadow_admins 影子创建返回 None、_commit_activation_intent 无作业行、
_compensate_activation 保留已有 started_at、run_restore_job 显式口令、
get_restore_job 非管理员本人、review_restored_superadmin 空间库缺用户。
"""

from __future__ import annotations

import logging
import sqlite3
import zipfile
import zlib
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError

from app.services import space_restore_service as svc
from tests.unit.test_space_restore import (  # noqa: F401 - 复用夹具
    Env,
    _job,
    _lock_holder,
    _make_backup,
    env,
    HEAD,
)


def _prep(env: Env, target: str, job_id: str):
    return svc.PreparedRestore(
        job_id=job_id,
        target_space_id=target,
        display_name="恢复空间",
        backup_filename="good.zip",
        schema_revision=HEAD,
        pii_fingerprint="fp",
        shadow_links=[],
        reviews=[],
        backup_sha256="sha",
        requested_by_user_id=1,
        requested_by_username="rootadmin",
        authorization_id=None,
    )


def _make_active_space(env: Env, sid: str) -> Path:
    from app.core.control_db import control_session
    from app.models.control import Space

    root = env.spaces_dir / sid
    (root / "database").mkdir(parents=True)
    (root / "uploads").mkdir()
    db_path = root / "database" / "rural_revitalization.db"
    import shutil as _shutil

    _shutil.copyfile(env.default_db, db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("DROP TABLE IF EXISTS alembic_version")
    conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32))")
    conn.execute("INSERT INTO alembic_version VALUES (?)", (HEAD,))
    conn.commit()
    conn.close()
    with control_session() as db:
        db.add(
            Space(id=sid, display_name="空间", status="active", is_default=0, storage_key=sid)
        )
        db.commit()
    return root


def test_claim_restore_lock_takes_over_completed_holder(env):
    from app.core.control_db import control_session
    from app.models.control import RestoreJob, RestoreLock

    with control_session() as db:
        db.add(
            RestoreJob(
                id="completed-holder",
                target_space_id="sp_0000000000000001",
                display_name="x",
                backup_filename="b.zip",
                status="completed",
                requested_by_user_id=1,
                requested_by_username="rootadmin",
                created_at=svc.utcnow(),
                updated_at=svc.utcnow(),
            )
        )
        db.add(
            RestoreLock(
                lock_name=svc.RESTORE_LOCK_NAME,
                holder_job_id="completed-holder",
                acquired_at=svc.utcnow(),
            )
        )
        db.commit()
    with control_session() as db:
        assert svc._claim_restore_lock(db, "job-takeover") is True
        db.commit()
    assert _lock_holder() == "job-takeover"


def test_create_restore_job_commit_integrity_error_rolls_back(env, monkeypatch):
    (env.backups / "commit-fail.zip").write_bytes(b"not a zip yet")
    real_control_session = svc.control_session

    class _BoomCommit:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def commit(self):
            raise IntegrityError("stmt", {}, Exception("unique"))

    @contextmanager
    def fake_control():
        with real_control_session() as db:
            yield _BoomCommit(db)

    monkeypatch.setattr(svc, "control_session", fake_control)
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.create_restore_job(
            env.admin,
            display_name="恢复空间",
            backup_filename="commit-fail.zip",
            actor_space_id="default",
        )
    assert ei.value.code == "RESTORE_IN_PROGRESS"
    assert ei.value.status_code == 409
    monkeypatch.setattr(svc, "control_session", real_control_session)
    assert _lock_holder() is None
    from app.core.control_db import control_session

    with control_session() as db:
        assert db.query(svc.RestoreJob).count() == 0


def test_fail_restore_job_preserves_existing_started_at(env):
    from app.core.control_db import control_session
    from app.models.control import RestoreJob

    started = svc.utcnow() - timedelta(minutes=5)
    with control_session() as db:
        db.add(
            RestoreJob(
                id="job-fail-started",
                target_space_id="sp_0000000000000001",
                display_name="x",
                backup_filename="b.zip",
                status="pending",
                requested_by_user_id=1,
                requested_by_username="rootadmin",
                started_at=started,
                created_at=started,
                updated_at=started,
            )
        )
        db.commit()
    before = _job("job-fail-started")["started_at"]
    svc.fail_restore_job(
        "job-fail-started", "RESTORE_FAILED", "boom", cleanup_staging=False, release_lock=False
    )
    done = _job("job-fail-started")
    assert done["status"] == "failed"
    assert done["started_at"] == before


def test_migrate_staging_database_upgrade_exception(env, monkeypatch, tmp_path, caplog):
    from alembic import command as alembic_command
    from alembic.config import Config as AlembicConfig
    from alembic.script import ScriptDirectory

    backend_root = Path(svc.__file__).resolve().parents[2]
    cfg = AlembicConfig(str(backend_root / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_root / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    head_rev = script.get_revision(HEAD)
    parent = head_rev.down_revision
    if isinstance(parent, (tuple, list)):
        parent = parent[0]
    assert parent and parent != HEAD

    db_path = tmp_path / "parent_rev.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32))")
    conn.execute("INSERT INTO alembic_version VALUES (?)", (parent,))
    conn.commit()
    conn.close()

    def boom_upgrade(config, rev):
        raise RuntimeError("upgrade failed")

    monkeypatch.setattr(alembic_command, "upgrade", boom_upgrade)
    with caplog.at_level(logging.ERROR, logger=svc.__name__):
        with pytest.raises(svc.SpaceRestoreError) as ei:
            svc._migrate_staging_database(db_path)
    assert ei.value.code == "BACKUP_SCHEMA_UNSUPPORTED"
    assert any("暂存数据库版本升级失败" in r.message for r in caplog.records)


def test_create_shadow_admins_raises_when_user_creation_returns_none(env, monkeypatch):
    from app.services.user_service import UserService

    def fake_create(self, *args, **kwargs):
        return None

    monkeypatch.setattr(UserService, "create_user_with_password_hash", fake_create)
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._create_shadow_admins(env.default_db)
    assert ei.value.code == "RESTORE_FAILED"
    assert ei.value.status_code == 500


def test_commit_activation_intent_without_job_row(env):
    from app.core.control_db import control_session
    from app.models.control import ControlAuditLog, Space

    target = "sp_00000000000000cd"
    prep = _prep(env, target, "job-no-row-intent")
    svc._commit_activation_intent(prep)
    with control_session() as db:
        space = db.get(Space, target)
        assert space is not None and space.status == "activating"
        audit = (
            db.query(ControlAuditLog)
            .filter_by(action="space_restore_activating", target_id="job-no-row-intent")
            .one()
        )
        assert target in audit.detail


def test_compensate_activation_preserves_existing_started_at(env):
    from app.core.control_db import control_session
    from app.models.control import RestoreJob

    target = "sp_00000000000000ce"
    started = svc.utcnow() - timedelta(minutes=7)
    with control_session() as db:
        db.add(
            RestoreJob(
                id="job-comp-started",
                target_space_id=target,
                display_name="x",
                backup_filename="b.zip",
                status="activating",
                requested_by_user_id=1,
                requested_by_username="rootadmin",
                started_at=started,
                created_at=started,
                updated_at=started,
            )
        )
        db.commit()
    before = _job("job-comp-started")["started_at"]
    assert svc._compensate_activation("job-comp-started", target, "RESTORE_FAILED", "m") is True
    done = _job("job-comp-started")
    assert done["status"] == "failed"
    assert done["started_at"] == before


def test_run_restore_job_explicit_password_skips_option_lookup(env):
    svc.run_restore_job("job-missing-with-password", password="explicit-pw")
    assert _lock_holder() is None
    svc.run_restore_job(
        "job-missing-with-both", password="explicit-pw", upload_path=str(env.tmp_path / "u.zip")
    )
    assert _lock_holder() is None


def test_get_restore_job_non_admin_requester_allowed(env):
    from app.core.control_db import control_session
    from app.models.control import RestoreJob

    with control_session() as db:
        db.add(
            RestoreJob(
                id="job-owned-by-normal",
                target_space_id="sp_0000000000000001",
                display_name="x",
                backup_filename="b.zip",
                status="failed",
                requested_by_user_id=env.normal.id,
                requested_by_username="worker",
                created_at=svc.utcnow(),
                updated_at=svc.utcnow(),
            )
        )
        db.commit()
    out = svc.get_restore_job(env.normal, "job-owned-by-normal", actor_space_id="default")
    assert out["id"] == "job-owned-by-normal"
    assert out["requested_by_user_id"] == env.normal.id


def test_review_restored_superadmin_missing_user_in_space_db(env):
    from app.core.control_db import control_session
    from app.core.space_registry import invalidate_space_cache
    from app.models.control import RestoredSuperadminReview

    sid = "sp_00000000000000ab"
    _make_active_space(env, sid)
    with control_session() as db:
        db.add(
            RestoredSuperadminReview(space_id=sid, user_id=99999, username="ghost")
        )
        db.commit()
    invalidate_space_cache()
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.review_restored_superadmin(env.admin, sid, 99999, "approve")
    assert ei.value.code == "RESTORE_REVIEW_NOT_FOUND"
    assert ei.value.status_code == 404
