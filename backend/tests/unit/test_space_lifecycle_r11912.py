"""v1.19.12 多数据空间：生命周期/启动对账（app.core.space_lifecycle）分支补测。"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core import space_lifecycle as lc
from app.core import space_registry as reg
from app.core.config import settings


def _head() -> str:
    from alembic.script import ScriptDirectory

    backend = Path(__file__).resolve().parents[2]
    return ScriptDirectory(str(backend / "alembic")).get_heads()[0]


HEAD = _head()


def _make_space_db(path: Path, revision: str | None = HEAD) -> None:
    """revision=None 表示存在 alembic_version 表但无记录；revision="" 表示表都不建。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        if revision != "":
            conn.execute("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL)")
            conn.execute("DELETE FROM alembic_version")
            if revision is not None:
                conn.execute("INSERT INTO alembic_version VALUES (?)", (revision,))
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def env(tmp_path, monkeypatch):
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


def _register(space_id: str, status: str = "active"):
    return reg.register_space(space_id, "空间", status=status)


# ---------------------------------------------------------------------------
# pure helpers
# ---------------------------------------------------------------------------


def test_head_revision_requires_single_head(monkeypatch):
    assert isinstance(lc._head_revision(), str) and lc._head_revision()
    from alembic.script import ScriptDirectory

    monkeypatch.setattr(ScriptDirectory, "get_heads", lambda self: ["a", "b"])
    with pytest.raises(lc.SpaceLifecycleError) as ei:
        lc._head_revision()
    assert "恰好有一个 head" in str(ei.value)
    monkeypatch.setattr(ScriptDirectory, "get_heads", lambda self: [])
    with pytest.raises(lc.SpaceLifecycleError):
        lc._head_revision()


def test_database_revision_variants(env):
    db = env / "rev.sqlite"
    _make_space_db(db)
    assert lc._database_revision(db) == HEAD
    _make_space_db(db, revision=None)
    assert lc._database_revision(db) is None
    # 表不存在：sqlite3.OperationalError 传播由调用方兜底
    empty = env / "empty.sqlite"
    sqlite3.connect(empty).close()
    with pytest.raises(sqlite3.OperationalError):
        lc._database_revision(empty)


def test_message_for_paths(monkeypatch):
    from app.services import space_restore_service as svc

    assert lc._message_for("RESTORE_INTERRUPTED", "dft") == svc.ERROR_MESSAGES["RESTORE_INTERRUPTED"]
    assert lc._message_for("NOT_A_REAL_CODE", "dft") == "dft"

    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "app.services.space_restore_service":
            raise ImportError("boom")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    assert lc._message_for("RESTORE_INTERRUPTED", "dft") == "dft"


# ---------------------------------------------------------------------------
# quarantine_space / start_space
# ---------------------------------------------------------------------------


def test_quarantine_space_default_is_noop(env):
    lc.quarantine_space("default")
    assert reg.get_space("default").status == "active"


def test_quarantine_space_sets_status_and_swallows_errors(env, monkeypatch, caplog):
    _register("sp_0123456789abcdef")
    lc.quarantine_space("sp_0123456789abcdef", "because")
    assert reg.get_space("sp_0123456789abcdef").status == "quarantined"

    def boom(space_id, status):
        raise RuntimeError("no")

    monkeypatch.setattr(lc, "set_space_status", boom)
    with caplog.at_level(logging.ERROR, logger=lc.__name__):
        lc.quarantine_space("sp_0000000000000002", "x")
    assert any("隔离数据空间失败" in r.message for r in caplog.records)


def test_start_space_default_returns_true(env):
    assert lc.start_space("default") is True


def test_start_space_unavailable_states_raise(env):
    with pytest.raises(reg.SpaceUnavailableError):
        lc.start_space("sp_0123456789abcdef")
    _register("sp_0123456789abcdef", status="quarantined")
    with pytest.raises(reg.SpaceUnavailableError):
        lc.start_space("sp_0123456789abcdef")
    # activating 仅在 allow_activating=True 时允许
    _register("sp_0000000000000002", status="activating")
    with pytest.raises(reg.SpaceUnavailableError):
        lc.start_space("sp_0000000000000002")


def test_start_space_happy_and_activating(env):
    _register("sp_0123456789abcdef")
    paths = env / "spaces" / "sp_0123456789abcdef" / "database" / "rural_revitalization.db"
    _make_space_db(paths)
    assert lc.start_space("sp_0123456789abcdef") is True
    assert "sp_0123456789abcdef" in reg._engines
    reg.dispose_space_engine("sp_0123456789abcdef")

    _register("sp_0000000000000002", status="activating")
    paths2 = env / "spaces" / "sp_0000000000000002" / "database" / "rural_revitalization.db"
    _make_space_db(paths2)
    assert lc.start_space("sp_0000000000000002", allow_activating=True) is True
    reg.dispose_space_engine("sp_0000000000000002")


def test_start_space_missing_db_or_wrong_revision_quarantines(env):
    _register("sp_0123456789abcdef")
    assert lc.start_space("sp_0123456789abcdef") is False
    assert reg.get_space("sp_0123456789abcdef").status == "quarantined"

    _register("sp_0000000000000002")
    paths = env / "spaces" / "sp_0000000000000002" / "database" / "rural_revitalization.db"
    _make_space_db(paths, revision="old_rev")
    assert lc.start_space("sp_0000000000000002") is False
    assert reg.get_space("sp_0000000000000002").status == "quarantined"


def test_start_space_general_exception_quarantines(env, monkeypatch):
    _register("sp_0123456789abcdef")
    paths = env / "spaces" / "sp_0123456789abcdef" / "database" / "rural_revitalization.db"
    _make_space_db(paths)

    def boom(*a, **k):
        raise OSError("disk")

    monkeypatch.setattr(lc, "get_space_engine", boom)
    assert lc.start_space("sp_0123456789abcdef") is False
    assert reg.get_space("sp_0123456789abcdef").status == "quarantined"


def test_start_active_spaces_and_stop_all(env, monkeypatch):
    _register("sp_0123456789abcdef", status="active")
    _register("sp_0000000000000002", status="quarantined")
    _register("sp_0000000000000004", status="activating")
    started: list[str] = []
    monkeypatch.setattr(lc, "start_space", lambda sid: started.append(sid) or True)
    monkeypatch.setattr(lc, "list_spaces", lambda active_only=False: [
        SimpleNamespace(id=None),
        SimpleNamespace(id="default"),
        SimpleNamespace(id="sp_0123456789abcdef"),
    ])
    lc.start_active_spaces()
    assert started == ["sp_0123456789abcdef"]

    disposed: list[str] = []
    monkeypatch.setattr(lc, "dispose_space_engine", lambda sid: disposed.append(sid))
    lc.stop_all_spaces()
    assert disposed == ["sp_0123456789abcdef"]


# ---------------------------------------------------------------------------
# directory quarantine
# ---------------------------------------------------------------------------


def test_quarantine_space_directory_paths(env, caplog):
    # 目标不存在 → 直接返回
    lc.quarantine_space_directory("job-none", "sp_0123456789abcdef")
    assert not (env / "spaces" / ".quarantine").exists()

    target = env / "spaces" / "sp_0123456789abcdef"
    (target / "sub").mkdir(parents=True)
    (target / "sub" / "a.txt").write_text("x", encoding="utf-8")
    # 预置同名隔离目标，验证 rmtree 后替换
    old_q = env / "spaces" / ".quarantine" / "job1" / "sp_0123456789abcdef"
    old_q.mkdir(parents=True)
    (old_q / "old.txt").write_text("old", encoding="utf-8")
    lc.quarantine_space_directory("job1", "sp_0123456789abcdef")
    assert not target.exists()
    q = env / "spaces" / ".quarantine" / "job1" / "sp_0123456789abcdef"
    assert (q / "sub" / "a.txt").is_file()
    assert not (q / "old.txt").exists()

    # 异常路径只记日志不抛
    with caplog.at_level(logging.ERROR, logger=lc.__name__):
        lc.quarantine_space_directory("job2", "bad id")
    assert any("隔离未激活空间目录失败" in r.message for r in caplog.records)


def test_quarantine_staging_directory_paths(env, monkeypatch, caplog):
    lc.quarantine_staging_directory("no-such-job")
    assert not (env / "spaces" / ".quarantine" / "no-such-job").exists()

    stage = env / "spaces" / ".staging" / "job1"
    stage.mkdir(parents=True)
    (stage / "f.txt").write_text("x", encoding="utf-8")
    old = env / "spaces" / ".quarantine" / "job1" / "staging"
    old.mkdir(parents=True)
    (old / "old.txt").write_text("old", encoding="utf-8")
    lc.quarantine_staging_directory("job1")
    assert not stage.exists()
    dest = env / "spaces" / ".quarantine" / "job1" / "staging"
    assert (dest / "f.txt").is_file() and not (dest / "old.txt").exists()

    # os.replace 失败 → rmtree 兜底
    stage2 = env / "spaces" / ".staging" / "job2"
    stage2.mkdir(parents=True)
    (stage2 / "g.txt").write_text("y", encoding="utf-8")
    monkeypatch.setattr(lc.os, "replace", lambda a, b: (_ for _ in ()).throw(OSError("cross-device")))
    lc.quarantine_staging_directory("job2")
    assert not stage2.exists()
    monkeypatch.undo()

    # 外层异常只警告
    monkeypatch.setattr(lc.Path, "expanduser", lambda self: (_ for _ in ()).throw(RuntimeError("bad")))
    with caplog.at_level(logging.WARNING, logger=lc.__name__):
        lc.quarantine_staging_directory("job3")
    assert any("隔离恢复暂存目录失败" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# reconcile helpers
# ---------------------------------------------------------------------------


def _add_job(job_id: str, *, status: str, space_id: str | None = None, started_at=None):
    from app.core.control_db import control_session
    from app.models.control import RestoreJob

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with control_session() as db:
        db.add(
            RestoreJob(
                id=job_id,
                target_space_id=space_id,
                display_name="恢复空间",
                backup_filename="b.zip",
                status=status,
                requested_by_user_id=1,
                requested_by_username="rootadmin",
                started_at=started_at,
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()
    return job_id


def test_fail_interrupted_jobs(env):
    from app.core.control_db import control_session
    from app.models.control import ControlAuditLog, RestoreJob

    _add_job("job-pending", status="pending", space_id="sp_0000000000000001")
    _add_job("job-staging", status="staging", space_id="sp_0000000000000002")
    _add_job("job-validating", status="validating", space_id="sp_0000000000000003")
    _add_job("job-snapshotting", status="snapshotting", space_id="sp_0000000000000004")
    _add_job("job-done", status="completed", space_id="sp_0000000000000005")
    now_marker = datetime(2026, 1, 2, 3, 4, 5)
    _add_job("job-started", status="pending", space_id="sp_0000000000000006", started_at=now_marker)

    stage = env / "spaces" / ".staging" / "job-pending"
    stage.mkdir(parents=True)
    (stage / "x").write_text("1", encoding="utf-8")

    count, ids = lc._fail_interrupted_jobs()
    assert count == 5 and set(ids) == {
        "job-pending", "job-staging", "job-validating", "job-snapshotting", "job-started",
    }
    assert not stage.exists()
    assert (env / "spaces" / ".quarantine" / "job-pending" / "staging" / "x").is_file()
    with control_session() as db:
        for jid in ids:
            row = db.get(RestoreJob, jid)
            assert row.status == "failed" and row.error_code == "RESTORE_INTERRUPTED"
            assert row.finished_at is not None and row.error_message
        started = db.get(RestoreJob, "job-started")
        assert started.started_at == now_marker  # 已有 started_at 不覆盖
        pending = db.get(RestoreJob, "job-pending")
        assert pending.started_at is not None
        assert db.get(RestoreJob, "job-done").status == "completed"
        audits = db.query(ControlAuditLog).filter_by(action="space_restore_failed").all()
        assert len(audits) == 5

    # 没有中断作业时不写库、返回 0
    assert lc._fail_interrupted_jobs() == (0, [])


def test_collect_activating_jobs(env):
    from app.core.control_db import control_session

    _add_job("job-act", status="activating", space_id="sp_0123456789abcdef")
    _add_job("job-other", status="pending", space_id="sp_0000000000000002")
    _register("sp_0123456789abcdef", status="activating")
    _register("sp_0000000000000003", status="active")
    jobs, spaces = lc._collect_activating_jobs()
    assert [j.id for j in jobs] == ["job-act"]
    assert [s.id for s in spaces] == ["sp_0123456789abcdef"]
    # 已 expunge，可在会话外读取属性
    assert jobs[0].target_space_id == "sp_0123456789abcdef"
    with control_session() as db:
        from app.models.control import Space

        assert db.get(Space, "sp_0123456789abcdef") is not None


def test_complete_reconciled_with_and_without_job(env):
    from app.core.control_db import control_session
    from app.models.control import ControlAuditLog, RestoreJob, Space

    _register("sp_0123456789abcdef", status="activating")
    _add_job("job-c", status="activating", space_id="sp_0123456789abcdef")
    with control_session() as db:
        job = db.get(RestoreJob, "job-c")
        db.expunge(job)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    lc._complete_reconciled(job, "sp_0123456789abcdef", now)
    with control_session() as db:
        assert db.get(Space, "sp_0123456789abcdef").status == "active"
        row = db.get(RestoreJob, "job-c")
        assert row.status == "completed" and row.error_code is None and row.error_message is None
        assert row.finished_at == now
        audit = (
            db.query(ControlAuditLog).filter_by(action="space_restore_completed").one()
        )
        assert audit.target_id == "job-c" and '"reconciled": true' in audit.detail
        assert audit.actor_username == "rootadmin"

    # 无 job、无空间行：仍写审计且不抛
    lc._complete_reconciled(None, "sp_0000000000000009", now)
    with control_session() as db:
        last = (
            db.query(ControlAuditLog)
            .filter_by(action="space_restore_completed")
            .order_by(ControlAuditLog.id.desc())
            .first()
        )
        assert last.target_id is None and last.actor_user_id is None


def test_rollback_reconciled_full_cleanup(env, caplog):
    from app.core.control_db import control_session
    from app.models.control import (
        ControlAuditLog,
        RestoredSuperadminReview,
        RestoreJob,
        Space,
        SpaceLocalAdmin,
        SpacePiiKey,
    )

    sid = "sp_0123456789abcdef"
    _register(sid, status="activating")
    _add_job("job-r", status="activating", space_id=sid)
    target = env / "spaces" / sid
    (target / "database").mkdir(parents=True)
    with control_session() as db:
        db.add(SpaceLocalAdmin(space_id=sid, user_id=1, source_space_id="default", source_user_id=1))
        db.add(RestoredSuperadminReview(space_id=sid, user_id=1, username="rootadmin"))
        db.add(SpacePiiKey(space_id=sid, key_fingerprint="fp", key_file_relpath="keys/pii.key"))
        db.commit()
        job = db.get(RestoreJob, "job-r")
        db.expunge(job)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    lc._rollback_reconciled(job, sid, "RESTORE_SPACE_START_FAILED", now)

    assert not target.exists()
    assert (env / "spaces" / ".quarantine" / "job-r" / sid).is_dir()
    with control_session() as db:
        assert db.get(Space, sid) is None
        assert db.query(SpaceLocalAdmin).filter_by(space_id=sid).count() == 0
        assert db.query(RestoredSuperadminReview).filter_by(space_id=sid).count() == 0
        assert db.get(SpacePiiKey, sid) is None
        row = db.get(RestoreJob, "job-r")
        assert row.status == "failed" and row.error_code == "RESTORE_SPACE_START_FAILED"
        assert row.error_message == lc._message_for("RESTORE_SPACE_START_FAILED", "x")
        audit = db.query(ControlAuditLog).filter_by(action="space_restore_rolled_back").one()
        assert audit.target_id == "job-r" and "RESTORE_SPACE_START_FAILED" in audit.detail

    # job 为 None：使用 fallback job_id 命名隔离目录，仍清理空间
    sid2 = "sp_0000000000000002"
    _register(sid2, status="activating")
    lc._rollback_reconciled(None, sid2, "RESTORE_INTERRUPTED", now)
    with control_session() as db:
        assert db.get(Space, sid2) is None
    assert not (env / "spaces" / sid2).exists()

    # dispose 抛异常 / 控制面写库异常：只记录不向上抛
    monkeypatch_dispose = lambda sid: (_ for _ in ()).throw(RuntimeError("dispose"))  # noqa: E731
    import app.core.space_lifecycle as mod

    orig_dispose = mod.dispose_space_engine
    mod.dispose_space_engine = monkeypatch_dispose
    try:
        sid3 = "sp_0000000000000003"
        _register(sid3, status="activating")
        with caplog.at_level(logging.WARNING, logger=lc.__name__):
            lc._rollback_reconciled(None, sid3, "RESTORE_INTERRUPTED", now)
        assert any("释放对账失败空间引擎异常" in r.message for r in caplog.records)
    finally:
        mod.dispose_space_engine = orig_dispose


def test_rollback_reconciled_swallows_control_db_failure(env, monkeypatch, caplog):
    from contextlib import contextmanager

    @contextmanager
    def broken_session():
        raise RuntimeError("control db down")
        yield  # pragma: no cover

    monkeypatch.setattr(lc, "control_session", broken_session)
    with caplog.at_level(logging.ERROR, logger=lc.__name__):
        lc._rollback_reconciled(None, "sp_0000000000000009", "RESTORE_INTERRUPTED", datetime.now(timezone.utc).replace(tzinfo=None))
    assert any("对账补偿恢复空间失败" in r.message for r in caplog.records)


def test_reconcile_activating_complete_path(env):
    sid = "sp_0123456789abcdef"
    _register(sid, status="activating")
    _add_job("job-ok", status="activating", space_id=sid)
    db_path = env / "spaces" / sid / "database" / "rural_revitalization.db"
    _make_space_db(db_path)
    completed, rolled_back = lc._reconcile_activating()
    assert (completed, rolled_back) == (1, 0)
    assert reg.get_space(sid).status == "active"
    from app.core.control_db import control_session
    from app.models.control import RestoreJob

    with control_session() as db:
        assert db.get(RestoreJob, "job-ok").status == "completed"
    reg.dispose_space_engine(sid)


def test_reconcile_activating_rollback_variants(env):
    from app.core.control_db import control_session
    from app.models.control import RestoreJob, Space

    # 1) 有空间行 + 有库文件，但 start_space 失败（版本不符会被隔离并返回 False）
    sid1 = "sp_0000000000000001"
    _register(sid1, status="activating")
    _add_job("job-1", status="activating", space_id=sid1)
    _make_space_db(env / "spaces" / sid1 / "database" / "rural_revitalization.db", revision="old")

    # 2) 有空间行但库文件缺失 → RESTORE_INTERRUPTED
    sid2 = "sp_0000000000000002"
    _register(sid2, status="activating")
    _add_job("job-2", status="activating", space_id=sid2)

    # 3) 只有空间行（无作业）、库缺失但目录存在 → rollback 用 reconcile-<sid> 命名隔离目录
    sid3 = "sp_0000000000000003"
    _register(sid3, status="activating")
    (env / "spaces" / sid3 / "database").mkdir(parents=True)

    # 4) 只有作业指向的 activating 空间但空间行缺失（已删除）→ RESTORE_INTERRUPTED
    sid4 = "sp_0000000000000004"
    _add_job("job-4", status="activating", space_id=sid4)

    completed, rolled_back = lc._reconcile_activating()
    assert (completed, rolled_back) == (0, 4)
    with control_session() as db:
        for sid in (sid1, sid2, sid3):
            assert db.get(Space, sid) is None
        j1 = db.get(RestoreJob, "job-1")
        assert j1.status == "failed" and j1.error_code == "RESTORE_SPACE_START_FAILED"
        j2 = db.get(RestoreJob, "job-2")
        assert j2.status == "failed" and j2.error_code == "RESTORE_INTERRUPTED"
        j4 = db.get(RestoreJob, "job-4")
        assert j4.status == "failed" and j4.error_code == "RESTORE_INTERRUPTED"
    assert (env / "spaces" / ".quarantine" / "reconcile-sp_0000000000000003").exists()


def test_reconcile_activating_handles_paths_and_start_exceptions(env, monkeypatch):
    sid = "sp_0123456789abcdef"
    _register(sid, status="activating")
    _add_job("job-x", status="activating", space_id=sid)

    calls = {"start": 0}

    def boom_paths(space_id):
        raise RuntimeError("bad paths")

    monkeypatch.setattr(lc, "get_space_paths", boom_paths)
    completed, rolled_back = lc._reconcile_activating()
    assert (completed, rolled_back) == (0, 1)

    # 库存在，但 start_space 抛异常 → ready & space_row != None → RESTORE_SPACE_START_FAILED
    from app.core.control_db import control_session
    from app.models.control import RestoreJob, Space

    sid2 = "sp_0000000000000002"
    _register(sid2, status="activating")
    _add_job("job-y", status="activating", space_id=sid2)
    db_path = env / "spaces" / sid2 / "database" / "rural_revitalization.db"
    _make_space_db(db_path)

    from app.utils.paths import get_space_paths as real_paths

    monkeypatch.setattr(lc, "get_space_paths", lambda space_id: real_paths(space_id))

    def start_boom(space_id, allow_activating=False):
        calls["start"] += 1
        raise RuntimeError("engine failed")

    monkeypatch.setattr(lc, "start_space", start_boom)
    completed, rolled_back = lc._reconcile_activating()
    assert (completed, rolled_back) == (0, 1)
    assert calls["start"] == 1
    with control_session() as db:
        row = db.get(RestoreJob, "job-y")
        assert row.error_code == "RESTORE_SPACE_START_FAILED"
        assert db.get(Space, sid2) is None


def test_reconcile_activating_job_without_target_and_ready_without_space_row(env):
    """覆盖两个剩余分支：作业 target_space_id 为空；库文件就绪但空间行缺失。"""
    from app.core.control_db import control_session
    from app.models.control import RestoreJob, Space

    # 1) activating 作业没有 target_space_id（不加入 handled）
    _add_job("job-no-target", status="activating", space_id=None)

    # 2) 作业指向的 space_id 无空间行，但数据库文件存在 → ready=True 且 space_row=None
    sid = "sp_0000000000000005"
    _add_job("job-ready-no-row", status="activating", space_id=sid)
    _make_space_db(env / "spaces" / sid / "database" / "rural_revitalization.db")

    completed, rolled_back = lc._reconcile_activating()
    assert (completed, rolled_back) == (0, 1)
    with control_session() as db:
        assert db.get(Space, sid) is None
        row = db.get(RestoreJob, "job-ready-no-row")
        assert row.status == "failed" and row.error_code == "RESTORE_INTERRUPTED"
        # 没有 target 的作业保持原状，由中断阶段对账负责
        assert db.get(RestoreJob, "job-no-target").status == "activating"


def test_space_is_healthy_variants(env, monkeypatch):
    sid = "sp_0123456789abcdef"
    db_path = env / "spaces" / sid / "database" / "rural_revitalization.db"
    assert lc._space_is_healthy(sid) is False
    _make_space_db(db_path, revision="old")
    assert lc._space_is_healthy(sid) is False
    _make_space_db(db_path, revision=HEAD)
    assert lc._space_is_healthy(sid) is True
    monkeypatch.setattr(lc, "get_space_paths", lambda _sid: (_ for _ in ()).throw(RuntimeError("io")))
    assert lc._space_is_healthy(sid) is False


def test_quarantine_unhealthy_active_spaces(env, caplog):
    from app.core.control_db import control_session
    from app.models.control import ControlAuditLog, Space

    good = "sp_0000000000000001"
    bad = "sp_0000000000000002"
    _register(good, status="active")
    _register(bad, status="active")
    _make_space_db(env / "spaces" / good / "database" / "rural_revitalization.db")
    # bad 无数据库
    assert lc._quarantine_unhealthy_active_spaces() == 1
    assert reg.get_space(good).status == "active"
    assert reg.get_space(bad).status == "quarantined"
    with control_session() as db:
        audits = db.query(ControlAuditLog).filter_by(action="space_quarantined").all()
        assert len(audits) == 1 and audits[0].target_id == bad
        assert db.get(Space, bad).status == "quarantined"

    # 再次运行：已隔离的空间不重复处理
    assert lc._quarantine_unhealthy_active_spaces() == 0


def test_quarantine_unhealthy_active_spaces_audit_failure_is_logged(env, monkeypatch, caplog):
    _register("sp_0000000000000002", status="active")
    real_session = lc.control_session

    calls = {"n": 0}

    def flaky_session():
        calls["n"] += 1
        if calls["n"] == 1:
            return real_session()
        raise RuntimeError("audit db down")

    # quarantine_space 内部会调用 set_space_status -> 走 reg 的 control_session；
    # 只在第二次起拦截 lc.control_session（写审计）
    import contextlib

    @contextlib.contextmanager
    def only_first():
        if calls["n"] == 0:
            calls["n"] += 1
            with real_session() as db:
                yield db
        else:
            raise RuntimeError("audit db down")
            yield  # pragma: no cover

    monkeypatch.setattr(lc, "control_session", only_first)
    with caplog.at_level(logging.ERROR, logger=lc.__name__):
        assert lc._quarantine_unhealthy_active_spaces() == 1
    assert any("写入空间隔离审计失败" in r.message for r in caplog.records)


def test_release_stale_restore_lock_variants(env):
    from app.core.control_db import control_session
    from app.models.control import RestoreLock

    # 无锁行
    assert lc._release_stale_restore_lock() is False

    with control_session() as db:
        db.add(RestoreLock(lock_name="restore", holder_job_id=None))
        db.commit()
    assert lc._release_stale_restore_lock() is False

    # 持有者作业已完成（非活跃）→ 释放
    _add_job("job-done", status="completed", space_id="sp_0000000000000001")
    with control_session() as db:
        lock = db.get(RestoreLock, "restore")
        lock.holder_job_id = "job-done"
        lock.acquired_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.commit()
    assert lc._release_stale_restore_lock() is True
    with control_session() as db:
        lock = db.get(RestoreLock, "restore")
        assert lock.holder_job_id is None and lock.acquired_at is None

    # 持有者作业仍在活跃状态 → 不释放
    _add_job("job-active", status="snapshotting", space_id="sp_0000000000000002")
    with control_session() as db:
        lock = db.get(RestoreLock, "restore")
        lock.holder_job_id = "job-active"
        db.commit()
    assert lc._release_stale_restore_lock() is False

    # 持有者作业行已不存在 → 视为陈旧锁释放
    with control_session() as db:
        lock = db.get(RestoreLock, "restore")
        lock.holder_job_id = "job-missing"
        db.commit()
    assert lc._release_stale_restore_lock() is True


def test_release_stale_restore_lock_import_fallback(env, monkeypatch):
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "app.services.space_restore_service":
            raise ImportError("gone")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    from app.core.control_db import control_session
    from app.models.control import RestoreLock

    with control_session() as db:
        db.add(RestoreLock(lock_name="restore", holder_job_id="job-x"))
        db.commit()
    # 作业行不存在 → 用内置 ACTIVE_JOB_STATUSES 判定后释放
    assert lc._release_stale_restore_lock() is True
    assert lc._release_stale_restore_lock() is False


def test_reconcile_space_lifecycle_happy_and_error_isolation(env, monkeypatch, caplog):
    sid = "sp_0123456789abcdef"
    _register(sid, status="active")
    _make_space_db(env / "spaces" / sid / "database" / "rural_revitalization.db")
    _add_job("job-stuck", status="pending", space_id="sp_0000000000000002")
    from app.core.control_db import control_session
    from app.models.control import RestoreLock

    with control_session() as db:
        db.add(RestoreLock(lock_name="restore", holder_job_id="job-stuck"))
        db.commit()

    stats = lc.reconcile_space_lifecycle()
    assert stats == {
        "failed_jobs": 1,
        "completed_jobs": 0,
        "rolled_back_jobs": 0,
        "quarantined_spaces": 0,
        "released_locks": 1,
    }

    # 每个子步骤异常都被吞掉并独立记录日志
    for name in (
        "_fail_interrupted_jobs",
        "_reconcile_activating",
        "_quarantine_unhealthy_active_spaces",
        "_release_stale_restore_lock",
    ):
        monkeypatch.setattr(lc, name, lambda: (_ for _ in ()).throw(RuntimeError(name)))
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger=lc.__name__):
        stats = lc.reconcile_space_lifecycle()
    assert stats == {
        "failed_jobs": 0,
        "completed_jobs": 0,
        "rolled_back_jobs": 0,
        "quarantined_spaces": 0,
        "released_locks": 0,
    }
    messages = " | ".join(r.message for r in caplog.records)
    assert "中断阶段" in messages and "激活阶段" in messages
    assert "健康检查失败" in messages and "恢复锁启动对账失败" in messages
