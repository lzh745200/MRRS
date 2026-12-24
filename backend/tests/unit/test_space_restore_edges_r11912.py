"""v1.19.12 多数据空间：恢复服务（app.services.space_restore_service）剩余分支补测。

复用 test_space_restore 的 env 夹具，只补未覆盖的行/分支。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import IntegrityError

from app.services import space_restore_service as svc

from tests.unit.test_space_restore import (  # noqa: F401 - 复用夹具与构造器
    Env,
    _accept,
    _job,
    _lock_holder,
    _make_backup,
    env,
    HEAD,
    SECRET,
)


def _paths(env: Env, target: str) -> Path:
    return env.spaces_dir / target


# ---------------------------------------------------------------------------
# _claim_restore_lock
# ---------------------------------------------------------------------------


def test_claim_restore_lock_insert_conflict_returns_false(env, monkeypatch):
    from app.core.control_db import control_session
    from app.models.control import RestoreLock

    real_flush = None

    def boom_flush(self, *a, **k):
        raise IntegrityError("stmt", {}, Exception("dup"))

    with control_session() as db:
        real_flush = type(db).flush
        assert db.get(RestoreLock, svc.RESTORE_LOCK_NAME) is None
    monkeypatch.setattr(type(db), "flush", boom_flush)
    with control_session() as db:
        assert svc._claim_restore_lock(db, "job-1") is False
        assert db.get(RestoreLock, svc.RESTORE_LOCK_NAME) is None
    monkeypatch.setattr(type(db), "flush", real_flush)


def test_claim_restore_lock_same_holder_returns_true(env):
    from app.core.control_db import control_session

    with control_session() as db:
        assert svc._claim_restore_lock(db, "job-1") is True
        db.commit()
        assert svc._claim_restore_lock(db, "job-1") is True


def test_claim_restore_lock_holder_missing_or_failed(env):
    from app.core.control_db import control_session
    from app.models.control import RestoreJob, RestoreLock

    with control_session() as db:
        assert svc._claim_restore_lock(db, "job-1") is True
        db.commit()

    # holder 行已不存在 → 走 holder is None 分支，正常接管
    with control_session() as db:
        lock = db.get(RestoreLock, svc.RESTORE_LOCK_NAME)
        lock.holder_job_id = "ghost-job"
        db.commit()
    with control_session() as db:
        assert svc._claim_restore_lock(db, "job-2") is True
        db.commit()
    with control_session() as db:
        assert db.get(RestoreLock, svc.RESTORE_LOCK_NAME).holder_job_id == "job-2"

    # holder 已 failed → 接管
    with control_session() as db:
        lock = db.get(RestoreLock, svc.RESTORE_LOCK_NAME)
        lock.holder_job_id = None
        db.commit()
    with control_session() as db:
        db.add(
            RestoreJob(
                id="failed-holder",
                target_space_id="sp_0000000000000001",
                display_name="x",
                backup_filename="b.zip",
                status="failed",
                requested_by_user_id=1,
                requested_by_username="rootadmin",
                created_at=svc.utcnow(),
                updated_at=svc.utcnow(),
            )
        )
        lock = db.get(RestoreLock, svc.RESTORE_LOCK_NAME)
        lock.holder_job_id = "failed-holder"
        db.commit()
    with control_session() as db:
        assert svc._claim_restore_lock(db, "job-3") is True
        db.commit()


def test_claim_restore_lock_stale_holder_marked_failed(env):
    from app.core.control_db import control_session
    from app.models.control import RestoreJob, RestoreLock

    stale = svc.utcnow() - timedelta(hours=svc.RESTORE_STALE_HOURS + 1)
    with control_session() as db:
        db.add(
            RestoreJob(
                id="stale-job",
                target_space_id="sp_0000000000000001",
                display_name="x",
                backup_filename="b.zip",
                status="validating",
                requested_by_user_id=1,
                requested_by_username="rootadmin",
                started_at=stale,
                created_at=stale,
                updated_at=stale,
            )
        )
        db.add(RestoreLock(lock_name=svc.RESTORE_LOCK_NAME, holder_job_id="stale-job", acquired_at=stale))
        db.commit()
    with control_session() as db:
        assert svc._claim_restore_lock(db, "job-new") is True
        db.commit()
    with control_session() as db:
        holder = db.get(RestoreJob, "stale-job")
        assert holder.status == "failed"
        assert holder.error_code == "RESTORE_INTERRUPTED"
        assert holder.finished_at is not None
        assert db.get(RestoreLock, svc.RESTORE_LOCK_NAME).holder_job_id == "job-new"


def test_claim_restore_lock_rowcount_zero_returns_false(env, monkeypatch):
    """holder 未变化且 UPDATE 影响 0 行（被并发抢先）→ 返回 False。"""
    from app.core.control_db import control_session
    from app.models.control import RestoreLock

    with control_session() as db:
        assert svc._claim_restore_lock(db, "job-1") is True
        db.commit()

    class _Result:
        rowcount = 0

    with control_session() as db:
        real_execute = type(db).execute

    def fake_execute(self, stmt, *a, **k):
        if str(stmt).lstrip().upper().startswith("UPDATE"):
            return _Result()
        return real_execute(self, stmt, *a, **k)

    monkeypatch.setattr(type(db), "execute", fake_execute)
    with control_session() as db:
        lock = db.get(RestoreLock, svc.RESTORE_LOCK_NAME)
        assert lock is not None
        assert svc._claim_restore_lock(db, "job-2") is False
    monkeypatch.setattr(type(db), "execute", real_execute)


# ---------------------------------------------------------------------------
# _extract_backup_zip 边界
# ---------------------------------------------------------------------------


def test_extract_backup_zip_disk_usage_failure_and_extract_error(env, monkeypatch, tmp_path):
    import zipfile

    zip_path = tmp_path / "ok.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("a.txt", "x")

    import app.services.space_restore_service as mod

    real_usage = mod.shutil.disk_usage

    def boom_usage(path):
        raise OSError("no stat")

    monkeypatch.setattr(mod.shutil, "disk_usage", boom_usage)
    total = svc._extract_backup_zip(str(zip_path), tmp_path / "out1", tmp_path)
    assert total == 1
    assert (tmp_path / "out1" / "a.txt").is_file()
    monkeypatch.setattr(mod.shutil, "disk_usage", real_usage)

    # extractall 抛异常 → BACKUP_ZIP_INVALID
    zip2 = tmp_path / "bad-extract.zip"
    with zipfile.ZipFile(zip2, "w") as zf:
        zf.writestr("b.txt", "y")

    real_extract = zipfile.ZipFile.extractall

    def boom_extract(self, *a, **k):
        raise RuntimeError("crc")

    monkeypatch.setattr(zipfile.ZipFile, "extractall", boom_extract)
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._extract_backup_zip(str(zip2), tmp_path / "out2", tmp_path)
    assert ei.value.code == "BACKUP_ZIP_INVALID"
    monkeypatch.setattr(zipfile.ZipFile, "extractall", real_extract)


# ---------------------------------------------------------------------------
# _check_sqlite_integrity / _read_schema_revision / _migrate_staging_database
# ---------------------------------------------------------------------------


def test_check_sqlite_integrity_and_revision_edge_cases(env, monkeypatch, tmp_path):
    import app.services.space_restore_service as mod

    db = tmp_path / "integrity.sqlite"
    sqlite3.connect(db).close()
    svc._check_sqlite_integrity(db)  # 空库通过

    # integrity_check 返回非 ok
    class FakeConn:
        def __init__(self, mode):
            self.mode = mode

        def execute(self, sql):
            if "integrity_check" in sql:
                return SimpleNamespace(fetchone=lambda: ("corrupt",))
            return SimpleNamespace(fetchall=lambda: [])

        def close(self):
            pass

    monkeypatch.setattr(mod.sqlite3, "connect", lambda *a, **k: FakeConn("bad"))
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._check_sqlite_integrity(db)
    assert ei.value.code == "BACKUP_INTEGRITY_FAILED"

    # 外键违例
    class FkConn(FakeConn):
        def execute(self, sql):
            if "integrity_check" in sql:
                return SimpleNamespace(fetchone=lambda: ("ok",))
            return SimpleNamespace(fetchall=lambda: [(1,)])

    monkeypatch.setattr(mod.sqlite3, "connect", lambda *a, **k: FkConn("fk"))
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._check_sqlite_integrity(db)
    assert ei.value.code == "BACKUP_INTEGRITY_FAILED"

    # sqlite3.Error → BACKUP_INTEGRITY_FAILED
    real_connect = sqlite3.connect

    def boom_connect(*a, **k):
        raise sqlite3.DatabaseError("disk image malformed")

    monkeypatch.setattr(mod.sqlite3, "connect", boom_connect)
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._check_sqlite_integrity(db)
    assert ei.value.code == "BACKUP_INTEGRITY_FAILED"

    def raising_connect(*a, **k):
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(mod.sqlite3, "connect", raising_connect)
    assert svc._read_schema_revision(db) is None
    monkeypatch.setattr(mod.sqlite3, "connect", real_connect)


def test_read_schema_revision_variants(tmp_path):
    db = tmp_path / "rev.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32))")
    conn.commit()
    conn.close()
    assert svc._read_schema_revision(db) is None  # 空表
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO alembic_version VALUES (NULL)")
    conn.commit()
    conn.close()
    assert svc._read_schema_revision(db) is None  # NULL
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM alembic_version")
    conn.execute("INSERT INTO alembic_version VALUES ('rev1')")
    conn.commit()
    conn.close()
    assert svc._read_schema_revision(db) == "rev1"
    # 无表 → None
    empty = tmp_path / "empty.sqlite"
    sqlite3.connect(empty).close()
    assert svc._read_schema_revision(empty) is None


def test_migrate_staging_database_error_paths(env, monkeypatch, tmp_path):
    # 无 revision
    db = tmp_path / "no_rev.sqlite"
    sqlite3.connect(db).close()
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._migrate_staging_database(db)
    assert ei.value.code == "BACKUP_SCHEMA_UNSUPPORTED"

    # 未知 revision
    db2 = tmp_path / "unknown.sqlite"
    conn = sqlite3.connect(db2)
    conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32))")
    conn.execute("INSERT INTO alembic_version VALUES ('no_such_rev')")
    conn.commit()
    conn.close()
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._migrate_staging_database(db2)
    assert ei.value.code == "BACKUP_SCHEMA_UNSUPPORTED"

    # Alembic 元数据读取失败
    db3 = tmp_path / "known.sqlite"
    conn = sqlite3.connect(db3)
    conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32))")
    conn.execute("INSERT INTO alembic_version VALUES ('some_rev')")
    conn.commit()
    conn.close()
    import alembic.script

    real_from_config = alembic.script.ScriptDirectory.from_config
    real_get_heads = alembic.script.ScriptDirectory.get_heads
    real_walk = alembic.script.ScriptDirectory.walk_revisions

    monkeypatch.setattr(
        alembic.script.ScriptDirectory,
        "from_config",
        classmethod(lambda cls, cfg: (_ for _ in ()).throw(RuntimeError("bad cfg"))),
    )
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._migrate_staging_database(db3)
    assert ei.value.code == "BACKUP_SCHEMA_UNSUPPORTED"
    monkeypatch.setattr(alembic.script.ScriptDirectory, "from_config", real_from_config)

    # 多 head
    monkeypatch.setattr(alembic.script.ScriptDirectory, "get_heads", lambda self: ["a", "b"])
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._migrate_staging_database(db3)
    assert ei.value.code == "BACKUP_SCHEMA_UNSUPPORTED"
    monkeypatch.setattr(alembic.script.ScriptDirectory, "get_heads", real_get_heads)

    # 升级抛异常
    from alembic import command as alembic_command

    real_upgrade = alembic_command.upgrade

    def boom_upgrade(cfg, rev):
        raise RuntimeError("upgrade failed")

    monkeypatch.setattr(alembic_command, "upgrade", boom_upgrade)
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._migrate_staging_database(db3)
    assert ei.value.code == "BACKUP_SCHEMA_UNSUPPORTED"

    # 升级后版本仍非 head
    monkeypatch.setattr(alembic_command, "upgrade", lambda cfg, rev: None)
    monkeypatch.setattr(
        alembic.script.ScriptDirectory,
        "walk_revisions",
        lambda self: [SimpleNamespace(revision="some_rev"), SimpleNamespace(revision=HEAD)],
    )
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._migrate_staging_database(db3)
    assert ei.value.code == "BACKUP_SCHEMA_UNSUPPORTED"
    monkeypatch.setattr(alembic_command, "upgrade", real_upgrade)
    monkeypatch.setattr(alembic.script.ScriptDirectory, "walk_revisions", real_walk)


# ---------------------------------------------------------------------------
# _run_validation 边界（加密包/缺文件/重复暂存目录）
# ---------------------------------------------------------------------------


def test_run_validation_missing_source_and_encrypted_password_errors(env, monkeypatch):
    # 直接调内部：缺失文件
    job = {
        "id": "job-missing-src",
        "target_space_id": "sp_0000000000000001",
        "display_name": "恢复空间",
        "backup_filename": "nope.zip",
        "requested_by_user_id": 1,
        "requested_by_username": "rootadmin",
    }
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._run_validation(job, None, None)
    assert ei.value.code == "BACKUP_NOT_FOUND"

    # upload_path 指向不存在的文件
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._run_validation(job, None, str(env.tmp_path / "ghost.zip"))
    assert ei.value.code == "BACKUP_NOT_FOUND"

    # 加密包但未给密码
    enc = env.backups / "enc.zip"
    enc.write_bytes(b"MRRMS_BACKUP_ENCRYPTED_V1" + b"\x00" * 64)
    job2 = dict(job, id="job-enc", backup_filename="enc.zip")
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._run_validation(job2, None, None)
    assert ei.value.code == "BACKUP_ENCRYPTED"

    # 密码错误（_decrypt_to_temp 抛异常）
    from app.services.backup_service import BackupService

    def boom_decrypt(path, password):
        raise ValueError("bad password")

    monkeypatch.setattr(BackupService, "_decrypt_to_temp", staticmethod(boom_decrypt))
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._run_validation(job2, "wrong", None)
    assert ei.value.code == "BACKUP_PASSWORD_INVALID"

    # 解密成功：临时文件在 finally 被清理（清理失败只告警）
    decrypted = env.tmp_path / "dec.zip"
    _make_backup(env, "dec-src.zip")
    import shutil as _shutil

    _shutil.copyfile(env.backups / "dec-src.zip", decrypted)
    monkeypatch.setattr(
        BackupService, "_decrypt_to_temp", staticmethod(lambda p, pw: str(decrypted))
    )
    monkeypatch.setattr(svc, "_install_pii_key", lambda info, stage: (_ for _ in ()).throw(
        svc.SpaceRestoreError("BACKUP_PII_KEY_MISSING", None, 400)
    ))
    # 让清理阶段 os.remove 抛异常以覆盖 warning 分支
    real_remove = svc.os.remove
    monkeypatch.setattr(svc.os, "remove", lambda p: (_ for _ in ()).throw(OSError("locked")))
    with pytest.raises(svc.SpaceRestoreError):
        svc._run_validation(job2, "right", None)
    monkeypatch.setattr(svc.os, "remove", real_remove)


def test_run_validation_reuses_existing_staging_dirs(env, monkeypatch):
    """暂存目录已存在时走 rmtree 清理分支（extract/stage 复用）。"""
    _make_backup(env, "reuse.zip")
    job_id = "job-reuse"
    staging = env.spaces_dir / ".staging" / job_id
    (staging / "extract" / "old").mkdir(parents=True)
    (staging / "stage" / "old").mkdir(parents=True)
    (staging / "extract" / "old" / "x").write_text("x", encoding="utf-8")
    (staging / "stage" / "old" / "y").write_text("y", encoding="utf-8")
    job = {
        "id": job_id,
        "target_space_id": "sp_0000000000000001",
        "display_name": "恢复空间",
        "backup_filename": "reuse.zip",
        "requested_by_user_id": 1,
        "requested_by_username": "rootadmin",
    }
    monkeypatch.setattr(svc, "_install_pii_key", lambda info, stage: (_ for _ in ()).throw(
        svc.SpaceRestoreError("BACKUP_PII_KEY_MISSING", None, 400)
    ))
    with pytest.raises(svc.SpaceRestoreError):
        svc._run_validation(job, None, None)
    assert not (staging / "extract" / "old").exists()
    assert not (staging / "stage" / "old").exists()


def test_run_validation_uploads_dir_absent(env, monkeypatch):
    """备份包无 uploads 目录时跳过 copytree。"""
    import zipfile

    path = env.backups / "no-uploads.zip"
    import shutil as _shutil

    src = env.tmp_path / "no_uploads_src.sqlite"
    _shutil.copyfile(env.default_db, src)
    with zipfile.ZipFile(path, "w") as zf:
        zf.write(src, "data/rural_revitalization.db")
        zf.writestr("backup_info.json", '{"format_version": 2}')
    conn = sqlite3.connect(src)
    conn.execute("DROP TABLE IF EXISTS alembic_version")
    conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32))")
    conn.execute("INSERT INTO alembic_version VALUES (?)", (HEAD,))
    conn.commit()
    conn.close()
    # 重新打包（先改库再写 zip）
    with zipfile.ZipFile(path, "w") as zf:
        zf.write(src, "data/rural_revitalization.db")
        zf.writestr("backup_info.json", '{"format_version": 2}')
    job = {
        "id": "job-no-uploads",
        "target_space_id": "sp_0000000000000001",
        "display_name": "恢复空间",
        "backup_filename": "no-uploads.zip",
        "requested_by_user_id": 1,
        "requested_by_username": "rootadmin",
    }
    monkeypatch.setattr(svc, "_install_pii_key", lambda info, stage: (_ for _ in ()).throw(
        svc.SpaceRestoreError("BACKUP_PII_KEY_MISSING", None, 400)
    ))
    with pytest.raises(svc.SpaceRestoreError):
        svc._run_validation(job, None, None)


# ---------------------------------------------------------------------------
# _control_database_path / _snapshot_control_database
# ---------------------------------------------------------------------------


def test_control_database_path_missing_database(env, monkeypatch):
    import app.services.space_restore_service as mod

    fake_url = SimpleNamespace(database=None)
    monkeypatch.setattr(mod, "get_control_engine", lambda: SimpleNamespace(url=fake_url))
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._control_database_path()
    assert ei.value.code == "RESTORE_ACTIVATION_FAILED"


def test_snapshot_control_database_chmod_failures_are_tolerated(env, monkeypatch):
    import app.services.space_restore_service as mod

    real_chmod = mod.os.chmod

    def boom_chmod(path, mode):
        raise OSError("no chmod")

    monkeypatch.setattr(mod.os, "chmod", boom_chmod)
    snap = svc._snapshot_control_database("job-chmod")
    assert snap.is_file()
    monkeypatch.setattr(mod.os, "chmod", real_chmod)


# ---------------------------------------------------------------------------
# 激活事务 / 补偿事务
# ---------------------------------------------------------------------------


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


def test_commit_activation_intent_rolls_back_on_failure(env):
    target = "sp_0000000000000001"
    prep = _prep(env, target, "job-intent-fail")
    from app.core.control_db import control_session
    from app.models.control import RestoreJob, Space

    # 先放一条同 id 的空间行，让 commit 触发主键冲突
    with control_session() as db:
        db.add(Space(id=target, display_name="dup", status="active", is_default=0, storage_key=target))
        db.add(
            RestoreJob(
                id="job-intent-fail",
                target_space_id=None,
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
    with pytest.raises(IntegrityError):
        svc._commit_activation_intent(prep)
    with control_session() as db:
        # 回滚后 job 仍为 pending
        assert db.get(RestoreJob, "job-intent-fail").status == "pending"


def test_finalize_activation_requires_activating_space(env):
    from app.core.control_db import control_session
    from app.models.control import RestoreJob, Space

    target = "sp_0000000000000001"
    prep = _prep(env, target, "job-fin-fail")
    with control_session() as db:
        db.add(
            RestoreJob(
                id="job-fin-fail",
                target_space_id=target,
                display_name="x",
                backup_filename="good.zip",
                status="activating",
                requested_by_user_id=1,
                requested_by_username="rootadmin",
                created_at=svc.utcnow(),
                updated_at=svc.utcnow(),
            )
        )
        db.commit()
    # 空间行缺失 → RESTORE_ACTIVATION_FAILED
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._finalize_activation(prep)
    assert ei.value.code == "RESTORE_ACTIVATION_FAILED"
    # 状态不是 activating → 同样失败
    with control_session() as db:
        db.add(Space(id=target, display_name="x", status="quarantined", is_default=0, storage_key=target))
        db.commit()
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._finalize_activation(prep)
    assert ei.value.code == "RESTORE_ACTIVATION_FAILED"


def test_finalize_activation_without_job_row(env):
    from app.core.control_db import control_session
    from app.models.control import Space

    target = "sp_0000000000000002"
    prep = _prep(env, target, "job-missing-row")
    with control_session() as db:
        db.add(Space(id=target, display_name="x", status="activating", is_default=0, storage_key=target))
        db.commit()
    svc._finalize_activation(prep)
    with control_session() as db:
        assert db.get(Space, target).status == "active"


def test_compensate_activation_without_job_row_and_engine_errors(env, monkeypatch, caplog):
    from app.core.control_db import control_session
    from app.models.control import ControlAuditLog

    import logging

    target = "sp_0000000000000003"
    from app.core import space_registry as reg

    monkeypatch.setattr(svc, "dispose_space_engine", lambda sid: (_ for _ in ()).throw(RuntimeError("dispose")))
    monkeypatch.setattr(svc, "invalidate_space_cache", lambda sid=None: (_ for _ in ()).throw(RuntimeError("cache")))
    with caplog.at_level(logging.WARNING, logger=svc.__name__):
        ok = svc._compensate_activation(
            "job-ghost", target, "RESTORE_FAILED", "msg", backup_filename="b.zip"
        )
    assert ok is True
    assert any("释放恢复失败空间引擎异常" in r.message for r in caplog.records)
    assert any("清理恢复失败空间缓存异常" in r.message for r in caplog.records)
    with control_session() as db:
        audit = (
            db.query(ControlAuditLog)
            .filter_by(action="space_restore_rolled_back", target_id="job-ghost")
            .one()
        )
        assert "RESTORE_FAILED" in audit.detail
        assert "b.zip" in audit.detail


def test_compensate_activation_fills_from_job_and_sets_started_at(env):
    from app.core.control_db import control_session
    from app.models.control import ControlAuditLog, RestoreJob

    target = "sp_0000000000000004"
    with control_session() as db:
        db.add(
            RestoreJob(
                id="job-comp",
                target_space_id=target,
                display_name="x",
                backup_filename="from-job.zip",
                status="activating",
                requested_by_user_id=9,
                requested_by_username="requester",
                started_at=None,
                created_at=svc.utcnow(),
                updated_at=svc.utcnow(),
            )
        )
        db.commit()
    assert svc._compensate_activation("job-comp", target, "RESTORE_SPACE_START_FAILED", "启动失败") is True
    with control_session() as db:
        job = db.get(RestoreJob, "job-comp")
        assert job.status == "failed" and job.error_code == "RESTORE_SPACE_START_FAILED"
        assert job.started_at is not None and job.finished_at is not None
        assert job.error_message == "启动失败"
        audit = (
            db.query(ControlAuditLog)
            .filter_by(action="space_restore_rolled_back", target_id="job-comp")
            .one()
        )
        assert "from-job.zip" in audit.detail
        assert audit.actor_user_id == 9 and audit.actor_username == "requester"


def test_compensate_activation_db_failure_returns_false(env, monkeypatch, caplog):
    import logging
    from contextlib import contextmanager

    @contextmanager
    def broken():
        raise RuntimeError("db down")
        yield  # pragma: no cover

    monkeypatch.setattr(svc, "control_session", broken)
    with caplog.at_level(logging.ERROR, logger=svc.__name__):
        assert svc._compensate_activation("job-x", "sp_0000000000000005", "RESTORE_FAILED", "m") is False
    assert any("恢复激活补偿事务失败" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# _activate_and_start 失败分支
# ---------------------------------------------------------------------------


def test_activate_and_start_conflict_when_target_dir_exists(env, tmp_path):
    target = "sp_0000000000000001"
    prep = _prep(env, target, "job-conflict")
    stage = env.tmp_path / "stage-x"
    stage.mkdir()
    (env.spaces_dir / target).mkdir(parents=True)
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._activate_and_start(prep, stage)
    assert ei.value.code == "RESTORE_CONFLICT"


def test_activate_and_start_rename_failure(env, monkeypatch):
    target = "sp_0000000000000002"
    prep = _prep(env, target, "job-rename")
    stage = env.tmp_path / "stage-y"
    stage.mkdir()
    monkeypatch.setattr(svc.os, "rename", lambda a, b: (_ for _ in ()).throw(OSError("busy")))
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._activate_and_start(prep, stage)
    assert ei.value.code == "RESTORE_ACTIVATION_FAILED"


def test_activate_and_start_commit_intent_failure_compensates(env, monkeypatch):
    target = "sp_0000000000000003"
    prep = _prep(env, target, "job-intent")
    stage = env.tmp_path / "stage-z"
    stage.mkdir()
    (stage / "database").mkdir()
    calls: list[tuple] = []
    monkeypatch.setattr(
        svc, "_commit_activation_intent", lambda p: (_ for _ in ()).throw(RuntimeError("intent failed"))
    )
    monkeypatch.setattr(
        svc, "_compensate_activation", lambda *a, **k: calls.append((a, k)) or True
    )
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._activate_and_start(prep, stage)
    assert ei.value.code == "RESTORE_ACTIVATION_FAILED"
    assert calls and calls[0][0][2] == "RESTORE_ACTIVATION_FAILED"


def test_activate_and_start_reset_key_cache_failure_and_start_failure(env, monkeypatch, caplog):
    import logging
    import app.core.pii_crypto as pii

    target = "sp_0000000000000004"
    prep = _prep(env, target, "job-startfail")
    stage = env.tmp_path / "stage-w"
    stage.mkdir()
    (stage / "database").mkdir()
    monkeypatch.setattr(svc, "_snapshot_control_database", lambda jid: env.tmp_path / "snap.db")
    monkeypatch.setattr(svc, "_commit_activation_intent", lambda p: None)
    monkeypatch.setattr(pii, "reset_key_cache", lambda: (_ for _ in ()).throw(RuntimeError("cache")))
    import app.core.space_lifecycle as lc

    monkeypatch.setattr(lc, "start_space", lambda sid, allow_activating=False: False)
    calls: list[tuple] = []
    monkeypatch.setattr(svc, "_compensate_activation", lambda *a, **k: calls.append((a, k)) or True)
    with caplog.at_level(logging.WARNING, logger=svc.__name__):
        with pytest.raises(svc.SpaceRestoreError) as ei:
            svc._activate_and_start(prep, stage)
    assert ei.value.code == "RESTORE_SPACE_START_FAILED"
    assert any("重置 PII 密钥缓存失败" in r.message for r in caplog.records)
    assert calls and calls[0][0][2] == "RESTORE_SPACE_START_FAILED"


def test_activate_and_start_start_space_exception(env, monkeypatch):
    target = "sp_0000000000000005"
    prep = _prep(env, target, "job-startexc")
    stage = env.tmp_path / "stage-v"
    stage.mkdir()
    (stage / "database").mkdir()
    monkeypatch.setattr(svc, "_snapshot_control_database", lambda jid: env.tmp_path / "snap.db")
    monkeypatch.setattr(svc, "_commit_activation_intent", lambda p: None)
    import app.core.space_lifecycle as lc

    monkeypatch.setattr(lc, "start_space", lambda sid, allow_activating=False: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(svc, "_compensate_activation", lambda *a, **k: True)
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._activate_and_start(prep, stage)
    assert ei.value.code == "RESTORE_SPACE_START_FAILED"


def test_activate_and_start_finalize_failure_compensates(env, monkeypatch, caplog):
    import logging

    target = "sp_0000000000000006"
    prep = _prep(env, target, "job-finalize")
    stage = env.tmp_path / "stage-u"
    stage.mkdir()
    (stage / "database").mkdir()
    monkeypatch.setattr(svc, "_snapshot_control_database", lambda jid: env.tmp_path / "snap.db")
    monkeypatch.setattr(svc, "_commit_activation_intent", lambda p: None)
    import app.core.space_lifecycle as lc

    monkeypatch.setattr(lc, "start_space", lambda sid, allow_activating=False: True)
    monkeypatch.setattr(svc, "_finalize_activation", lambda p: (_ for _ in ()).throw(RuntimeError("finalize")))
    monkeypatch.setattr(svc, "dispose_space_engine", lambda sid: (_ for _ in ()).throw(RuntimeError("dispose")))
    calls: list[tuple] = []
    monkeypatch.setattr(svc, "_compensate_activation", lambda *a, **k: calls.append((a, k)) or True)
    with caplog.at_level(logging.WARNING, logger=svc.__name__):
        with pytest.raises(svc.SpaceRestoreError) as ei:
            svc._activate_and_start(prep, stage)
    assert ei.value.code == "RESTORE_ACTIVATION_FAILED"
    assert any("停止未确认激活空间引擎异常" in r.message for r in caplog.records)
    assert calls and calls[0][0][2] == "RESTORE_ACTIVATION_FAILED"


# ---------------------------------------------------------------------------
# _finalize_failed / run_restore_job 边界
# ---------------------------------------------------------------------------


def test_finalize_failed_skips_missing_and_completed_jobs(env):
    from app.core.control_db import control_session
    from app.models.control import ControlAuditLog, RestoreJob

    svc._finalize_failed("no-such-job", "X", "m")
    with control_session() as db:
        db.add(
            RestoreJob(
                id="done-job",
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
        db.commit()
    svc._finalize_failed("done-job", "X", "m")
    with control_session() as db:
        assert db.get(RestoreJob, "done-job").status == "completed"
        assert db.query(ControlAuditLog).filter_by(action="space_restore_failed").count() == 0


def test_finalize_failed_handles_exception_and_staging_cleanup_failure(env, monkeypatch, caplog):
    import logging
    from contextlib import contextmanager

    @contextmanager
    def broken():
        raise RuntimeError("db down")
        yield  # pragma: no cover

    monkeypatch.setattr(svc, "control_session", broken)
    monkeypatch.setattr(svc, "get_staging_dir", lambda jid: (_ for _ in ()).throw(RuntimeError("bad dir")))
    with caplog.at_level(logging.WARNING, logger=svc.__name__):
        svc._finalize_failed("job-err", "RESTORE_FAILED", "m")
    assert any("写入恢复失败状态异常" in r.message for r in caplog.records)
    assert any("清理恢复暂存目录失败" in r.message for r in caplog.records)


def test_finalize_failed_releases_lock(env):
    from app.core.control_db import control_session
    from app.models.control import RestoreJob, RestoreLock

    with control_session() as db:
        db.add(
            RestoreJob(
                id="job-lock-rel",
                target_space_id="sp_0000000000000001",
                display_name="x",
                backup_filename="b.zip",
                status="validating",
                requested_by_user_id=1,
                requested_by_username="rootadmin",
                started_at=None,
                created_at=svc.utcnow(),
                updated_at=svc.utcnow(),
            )
        )
        db.add(RestoreLock(lock_name=svc.RESTORE_LOCK_NAME, holder_job_id="job-lock-rel"))
        db.commit()
    svc._finalize_failed("job-lock-rel", "RESTORE_FAILED", "m")
    assert _lock_holder() is None
    assert _job("job-lock-rel")["status"] == "failed"


def test_run_restore_job_skips_missing_or_non_pending_job(env):
    svc.run_restore_job("no-such-job")
    from app.core.control_db import control_session
    from app.models.control import RestoreJob

    with control_session() as db:
        db.add(
            RestoreJob(
                id="job-completed-skip",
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
        db.commit()
    svc.run_restore_job("job-completed-skip")
    assert _job("job-completed-skip")["status"] == "completed"


def test_run_restore_job_generic_exception_maps_to_restore_failed(env, monkeypatch):
    _make_backup(env, "generic.zip")
    job = _accept(env, "generic.zip")
    monkeypatch.setattr(svc, "_run_validation", lambda *a, **k: (_ for _ in ()).throw(ValueError("unexpected")))
    svc.run_restore_job(job["id"])
    done = _job(job["id"])
    assert done["status"] == "failed" and done["error_code"] == "RESTORE_FAILED"
    assert _lock_holder() is None


def test_run_restore_job_success_staging_cleanup_failure(env, monkeypatch, caplog):
    import logging

    _make_backup(env, "cleanup.zip")
    job = _accept(env, "cleanup.zip")
    real_rmtree = svc.shutil.rmtree
    staging_dir = svc.get_staging_dir(job["id"])

    def flaky_rmtree(path, *a, **k):
        if str(path) == str(staging_dir):
            raise OSError("locked")
        return real_rmtree(path, *a, **k)

    monkeypatch.setattr(svc.shutil, "rmtree", flaky_rmtree)
    with caplog.at_level(logging.WARNING, logger=svc.__name__):
        svc.run_restore_job(job["id"])
    assert _job(job["id"])["status"] == "completed"
    assert any("清理恢复暂存目录失败" in r.message for r in caplog.records)
    monkeypatch.setattr(svc.shutil, "rmtree", real_rmtree)
    _paths(env, job["target_space_id"]).exists()


def test_run_restore_job_worker_lock_timeout(env, monkeypatch, caplog):
    import logging
    import threading

    _make_backup(env, "locked.zip")
    job = _accept(env, "locked.zip")

    class _BusyLock:
        def acquire(self, timeout=None):
            return False

        def release(self):  # pragma: no cover - 不应被调用
            pass

    real_lock = svc._WORKER_LOCK
    monkeypatch.setattr(svc, "_WORKER_LOCK", _BusyLock())
    with caplog.at_level(logging.ERROR, logger=svc.__name__):
        svc.run_restore_job(job["id"])
    assert any("等待恢复执行锁超时" in r.message for r in caplog.records)
    assert _job(job["id"])["status"] == "pending"
    monkeypatch.setattr(svc, "_WORKER_LOCK", real_lock)
    svc.fail_restore_job(job["id"], "RESTORE_FAILED", "cleanup")


# ---------------------------------------------------------------------------
# 查询 / 权限
# ---------------------------------------------------------------------------


def test_list_spaces_view_failure_and_default_flag(env, monkeypatch):
    import app.services.space_restore_service as mod

    real_list = mod.list_spaces
    monkeypatch.setattr(mod, "list_spaces", lambda: (_ for _ in ()).throw(RuntimeError("db")))
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.list_spaces_view(env.admin)
    assert ei.value.status_code == 500
    monkeypatch.setattr(mod, "list_spaces", real_list)
    rows = svc.list_spaces_view(env.admin)
    default = [r for r in rows if r["id"] == "default"][0]
    assert default["is_default"] is True


def test_list_restore_jobs_actor_none_and_paging(env):
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.list_restore_jobs(None, actor_space_id="default")
    assert ei.value.status_code == 403
    items, total = svc.list_restore_jobs(env.admin, page=0, page_size=0, actor_space_id="default")
    assert (items, total) == ([], 0)
    _make_backup(env, "p1.zip")
    j1 = _accept(env, "p1.zip")
    items, total = svc.list_restore_jobs(env.admin, page=1, page_size=1, actor_space_id="default")
    assert total == 1 and items[0]["id"] == j1["id"]
    svc.fail_restore_job(j1["id"], "RESTORE_FAILED", "cleanup")


def test_get_restore_job_permission_paths(env):
    _make_backup(env, "g1.zip")
    job = _accept(env, "g1.zip")
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.get_restore_job(env.admin, "nope", actor_space_id="default")
    assert ei.value.code == "RESTORE_NOT_FOUND"
    # 非管理员且不是申请人 → 403
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.get_restore_job(env.normal, job["id"], actor_space_id="default")
    assert ei.value.status_code == 403
    # 普通用户查询他人作业列表为空
    assert svc.list_restore_jobs(env.normal, actor_space_id="default") == ([], 0)
    svc.fail_restore_job(job["id"], "RESTORE_FAILED", "cleanup")


def test_create_restore_authorization_edge_paths(env):
    soon = svc.utcnow() + timedelta(hours=1)
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.create_restore_authorization(env.admin, expires_at=soon)
    assert ei.value.code == "RESTORE_BAD_REQUEST"
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.create_restore_authorization(env.admin, grantee_user_id=3, expires_at="tomorrow")
    assert ei.value.code == "RESTORE_BAD_REQUEST"
    # 已停用用户（sleeper id=4）
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.create_restore_authorization(env.admin, grantee_user_id=4, expires_at=soon)
    assert ei.value.status_code == 404
    # 传入 db 的路径
    with env.session_factory() as db:
        auth = svc.create_restore_authorization(
            env.admin, grantee_user_id=3, expires_at=soon, db=db
        )
        assert auth["grantee_username"] == "worker"
    # 传入 db，被授权人不存在
    with env.session_factory() as db:
        with pytest.raises(svc.SpaceRestoreError):
            svc.create_restore_authorization(env.admin, grantee_user_id=9999, expires_at=soon, db=db)
    # 通过 username 授权
    auth2 = svc.create_restore_authorization(env.admin, grantee_username="worker", expires_at=soon)
    assert auth2["grantee_user_id"] == 3


# ---------------------------------------------------------------------------
# enter_space / leave_space / _find_or_create_local_admin
# ---------------------------------------------------------------------------


def _make_active_space(env: Env, sid: str, *, with_shadow: int | None = None):
    """构造一个 active 空间目录与库，含指定 id 的影子用户。"""
    from app.core.control_db import control_session
    from app.models.control import Space, SpaceLocalAdmin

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
            Space(
                id=sid, display_name="空间", status="active", is_default=0, storage_key=sid
            )
        )
        if with_shadow is not None:
            db.add(
                SpaceLocalAdmin(
                    space_id=sid,
                    user_id=with_shadow,
                    source_space_id="default",
                    source_user_id=env.admin.id,
                )
            )
        db.commit()
    return root


def test_enter_space_non_default_creates_shadow_admin(env):
    sid = "sp_0123456789abcdef"
    _make_active_space(env, sid)
    result = svc.enter_space(env.admin, sid)
    assert result["space_id"] == sid
    assert result["user"]["username"] == f"local_admin_{env.admin.id}"
    assert result["user"]["role"] == "super_admin"
    # 再次进入复用同一影子账号
    again = svc.enter_space(env.admin, sid)
    assert again["user"]["username"] == result["user"]["username"]
    # 映射已写入控制面
    from app.core.control_db import control_session
    from app.models.control import SpaceLocalAdmin

    with control_session() as db:
        links = db.query(SpaceLocalAdmin).filter_by(space_id=sid).all()
        assert len(links) == 1 and links[0].source_user_id == env.admin.id


def test_enter_space_inactive_and_missing(env):
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.enter_space(env.admin, "sp_ffffffffffffffff")
    assert ei.value.code == "SPACE_NOT_FOUND"
    sid = "sp_0000000000000002"
    from app.core.control_db import control_session
    from app.models.control import Space

    with control_session() as db:
        db.add(Space(id=sid, display_name="q", status="quarantined", is_default=0, storage_key=sid))
        db.commit()
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.enter_space(env.admin, sid)
    assert ei.value.code == "SPACE_NOT_ACTIVE"


def test_find_or_create_local_admin_existing_mapping_paths(env, monkeypatch):
    sid = "sp_0123456789abcdef"
    root = _make_active_space(env, sid)
    from app.core.control_db import control_session
    from app.models.control import SpaceLocalAdmin
    from app.core.space_registry import dispose_space_engine

    # 映射指向已不存在的 user → 409 映射异常
    with control_session() as db:
        db.add(
            SpaceLocalAdmin(
                space_id=sid, user_id=9999, source_space_id="default", source_user_id=env.admin.id
            )
        )
        db.commit()
    dispose_space_engine(sid)
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._find_or_create_local_admin(env.admin, sid)
    assert ei.value.status_code == 409

    # 读取影子用户抛异常 → 409（带 warning）
    with control_session() as db:
        db.query(SpaceLocalAdmin).filter_by(space_id=sid).delete()
        db.add(
            SpaceLocalAdmin(
                space_id=sid, user_id=1, source_space_id="default", source_user_id=env.admin.id
            )
        )
        db.commit()
    monkeypatch.setattr(svc, "space_session", lambda s: (_ for _ in ()).throw(RuntimeError("db")))
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._find_or_create_local_admin(env.admin, sid)
    assert ei.value.status_code == 409


def test_find_or_create_local_admin_username_collision_and_mapping_conflicts(env, monkeypatch):
    sid = "sp_0000000000000003"
    _make_active_space(env, sid)
    # 在空间库里预置同名 local_admin_1 与 local_admin_1_2，验证候选名递增
    db_path = env.spaces_dir / sid / "database" / "rural_revitalization.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO users (username, hashed_password, role, is_active, is_superuser, data_scope) "
        "VALUES ('local_admin_1','x','user',1,0,'org')"
    )
    conn.commit()
    conn.close()
    from app.core.space_registry import dispose_space_engine

    dispose_space_engine(sid)
    target, username, created = svc._find_or_create_local_admin(env.admin, sid)
    assert created is True
    assert username == "local_admin_1_2"

    # 清理映射后再次创建：控制面写入遇到 IntegrityError（已存在）→ 仍成功返回
    from app.core.control_db import control_session
    from app.models.control import SpaceLocalAdmin

    with control_session() as db:
        db.query(SpaceLocalAdmin).filter_by(space_id=sid).delete()
        db.commit()
    # 并发场景：在 create_user 之后、写映射前插入同键行，使 commit 触发 IntegrityError
    orig_commit = None

    def preinsert(self):
        raise IntegrityError("stmt", {}, Exception("dup"))

    with control_session() as db:
        orig_commit = type(db).commit
    import app.core.control_db as cdb

    real_factory = cdb.get_control_session_factory

    # 直接模拟：先插一行相同映射，再走"新建"路径会在 add 时主键冲突
    with control_session() as db:
        db.add(
            SpaceLocalAdmin(
                space_id=sid, user_id=99999, source_space_id="default", source_user_id=env.admin.id
            )
        )
        db.commit()
    # 让 _find_or_create_local_admin 认为映射不存在：清缓存不可能，改用 monkeypatch 查询返回 None
    class _NoLink:
        def filter(self, *a, **k):
            return self

        def first(self):
            return None

    class _FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def query(self, *a, **k):
            return _NoLink()

        def add(self, obj):
            raise IntegrityError("stmt", {}, Exception("dup"))

        def commit(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(svc, "control_session", lambda: _FakeSession())
    target2, username2, created2 = svc._find_or_create_local_admin(env.admin, sid)
    assert created2 is True and username2.startswith("local_admin_1")


def test_find_or_create_local_admin_mapping_generic_error_logged(env, monkeypatch, caplog):
    import logging

    sid = "sp_0000000000000004"
    _make_active_space(env, sid)
    from app.core.control_db import control_session
    from app.models.control import SpaceLocalAdmin

    class _NoLink:
        def filter(self, *a, **k):
            return self

        def first(self):
            return None

    class _BadSession:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def query(self, *a, **k):
            return _NoLink()

        def add(self, obj):
            pass

        def commit(self):
            raise RuntimeError("disk full")

        def close(self):
            pass

    real_control = svc.control_session
    monkeypatch.setattr(svc, "control_session", lambda: _BadSession())
    with caplog.at_level(logging.WARNING, logger=svc.__name__):
        target, username, created = svc._find_or_create_local_admin(env.admin, sid)
    assert created is True
    assert any("写入本地超管映射失败" in r.message for r in caplog.records)
    monkeypatch.setattr(svc, "control_session", real_control)
    # 由于控制面写入失败，实际映射未建立
    with control_session() as db:
        assert db.query(SpaceLocalAdmin).filter_by(space_id=sid).count() == 0


def test_leave_space_non_default_paths(env):
    sid = "sp_0123456789abcdef"
    _make_active_space(env, sid)
    # 无映射的普通用户离开 → SPACE_LEAVE_NOT_LINKED
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.leave_space(env.normal, actor_space_id=sid)
    assert ei.value.code == "SPACE_LEAVE_NOT_LINKED"
    # 未知空间 → SPACE_NOT_FOUND
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.leave_space(env.admin, actor_space_id="sp_ffffffffffffffff")
    assert ei.value.code == "SPACE_NOT_FOUND"
    # 映射存在但源用户已停用/不存在 → SPACE_LEAVE_NOT_LINKED
    from app.core.control_db import control_session
    from app.models.control import SpaceLocalAdmin

    with control_session() as db:
        db.add(
            SpaceLocalAdmin(
                space_id=sid, user_id=1, source_space_id="default", source_user_id=4  # sleeper 已停用
            )
        )
        db.commit()
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.leave_space(SimpleNamespace(id=1, username="x"), actor_space_id=sid)
    assert ei.value.code == "SPACE_LEAVE_NOT_LINKED"
    # 正常路径：源用户 active
    with control_session() as db:
        db.query(SpaceLocalAdmin).filter_by(space_id=sid).delete()
        db.add(
            SpaceLocalAdmin(
                space_id=sid, user_id=1, source_space_id="default", source_user_id=env.admin.id
            )
        )
        db.commit()
    left = svc.leave_space(SimpleNamespace(id=1, username="local_admin_1"), actor_space_id=sid)
    assert left["space_id"] == "default" and left["user"]["id"] == env.admin.id


def test_leave_space_default_space_resigns(env):
    out = svc.leave_space(env.admin, actor_space_id="default")
    assert out["space_id"] == "default" and out["user"]["id"] == env.admin.id


# ---------------------------------------------------------------------------
# 复核流程
# ---------------------------------------------------------------------------


def test_review_edges(env, monkeypatch):
    sid = "sp_0123456789abcdef"
    _make_active_space(env, sid)
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.list_space_reviews(env.admin, "sp_ffffffffffffffff")
    assert ei.value.code == "SPACE_NOT_FOUND"
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.review_restored_superadmin(env.admin, "sp_ffffffffffffffff", 1, "approve")
    assert ei.value.code == "SPACE_NOT_FOUND"
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.review_restored_superadmin(env.admin, sid, 1, "approve")
    assert ei.value.code == "RESTORE_REVIEW_NOT_FOUND"

    # 非 active 空间
    from app.core.control_db import control_session
    from app.models.control import RestoredSuperadminReview, Space

    with control_session() as db:
        db.add(RestoredSuperadminReview(space_id=sid, user_id=1, username="rootadmin"))
        db.add(RestoredSuperadminReview(space_id=sid, user_id=2, username="rootadmin2"))
        row = db.get(Space, sid)
        row.status = "quarantined"
        db.commit()
    from app.core.space_registry import invalidate_space_cache as _inv

    _inv()
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.review_restored_superadmin(env.admin, sid, 1, "approve")
    assert ei.value.code == "SPACE_NOT_ACTIVE"
    _inv()

    # 空间 active，但空间库里没有该用户 → RESTORE_REVIEW_NOT_FOUND
    with control_session() as db:
        row = db.get(Space, sid)
        row.status = "active"
        db.commit()
    from app.core.space_registry import invalidate_space_cache

    invalidate_space_cache()
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.review_restored_superadmin(env.admin, sid, 99999, "approve")
    assert ei.value.code == "RESTORE_REVIEW_NOT_FOUND"

    # 复核行在第一次读取后被并发删除（第二次查询 None）
    with control_session() as db:
        review = db.query(RestoredSuperadminReview).filter_by(space_id=sid, user_id=1).one()
        assert review is not None

    real_control_session = svc.control_session
    state = {"n": 0}

    from contextlib import contextmanager

    @contextmanager
    def flaky_session():
        state["n"] += 1
        if state["n"] == 2:
            # 第二次打开控制面：删掉复核行后返回
            with real_control_session() as db:
                db.query(RestoredSuperadminReview).filter_by(space_id=sid, user_id=1).delete()
                db.commit()
                yield db
        else:
            with real_control_session() as db:
                yield db

    monkeypatch.setattr(svc, "control_session", flaky_session)
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.review_restored_superadmin(env.admin, sid, 1, "approve")
    assert ei.value.code == "RESTORE_REVIEW_NOT_FOUND"
    monkeypatch.setattr(svc, "control_session", real_control_session)

    # 第二次读取时状态已被改为非 pending → 409
    with control_session() as db:
        review = db.query(RestoredSuperadminReview).filter_by(space_id=sid, user_id=2).one()
        assert review is not None
    state2 = {"n": 0}

    @contextmanager
    def flaky_session2():
        state2["n"] += 1
        if state2["n"] == 2:
            with real_control_session() as db:
                db.query(RestoredSuperadminReview).filter_by(space_id=sid, user_id=2).update(
                    {"status": "approved"}
                )
                db.commit()
                yield db
        else:
            with real_control_session() as db:
                yield db

    monkeypatch.setattr(svc, "control_session", flaky_session2)
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.review_restored_superadmin(env.admin, sid, 2, "deactivate")
    assert ei.value.code == "RESTORE_REVIEW_INVALID"
