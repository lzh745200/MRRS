"""v1.19.13 恢复失败回滚覆盖：复制中失败、审计写入失败、半创建空间清理。"""

from __future__ import annotations

from app.core.control_db import control_session
from app.models.control import (
    ControlAuditLog,
    RestoreJob,
    RestoredSuperadminReview,
    Space,
    SpaceLocalAdmin,
    SpacePiiKey,
)
from app.services import space_restore_service as svc
from tests.unit.test_space_restore import (  # noqa: F401 - 复用夹具
    HEAD,
    Env,
    _accept,
    _job,
    _lock_holder,
    _make_backup,
    env,
)


def _prep(target: str, job_id: str):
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


def test_copy_failure_mid_validation_cleans_staging_and_marks_failed(env, monkeypatch):
    """复制中失败（磁盘满等 OSError）：作业 failed、暂存清理、无半成品空间。"""
    _make_backup(env, "good.zip")
    job = _accept(env, "good.zip")

    def boom(_src, _dst, *_a, **_kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(svc.shutil, "copy2", boom)
    svc.run_restore_job(job["id"])

    done = _job(job["id"])
    assert done["status"] == "failed"
    assert done["error_code"] == "RESTORE_FAILED"
    assert _lock_holder() is None
    assert not (env.spaces_dir / ".staging" / job["id"]).exists()
    with control_session() as db:
        assert db.get(Space, job["target_space_id"]) is None
        audits = (
            db.query(ControlAuditLog)
            .filter_by(target_id=job["id"], action="space_restore_failed")
            .all()
        )
        assert audits


def test_finalize_failed_marks_job_failed_even_if_audit_write_fails(env, monkeypatch):
    """审计写入失败不得阻断失败状态落库（否则作业会永远卡在 pending）。"""
    _make_backup(env, "good.zip")
    job = _accept(env, "good.zip")

    def boom(*_a, **_kw):
        raise RuntimeError("audit storage broken")

    monkeypatch.setattr(svc, "write_control_audit", boom)
    svc._finalize_failed(job["id"], "RESTORE_FAILED", "x")

    done = _job(job["id"])
    assert done["status"] == "failed"
    assert done["error_code"] == "RESTORE_FAILED"
    assert _lock_holder() is None


def test_compensate_activation_survives_audit_failure(env, monkeypatch):
    """补偿事务里审计写失败：仍需删净半创建的空间关联行并把作业标 failed。"""
    target = "sp_0000000000000009"
    job_id = "job-comp-audit"
    with control_session() as db:
        db.add(
            RestoreJob(
                id=job_id,
                target_space_id=target,
                display_name="x",
                backup_filename="good.zip",
                status="pending",
                requested_by_user_id=1,
                requested_by_username="rootadmin",
                created_at=svc.utcnow(),
                updated_at=svc.utcnow(),
            )
        )
        db.commit()

    svc._commit_activation_intent(_prep(target, job_id))
    with control_session() as db:
        assert db.get(Space, target) is not None
        assert db.query(SpacePiiKey).filter_by(space_id=target).count() == 1

    def boom(*_a, **_kw):
        raise RuntimeError("audit storage broken")

    monkeypatch.setattr(svc, "write_control_audit", boom)
    assert svc._compensate_activation(
        job_id, target, "RESTORE_ACTIVATION_FAILED", "失败"
    ) is True

    with control_session() as db:
        assert db.get(Space, target) is None
        assert db.query(SpaceLocalAdmin).filter_by(space_id=target).count() == 0
        assert db.query(RestoredSuperadminReview).filter_by(space_id=target).count() == 0
        assert db.query(SpacePiiKey).filter_by(space_id=target).count() == 0
        assert db.get(RestoreJob, job_id).status == "failed"


def test_fail_restore_job_marks_failed_even_if_audit_write_fails(env, monkeypatch):
    """上传失败等路径的 fail_restore_job：审计写入失败不得回滚 failed 状态。"""
    _make_backup(env, "good.zip")
    job = _accept(env, "good.zip")
    staging = svc.get_staging_dir(job["id"])
    staging.mkdir(parents=True, exist_ok=True)
    (staging / "half.bin").write_bytes(b"x")

    def boom(*_a, **_kw):
        raise RuntimeError("audit storage broken")

    monkeypatch.setattr(svc, "write_control_audit", boom)
    svc.fail_restore_job(job["id"], "RESTORE_UPLOAD_FAILED")

    done = _job(job["id"])
    assert done["status"] == "failed"
    assert done["error_code"] == "RESTORE_UPLOAD_FAILED"
    assert _lock_holder() is None
    assert not staging.exists()
