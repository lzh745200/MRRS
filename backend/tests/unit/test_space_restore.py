"""Recovery-as-new-space (v1.19.12) service and API tests."""

from __future__ import annotations

import importlib
import json
import pkgutil
import shutil
import sqlite3
import stat
import zipfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

import app.models
from app.services import space_restore_service as svc
from app.core import space_registry
from app.core.config import settings
from app.core.control_db import control_session, init_control_db, reset_control_db
from app.core.pii_crypto import _fingerprint_of
from app.core.space_context import current_space
from app.models.base import Base
from app.models.control import (
    ControlAuditLog,
    RestoreAuthorization,
    RestoreJob,
    RestoreLock,
    RestoredSuperadminReview,
    Space,
    SpaceLocalAdmin,
    SpacePiiKey,
)
from app.models.user import User
from app.utils.paths import SpacePaths, get_space_paths as real_get_space_paths

for _m in pkgutil.iter_modules(app.models.__path__):
    try:
        importlib.import_module(f"app.models.{_m.name}")
    except Exception:  # pragma: no cover - optional model modules
        pass

SECRET = "unit-test-pii-secret-0123456789abcdef"


def _head() -> str:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    backend = Path(__file__).resolve().parents[2]
    cfg = Config(str(backend / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend / "alembic"))
    return ScriptDirectory.from_config(cfg).get_heads()[0]


HEAD = _head()


class Env(SimpleNamespace):
    pass


@pytest.fixture
def env(tmp_path, monkeypatch):
    default_root = tmp_path / "default_root"
    backups = default_root / "backups"
    backups.mkdir(parents=True)
    default_db = default_root / "rural.db"
    engine = create_engine(
        f"sqlite:///{default_db.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    with Session() as db:
        db.add_all(
            [
                User(
                    id=1, username="rootadmin", hashed_password="x", role="super_admin",
                    is_active=True, is_superuser=True, data_scope="all",
                ),
                User(
                    id=2, username="rootadmin2", hashed_password="x", role="super_admin",
                    is_active=True, is_superuser=False, data_scope="all",
                ),
                User(
                    id=3, username="worker", hashed_password="x", role="user",
                    is_active=True, is_superuser=False, data_scope="org",
                ),
                User(
                    id=4, username="sleeper", hashed_password="x", role="super_admin",
                    is_active=False, is_superuser=False, data_scope="all",
                ),
            ]
        )
        db.commit()

    spaces_dir = tmp_path / "spaces"
    spaces_dir.mkdir()
    monkeypatch.setattr(settings, "SPACES_DIR", str(spaces_dir))
    monkeypatch.setattr(
        settings, "CONTROL_DATABASE_URL", f"sqlite:///{(tmp_path / 'control' / 'control.db').as_posix()}"
    )
    monkeypatch.setattr(settings, "AUTHORIZE_MODE", "off")
    reset_control_db()
    init_control_db()

    def fake_paths(space_id: str = "default"):
        if space_id == "default":
            return SpacePaths(
                space_id="default",
                root=default_root,
                database=default_db,
                uploads=default_root / "uploads",
                exports=default_root / "exports",
                cache=default_root / "cache",
                backups=backups,
                pii_key=default_root / "keys" / "pii.key",
            )
        return real_get_space_paths(space_id)

    monkeypatch.setattr(svc, "get_space_paths", fake_paths)
    orig_space_session = space_registry.space_session

    @contextmanager
    def fake_space_session(space_id=None):
        if space_id in (None, "default"):
            db = Session()
            try:
                yield db
            finally:
                db.close()
        else:
            with orig_space_session(space_id) as db:
                yield db

    monkeypatch.setattr(svc, "space_session", fake_space_session)
    monkeypatch.setattr(svc, "_audit_space_event", lambda *a, **k: None)
    svc._PENDING_OPTIONS.clear()

    with Session() as db:
        users = {
            u.username: SimpleNamespace(**{c.name: getattr(u, c.name) for c in User.__table__.columns})
            for u in db.query(User).all()
        }

    created_spaces: list[str] = []
    yield Env(
        tmp_path=tmp_path,
        default_db=default_db,
        backups=backups,
        spaces_dir=spaces_dir,
        admin=users["rootadmin"],
        admin2=users["rootadmin2"],
        normal=users["worker"],
        session_factory=Session,
        created_spaces=created_spaces,
    )
    reset_control_db()
    space_registry.invalidate_space_cache()
    for sid in list(space_registry._cache if hasattr(space_registry, "_cache") else []):
        try:
            space_registry.dispose_space_engine(sid)
        except Exception:
            pass
    engine.dispose()
    svc._PENDING_OPTIONS.clear()


def _job(job_id: str) -> dict:
    with control_session() as db:
        job = db.get(RestoreJob, job_id)
        assert job is not None
        return svc._job_to_dict(job)


def _lock_holder():
    with control_session() as db:
        row = db.get(RestoreLock, svc.RESTORE_LOCK_NAME)
        return row.holder_job_id if row is not None else None


def _make_backup(
    env: Env,
    name: str = "good.zip",
    *,
    pii: bool = True,
    secret: str = SECRET,
    fingerprint: str | None = None,
    with_db: bool = True,
    revision: str | None = HEAD,
    entries: list[str] | None = None,
    raw_bytes: bytes | None = None,
) -> Path:
    path = env.backups / name
    if raw_bytes is not None:
        path.write_bytes(raw_bytes)
        return path
    src_db = env.tmp_path / f"src_{name}.sqlite"
    if with_db:
        shutil.copyfile(env.default_db, src_db)
        conn = sqlite3.connect(src_db)
        try:
            conn.execute("DROP TABLE IF EXISTS alembic_version")
            if revision is not None:
                conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
                conn.execute("INSERT INTO alembic_version VALUES (?)", (revision,))
            conn.commit()
        finally:
            conn.close()
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        if with_db:
            zf.write(src_db, "data/rural_revitalization.db")
        info = {"format_version": 2, "app_version": "1.19.12", "schema_revision": revision}
        if pii:
            info["pii_key_secret"] = secret
            info["key_fingerprint"] = fingerprint or _fingerprint_of(secret)
        zf.writestr("backup_info.json", json.dumps(info))
        zf.writestr("uploads/demo.txt", "demo-upload")
        for entry in entries or []:
            zf.writestr(entry, "x")
    return path


def _accept(env: Env, name: str = "good.zip", **kwargs):
    return svc.create_restore_job(
        env.admin,
        display_name=kwargs.pop("display_name", "恢复空间"),
        backup_filename=name,
        actor_space_id="default",
        **kwargs,
    )


# ---------------------------------------------------------------------------
# Pure validators / permissions
# ---------------------------------------------------------------------------


def test_validators_and_permissions(env):
    assert svc.clean_display_name(None) == svc.DEFAULT_DISPLAY_NAME
    assert svc.clean_display_name("  恢复   空间  ") == "恢复 空间"
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.clean_display_name("x" * 81)
    assert ei.value.code == "RESTORE_BAD_REQUEST"
    for bad in ("../x.zip", "a/b.zip", "x.txt", "", "..", "a\\b.zip"):
        with pytest.raises(svc.SpaceRestoreError) as ei:
            svc.validate_backup_filename(bad)
        assert ei.value.code == "BACKUP_INVALID_NAME"
    assert svc.validate_backup_filename("ok.zip") == "ok.zip"

    for actor, sid in ((env.normal, "default"), (env.admin, "sp_0123456789abcdef")):
        with pytest.raises(svc.SpaceRestoreError) as ei:
            svc.create_restore_job(
                actor, backup_filename="ok.zip", actor_space_id=sid
            )
        assert ei.value.status_code == 403

    with pytest.raises(svc.SpaceRestoreError) as ei:
        _accept(env, "missing.zip")
    assert ei.value.code == "BACKUP_NOT_FOUND"
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.precheck_restore_request(env.normal, actor_space_id="default")
    assert ei.value.code == "RESTORE_FORBIDDEN"
    assert svc.precheck_restore_request(env.admin, actor_space_id="default") is None

    with pytest.raises(svc.SpaceRestoreError):
        svc.list_spaces_view(env.normal)
    with pytest.raises(svc.SpaceRestoreError):
        svc.list_restore_authorizations(env.normal)
    assert svc.list_restore_jobs(env.normal, actor_space_id="default") == ([], 0)
    with pytest.raises(svc.SpaceRestoreError):
        svc.enter_space(env.normal, "default")
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.enter_space(env.admin, "not-a-space")
    assert ei.value.code == "SPACE_NOT_FOUND"
    with pytest.raises(svc.SpaceRestoreError):
        svc.leave_space(env.normal, actor_space_id="sp_0123456789abcdef")


def test_authorization_lifecycle_and_consumption(env):
    soon = svc.utcnow() + timedelta(hours=1)
    auth = svc.create_restore_authorization(
        env.admin, grantee_user_id=env.normal.id, expires_at=soon
    )
    assert auth["grantee_username"] == "worker"
    assert svc.list_restore_authorizations(env.admin)[0]["id"] == auth["id"]
    svc.precheck_restore_request(env.normal, grant_id=auth["id"], actor_space_id="default")

    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.create_restore_authorization(
            env.admin, grantee_user_id=env.normal.id,
            expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
    assert ei.value.code == "RESTORE_BAD_REQUEST"
    with pytest.raises(svc.SpaceRestoreError):
        svc.create_restore_authorization(
            env.admin, grantee_user_id=9999, expires_at=soon
        )
    with pytest.raises(svc.SpaceRestoreError):
        svc.create_restore_authorization(env.normal, grantee_user_id=env.normal.id, expires_at=soon)

    revoked = svc.revoke_restore_authorization(env.admin, auth["id"])
    assert revoked["revoked_at"] is not None
    assert svc.revoke_restore_authorization(env.admin, auth["id"])["revoked_at"] == revoked["revoked_at"]
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.precheck_restore_request(env.normal, grant_id=auth["id"], actor_space_id="default")
    assert ei.value.code == "RESTORE_AUTHZ_INVALID"
    with pytest.raises(svc.SpaceRestoreError):
        svc.revoke_restore_authorization(env.admin, "nope")

    auth2 = svc.create_restore_authorization(
        env.admin, grantee_username="worker", expires_at=soon
    )
    _make_backup(env, "auth.zip", raw_bytes=b"not a zip")
    job = svc.create_restore_job(
        env.normal, backup_filename="auth.zip", grant_id=auth2["id"], actor_space_id="default"
    )
    assert job["status"] == "pending" and job["authorization_id"] == auth2["id"]
    with control_session() as db:
        row = db.get(RestoreAuthorization, auth2["id"])
        assert row.consumed_at is not None and row.consumed_job_id == job["id"]
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.revoke_restore_authorization(env.admin, auth2["id"])
    assert ei.value.status_code == 409
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.create_restore_job(env.admin, backup_filename="auth.zip", actor_space_id="default")
    assert ei.value.code == "RESTORE_IN_PROGRESS"
    svc.run_restore_job(job["id"])
    assert _job(job["id"])["status"] == "failed"
    assert _lock_holder() is None
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.create_restore_job(
            env.normal, backup_filename="auth.zip", grant_id=auth2["id"], actor_space_id="default"
        )
    assert ei.value.code == "RESTORE_AUTHZ_INVALID"


# ---------------------------------------------------------------------------
# Full restore path
# ---------------------------------------------------------------------------


def test_restore_end_to_end_happy_path(env):
    _make_backup(env, "good.zip")
    job = _accept(env, "good.zip", display_name="  恢复  空间  ")
    job_id, target = job["id"], job["target_space_id"]
    assert job["status"] == "pending"
    assert job["display_name"] == "恢复 空间"
    assert target.startswith("sp_") and len(target) == 19
    assert _lock_holder() == job_id
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.create_restore_job(env.admin, backup_filename="good.zip", actor_space_id="default")
    assert ei.value.status_code == 409

    svc.run_restore_job(job_id)
    done = _job(job_id)
    assert done["status"] == "completed", done
    assert done["finished_at"] is not None
    assert _lock_holder() is None

    with control_session() as db:
        space = db.get(Space, target)
        assert space is not None and space.status == "active"
        assert space.schema_revision == HEAD
        assert space.restored_from_backup_name == "good.zip"
        key = db.get(SpacePiiKey, target)
        assert key is not None and key.key_fingerprint == _fingerprint_of(SECRET)
        assert key.key_file_relpath == "keys/pii.key"
        reviews = db.query(RestoredSuperadminReview).filter_by(space_id=target).all()
        assert {r.username for r in reviews} == {"rootadmin", "rootadmin2", "sleeper"}
        assert all(r.status == "pending" for r in reviews)
        links = db.query(SpaceLocalAdmin).filter_by(space_id=target).all()
        assert len(links) == 2
        assert {link.source_user_id for link in links} == {1, 2}
        audits = db.query(ControlAuditLog).filter_by(target_id=job_id).all()
        assert audits
        for a in db.query(ControlAuditLog).all():
            assert str(env.tmp_path) not in (a.detail or "")
            assert SECRET not in (a.detail or "")

    target_dir = env.spaces_dir / target
    assert (target_dir / "database" / "rural_revitalization.db").is_file()
    assert (target_dir / "uploads" / "demo.txt").read_text(encoding="utf-8") == "demo-upload"
    assert (target_dir / "keys" / "pii.key").read_text(encoding="utf-8").strip() == SECRET
    for sub in ("exports", "cache", "backups"):
        assert (target_dir / sub).is_dir()
    assert not (env.spaces_dir / ".staging" / job_id).exists()

    with sqlite3.connect(target_dir / "database" / "rural_revitalization.db") as conn:
        rows = dict(conn.execute("SELECT username, is_active FROM users").fetchall())
        assert rows["rootadmin"] == 0 and rows["rootadmin2"] == 0
        assert rows["worker"] == 1
        shadows = conn.execute(
            "SELECT username, role, is_active, is_superuser FROM users WHERE username LIKE 'local_admin_%'"
        ).fetchall()
        assert len(shadows) == 2
        assert all(s[1] == "super_admin" and s[2] == 1 for s in shadows)
        assert all(s[0].startswith("local_admin_") for s in shadows)

    enter = svc.enter_space(env.admin, target)
    assert enter["space_id"] == target
    assert enter["user"]["username"].startswith("local_admin_")
    with current_space(target):
        ok, payload, _err = __import__(
            "app.core.token_manager", fromlist=["validate_token"]
        ).validate_token(enter["access_token"], token_type="access")
    assert ok and payload["space_id"] == target

    with sqlite3.connect(target_dir / "database" / "rural_revitalization.db") as conn:
        shadow_row = conn.execute(
            "SELECT id, username FROM users WHERE username = ?", (enter["user"]["username"],)
        ).fetchone()
    shadow = SimpleNamespace(id=shadow_row[0], username=shadow_row[1], role="super_admin", is_active=True)
    left = svc.leave_space(shadow, actor_space_id=target)
    assert left["space_id"] == "default" and left["user"]["id"] == env.admin.id

    reviews = svc.list_space_reviews(env.admin, target)
    assert len(reviews) == 3
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.review_restored_superadmin(env.admin, target, 1, "bogus")
    assert ei.value.code == "RESTORE_REVIEW_INVALID"
    approved = svc.review_restored_superadmin(env.admin, target, 1, "approve")
    assert approved["status"] == "approved" and approved["reviewed_at"] is not None
    deactivated = svc.review_restored_superadmin(env.admin, target, 2, "deactivate")
    assert deactivated["status"] == "deactivated"
    with sqlite3.connect(target_dir / "database" / "rural_revitalization.db") as conn:
        assert conn.execute("SELECT is_active FROM users WHERE id=1").fetchone()[0] == 1
        assert conn.execute("SELECT is_active FROM users WHERE id=2").fetchone()[0] == 0
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.review_restored_superadmin(env.admin, target, 1, "approve")
    assert ei.value.status_code == 409

    spaces = svc.list_spaces_view(env.admin)
    assert {s["id"] for s in spaces} == {"default", target}
    assert all("storage_key" not in s for s in spaces)
    assert len(svc.list_restore_jobs(env.admin, actor_space_id="default")[0]) == 1
    assert svc.list_restore_jobs(env.normal, actor_space_id="default")[1] == 0
    assert svc.get_restore_job(env.admin, job_id)["status"] == "completed"
    with pytest.raises(svc.SpaceRestoreError):
        svc.get_restore_job(env.normal, job_id)
    with pytest.raises(svc.SpaceRestoreError):
        svc.get_restore_job(env.admin, "missing")
    with pytest.raises(svc.SpaceRestoreError):
        svc.list_space_reviews(env.normal, target)
    svc.run_restore_job(job_id)


# ---------------------------------------------------------------------------
# Failure branches
# ---------------------------------------------------------------------------


def test_restore_rejects_old_backup_without_pii_key(env):
    _make_backup(env, "old.zip", pii=False)
    job = _accept(env, "old.zip")
    svc.run_restore_job(job["id"])
    failed = _job(job["id"])
    assert failed["status"] == "failed"
    assert failed["error_code"] == "BACKUP_PII_KEY_MISSING"
    assert failed["error_message"] and "密钥" in failed["error_message"]
    assert not (env.spaces_dir / job["target_space_id"]).exists()
    assert _lock_holder() is None
    assert not (env.spaces_dir / ".staging" / job["id"]).exists()
    with control_session() as db:
        assert db.get(Space, job["target_space_id"]) is None
        assert db.get(RestoreLock, svc.RESTORE_LOCK_NAME).holder_job_id is None
        actions = [a.action for a in db.query(ControlAuditLog).all()]
        assert "space_restore_failed" in actions

    _make_backup(env, "mismatch.zip", pii=True, fingerprint="0000000000000000")
    job2 = _accept(env, "mismatch.zip")
    svc.run_restore_job(job2["id"])
    assert _job(job2["id"])["error_code"] == "BACKUP_PII_KEY_MISMATCH"


def test_restore_rejects_unsafe_zip_and_bad_containers(env):
    _make_backup(env, "traversal.zip", entries=["../escape.txt"])
    job = _accept(env, "traversal.zip")
    svc.run_restore_job(job["id"])
    assert _job(job["id"])["error_code"] == "BACKUP_ZIP_UNSAFE"
    assert not (env.spaces_dir / "escape.txt").exists()

    _make_backup(env, "bad.zip", raw_bytes=b"not a zip at all")
    job2 = _accept(env, "bad.zip")
    svc.run_restore_job(job2["id"])
    assert _job(job2["id"])["error_code"] == "BACKUP_ZIP_INVALID"

    _make_backup(env, "nodb.zip", with_db=False)
    job3 = _accept(env, "nodb.zip")
    svc.run_restore_job(job3["id"])
    assert _job(job3["id"])["error_code"] == "BACKUP_INCOMPLETE"

    _make_backup(env, "norev.zip", revision=None)
    job4 = _accept(env, "norev.zip")
    svc.run_restore_job(job4["id"])
    assert _job(job4["id"])["error_code"] == "BACKUP_SCHEMA_UNSUPPORTED"

    _make_backup(env, "unknownrev.zip", revision="bogus_revision_000")
    job5 = _accept(env, "unknownrev.zip")
    svc.run_restore_job(job5["id"])
    assert _job(job5["id"])["error_code"] == "BACKUP_SCHEMA_UNSUPPORTED"

    from app.services.backup_service import BackupService

    (env.backups / "enc.zip").write_bytes(BackupService._ENCRYPTED_MARKER + b"garbage")
    job6 = _accept(env, "enc.zip")
    svc.run_restore_job(job6["id"])
    assert _job(job6["id"])["error_code"] == "BACKUP_ENCRYPTED"
    job7 = _accept(env, "enc.zip", password="wrong")
    svc.run_restore_job(job7["id"])
    assert _job(job7["id"])["error_code"] == "BACKUP_PASSWORD_INVALID"
    assert _lock_holder() is None


def test_api_route_smoke(env, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.v1.system import spaces as spaces_api
    from app.core.security import get_current_user as security_get_current_user

    app = FastAPI()
    app.include_router(spaces_api.router)
    current = {"actor": env.admin}

    async def fake_current_user():
        return current["actor"]

    app.dependency_overrides[security_get_current_user] = fake_current_user
    client = TestClient(app)

    response = client.get("/spaces")
    assert response.status_code == 200
    ids = [s["id"] for s in response.json()["data"]]
    assert "default" in ids

    current["actor"] = env.normal
    assert client.get("/spaces").status_code == 403
    assert client.post("/spaces/leave").status_code == 200
    assert client.get("/spaces/restore-jobs").status_code == 200
    assert client.get("/spaces/default/reviews").status_code == 403
    path_list = [route.path for route in spaces_api.router.routes]
    assert "/spaces/leave" in path_list
    assert path_list.index("/spaces/leave") < path_list.index("/spaces/{space_id}/enter")

    current["actor"] = env.admin
    response = client.post(
        "/spaces/restore", json={"backup_filename": "missing-name.zip"}
    )
    assert response.status_code == 404
    assert "detail" in response.json()
    assert client.post("/spaces/restore", json={"backup_filename": "../x.zip"}).status_code == 400

    response = client.get("/spaces/restore-jobs")
    assert response.status_code == 200
    assert response.json()["data"] == {"items": [], "total": 0, "page": 1, "page_size": 50}

    future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    created = client.post(
        "/spaces/restore-authorizations",
        json={"grantee_user_id": env.normal.id, "expires_at": future},
    )
    assert created.status_code == 200
    auth_id = created.json()["data"]["id"]
    assert client.delete(f"/spaces/restore-authorizations/{auth_id}").status_code == 200
    assert client.get("/spaces/restore-authorizations").status_code == 200

    response = client.post("/spaces/restore/upload")
    assert response.status_code == 422


def test_space_cookie_helpers():
    from app.core.space_cookie import (
        SPACE_COOKIE_NAME,
        clear_space_cookie,
        get_cookie_space_id,
        parse_space_cookie,
        set_space_cookie,
        sign_space_cookie,
    )
    from starlette.responses import JSONResponse

    value = sign_space_cookie("sp_0123456789abcdef")
    assert parse_space_cookie(value) == "sp_0123456789abcdef"
    assert parse_space_cookie(value + "x") is None
    assert parse_space_cookie("not-a-space.deadbeef") is None
    assert parse_space_cookie(None) is None
    response = JSONResponse({})
    set_space_cookie(response, "sp_0123456789abcdef")
    assert SPACE_COOKIE_NAME in response.headers.get("set-cookie", "")
    assert "httponly" in response.headers["set-cookie"].lower()
    cleared = JSONResponse({})
    clear_space_cookie(cleared)
    assert "max-age=0" in cleared.headers["set-cookie"].lower()
    default_resp = JSONResponse({})
    set_space_cookie(default_resp, "default")
    assert "max-age=0" in default_resp.headers["set-cookie"].lower()
    assert get_cookie_space_id(SimpleNamespace(cookies={})) is None
    assert get_cookie_space_id(SimpleNamespace(cookies={SPACE_COOKIE_NAME: value})) == "sp_0123456789abcdef"
    assert parse_space_cookie(".abc") is None
    assert parse_space_cookie("sp_0123456789abcdef.") is None


# ---------------------------------------------------------------------------
# Extra branch coverage for helpers, lock recovery and validators
# ---------------------------------------------------------------------------


def test_helpers_locks_audit_branches(env, monkeypatch):
    assert svc.is_local_super_admin(None) is False
    assert svc.is_local_super_admin(SimpleNamespace(role="super_admin", is_active=False)) is False
    assert svc._iso(None) is None and svc._iso(3) == "3"
    aware = datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=8)))
    assert svc._as_naive_utc(aware).tzinfo is None
    assert svc._as_naive_utc(datetime(2026, 1, 1)).tzinfo is None
    with pytest.raises(svc.SpaceRestoreError):
        svc.clean_display_name(123)
    with pytest.raises(svc.SpaceRestoreError):
        svc.clean_display_name("a\x01b")
    with pytest.raises(svc.SpaceRestoreError):
        svc.validate_backup_filename(None)

    assert svc._job_is_stale(SimpleNamespace(updated_at=None, started_at=None, created_at=None), svc.utcnow()) is False
    assert svc._job_is_stale(SimpleNamespace(updated_at=svc.utcnow() - timedelta(hours=7)), svc.utcnow()) is True
    assert svc._job_is_stale(SimpleNamespace(updated_at="garbage"), svc.utcnow()) is False

    svc.write_control_audit(action="x", target_type="t")
    svc.write_control_audit(action="x", target_type="t", detail="raw")
    svc.write_control_audit(action="x", target_type="t", detail={"a": 1})
    original_dumps = svc.json.dumps
    monkeypatch.setattr(svc.json, "dumps", lambda *a, **k: (_ for _ in ()).throw(ValueError("x")))
    svc.write_control_audit(action="x", target_type="t", detail={"a": 1})
    monkeypatch.setattr(svc.json, "dumps", original_dumps)

    original_cs = svc.control_session
    monkeypatch.setattr(svc, "control_session", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    svc.write_control_audit(action="x", target_type="t")
    monkeypatch.setattr(svc, "control_session", original_cs)

    original_gcs = svc.get_current_space_id
    monkeypatch.setattr(svc, "get_current_space_id", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._require_default_space(None)
    assert ei.value.status_code == 403
    monkeypatch.setattr(svc, "get_current_space_id", original_gcs)

    with pytest.raises(svc.SpaceRestoreError):
        svc.enter_space(env.admin, "sp_ffffffffffffffff")
    default_entered = svc.enter_space(env.admin, "default")
    assert default_entered["space_id"] == "default"
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.list_restore_jobs(None, actor_space_id="default")
    assert ei.value.code == "RESTORE_FORBIDDEN"
    with pytest.raises(svc.SpaceRestoreError):
        svc.list_space_reviews(env.admin, "sp_ffffffffffffffff")
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.review_restored_superadmin(env.admin, "sp_ffffffffffffffff", 1, "approve")
    assert ei.value.code == "SPACE_NOT_FOUND"

    orig_list_spaces = svc.list_spaces
    monkeypatch.setattr(svc, "list_spaces", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.list_spaces_view(env.admin)
    assert ei.value.code == "RESTORE_FAILED"
    monkeypatch.setattr(svc, "list_spaces", orig_list_spaces)

    svc._set_job_fields("missing-job", status="x")

    # Name conflict makes the shadow username pick a numeric suffix.
    with env.session_factory() as sdb:
        sdb.add(User(username="local_admin_1", hashed_password="x", role="user", is_active=True))
        sdb.commit()
        assert svc._pick_shadow_username(sdb, 1) == "local_admin_1_2"

    # No default-space super admins -> no shadows created.
    original_admins = svc._default_space_super_admins
    monkeypatch.setattr(svc, "_default_space_super_admins", lambda: [])
    empty_db = env.tmp_path / "empty_admins.sqlite"
    shutil.copyfile(env.default_db, empty_db)
    assert svc._create_shadow_admins(empty_db) == []
    monkeypatch.setattr(svc, "_default_space_super_admins", original_admins)

    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.leave_space(env.normal, actor_space_id="sp_ffffffffffffffff")
    assert ei.value.code == "SPACE_NOT_FOUND"


def test_audit_space_event_real(monkeypatch):
    from app.utils.audit_logger import AuditLogger

    calls: list[dict] = []
    monkeypatch.setattr(AuditLogger, "log_safely", staticmethod(lambda **kw: calls.append(kw)))
    svc._audit_space_event(
        "demo", user_id=1, username="u", resource_id="r", details={"a": 1}, level="warning"
    )
    assert calls and calls[0]["action"] == "demo" and calls[0]["level"] is not None

    monkeypatch.setattr(
        AuditLogger, "log_safely", staticmethod(lambda **kw: (_ for _ in ()).throw(RuntimeError("x")))
    )
    svc._audit_space_event("demo")


def test_restore_lock_recovery_branches(env, monkeypatch):
    old = svc.utcnow() - timedelta(hours=7)
    with control_session() as db:
        db.add(
            RestoreJob(
                id="stalejob", target_space_id="sp_0000000000000001", display_name="x",
                backup_filename="x.zip", status="pending", created_at=old, updated_at=old,
                requested_by_user_id=1, requested_by_username="rootadmin",
            )
        )
        db.add(RestoreLock(lock_name=svc.RESTORE_LOCK_NAME, holder_job_id="stalejob", acquired_at=old))
        db.commit()
    with control_session() as db:
        assert svc._claim_restore_lock(db, "newjob") is True
        db.commit()
        row = db.get(RestoreJob, "stalejob")
        assert row.status == "failed" and row.error_code == "RESTORE_INTERRUPTED"
        assert svc._claim_restore_lock(db, "newjob") is True
        db.commit()
    svc._release_restore_lock("other")
    assert _lock_holder() == "newjob"
    svc._release_restore_lock("newjob")
    assert _lock_holder() is None

    with control_session() as db:
        db.add(
            RestoreJob(
                id="activejob", target_space_id="sp_0000000000000002", display_name="x",
                backup_filename="x.zip", status="pending",
                requested_by_user_id=1, requested_by_username="rootadmin",
            )
        )
        lock_row = db.get(RestoreLock, svc.RESTORE_LOCK_NAME)
        lock_row.holder_job_id = "activejob"
        lock_row.acquired_at = svc.utcnow()
        db.commit()
    with control_session() as db:
        assert svc._claim_restore_lock(db, "blocked") is False
    svc._release_restore_lock("activejob")

    original_cs = svc.control_session
    monkeypatch.setattr(svc, "control_session", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    svc._release_restore_lock("whatever")
    monkeypatch.setattr(svc, "control_session", original_cs)


def test_validate_authorization_branches(env, monkeypatch):
    from sqlalchemy.orm import Session as OrmSession

    soon = svc.utcnow() + timedelta(hours=1)
    auth = svc.create_restore_authorization(env.admin, grantee_user_id=env.normal.id, expires_at=soon)
    with control_session() as db:
        with pytest.raises(svc.SpaceRestoreError):
            svc._validate_authorization(db, None, env.normal.id, "j")
        with pytest.raises(svc.SpaceRestoreError):
            svc._validate_authorization(db, "no-such-auth", env.normal.id, "j")
        with pytest.raises(svc.SpaceRestoreError):
            svc._validate_authorization(db, auth["id"], 999, "j")
    revoked = svc.create_restore_authorization(env.admin, grantee_user_id=env.normal.id, expires_at=soon)
    svc.revoke_restore_authorization(env.admin, revoked["id"])
    with control_session() as db:
        with pytest.raises(svc.SpaceRestoreError):
            svc._validate_authorization(db, revoked["id"], env.normal.id, "j")
    expired = svc.create_restore_authorization(env.admin, grantee_user_id=env.normal.id, expires_at=soon)
    with control_session() as db:
        row = db.get(RestoreAuthorization, expired["id"])
        row.expires_at = svc.utcnow() - timedelta(hours=1)
        db.commit()
    with control_session() as db:
        with pytest.raises(svc.SpaceRestoreError):
            svc._validate_authorization(db, expired["id"], env.normal.id, "j")

    # db= path for create_restore_authorization (by id and by username, inactive grantee)
    with env.session_factory() as db:
        via_id = svc.create_restore_authorization(
            env.admin, grantee_user_id=env.normal.id, expires_at=soon, db=db
        )
        via_name = svc.create_restore_authorization(
            env.admin, grantee_username="worker", expires_at=soon, db=db
        )
        assert via_id["grantee_username"] == via_name["grantee_username"] == "worker"
        with pytest.raises(svc.SpaceRestoreError):
            svc.create_restore_authorization(env.admin, grantee_user_id=4, expires_at=soon, db=db)
    with pytest.raises(svc.SpaceRestoreError):
        svc.create_restore_authorization(env.admin, grantee_user_id=4, expires_at=soon)
    with pytest.raises(svc.SpaceRestoreError):
        svc.create_restore_authorization(env.admin, expires_at=soon)
    with pytest.raises(svc.SpaceRestoreError):
        svc.create_restore_authorization(env.admin, grantee_user_id=3, expires_at="not-a-date")
    assert isinstance(env.session_factory(), OrmSession)


def test_fail_restore_job_branches(env, monkeypatch):
    _make_backup(env, "failjob.zip", raw_bytes=b"junk")
    job = _accept(env, "failjob.zip")
    svc.fail_restore_job(job["id"], "RESTORE_UPLOAD_FAILED")
    failed = _job(job["id"])
    assert failed["status"] == "failed"
    assert failed["error_code"] == "RESTORE_UPLOAD_FAILED"
    assert _lock_holder() is None
    svc.fail_restore_job(job["id"])
    svc.fail_restore_job("missing-job")

    original_cs = svc.control_session
    monkeypatch.setattr(svc, "control_session", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    svc.fail_restore_job("whatever", cleanup_staging=False, release_lock=False)
    monkeypatch.setattr(svc, "control_session", original_cs)

    original_staging = svc.get_staging_dir
    monkeypatch.setattr(svc, "get_staging_dir", lambda _j: (_ for _ in ()).throw(RuntimeError("x")))
    svc.fail_restore_job("whatever", release_lock=False)
    monkeypatch.setattr(svc, "get_staging_dir", original_staging)


def test_zip_validation_limits_and_sqlite_checks(env, monkeypatch):
    zdir = env.tmp_path / "zipcheck"
    zdir.mkdir()

    def info(name, mode=stat.S_IFREG):
        zi = zipfile.ZipInfo(name)
        zi.external_attr = mode << 16
        return zi

    for bad in ("/abs", "C:/drive", "a/../b", ".", ".."):
        with pytest.raises(svc.SpaceRestoreError):
            svc._validate_zip_member(info(bad))
    with pytest.raises(svc.SpaceRestoreError):
        svc._validate_zip_member(info("link", stat.S_IFLNK))
    with pytest.raises(svc.SpaceRestoreError):
        svc._validate_zip_member(info("fifo", stat.S_IFIFO))
    svc._validate_zip_member(info("ok/file.txt"))
    svc._validate_zip_member(info("okdir", stat.S_IFDIR))

    zpath = zdir / "zip.zip"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a.txt", "x" * 1000)
    out = zdir / "out"

    original_max = svc.MAX_UNCOMPRESSED_BYTES
    monkeypatch.setattr(svc, "MAX_UNCOMPRESSED_BYTES", 10)
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._extract_backup_zip(str(zpath), out, env.spaces_dir)
    assert ei.value.code == "BACKUP_TOO_LARGE"
    monkeypatch.setattr(svc, "MAX_UNCOMPRESSED_BYTES", original_max)

    original_min = svc.COMPRESSION_RATIO_MIN_BYTES
    original_ratio = svc.MAX_COMPRESSION_RATIO
    monkeypatch.setattr(svc, "COMPRESSION_RATIO_MIN_BYTES", 0)
    monkeypatch.setattr(svc, "MAX_COMPRESSION_RATIO", 1)
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._extract_backup_zip(str(zpath), out, env.spaces_dir)
    assert ei.value.code == "BACKUP_TOO_LARGE"
    monkeypatch.setattr(svc, "COMPRESSION_RATIO_MIN_BYTES", original_min)
    monkeypatch.setattr(svc, "MAX_COMPRESSION_RATIO", original_ratio)

    original_margin = svc.MIN_FREE_MARGIN_BYTES
    monkeypatch.setattr(svc, "MIN_FREE_MARGIN_BYTES", 10 ** 30)
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._extract_backup_zip(str(zpath), out, env.spaces_dir)
    assert ei.value.code == "RESTORE_DISK_FULL"
    monkeypatch.setattr(svc, "MIN_FREE_MARGIN_BYTES", original_margin)

    original_du = svc.shutil.disk_usage
    monkeypatch.setattr(svc.shutil, "disk_usage", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
    assert svc._extract_backup_zip(str(zpath), out, env.spaces_dir) > 0
    monkeypatch.setattr(svc.shutil, "disk_usage", original_du)

    bad_db = env.tmp_path / "bad_integrity.sqlite"
    bad_db.write_text("not-a-sqlite-db", encoding="utf-8")
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._check_sqlite_integrity(bad_db)
    assert ei.value.code == "BACKUP_INTEGRITY_FAILED"

    fk_db = env.tmp_path / "fk.sqlite"
    conn = sqlite3.connect(fk_db)
    try:
        conn.executescript(
            "CREATE TABLE parent(id INTEGER PRIMARY KEY);"
            "CREATE TABLE child(p_id INTEGER REFERENCES parent(id));"
            "INSERT INTO child VALUES (999);"
        )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._check_sqlite_integrity(fk_db)
    assert ei.value.code == "BACKUP_INTEGRITY_FAILED"

    nullrev = env.tmp_path / "nullrev.sqlite"
    conn = sqlite3.connect(nullrev)
    try:
        conn.execute("CREATE TABLE alembic_version(version_num VARCHAR(32))")
        conn.execute("INSERT INTO alembic_version VALUES (NULL)")
        conn.commit()
    finally:
        conn.close()
    assert svc._read_schema_revision(nullrev) is None


def test_validation_helpers_edges(env, monkeypatch):
    info_dir = env.tmp_path / "infodir"
    info_dir.mkdir()
    (info_dir / "backup_info.json").write_text("{not-json", encoding="utf-8")
    assert svc._read_backup_info(info_dir) is None
    (info_dir / "backup_info.json").write_text("[1, 2]", encoding="utf-8")
    assert svc._read_backup_info(info_dir) is None
    (info_dir / "backup_info.json").write_text("{}", encoding="utf-8")
    assert svc._read_backup_info(info_dir) == {}
    (info_dir / "backup_info.json").write_bytes(b"x" * (svc.MAX_BACKUP_INFO_BYTES + 1))
    assert svc._read_backup_info(info_dir) is None

    pii_dir = env.tmp_path / "piidir"
    with pytest.raises(svc.SpaceRestoreError):
        svc._install_pii_key({}, pii_dir)
    with pytest.raises(svc.SpaceRestoreError):
        svc._install_pii_key({"pii_key_secret": "abc", "key_fingerprint": "wrong"}, pii_dir)
    original_chmod = svc.os.chmod
    monkeypatch.setattr(svc.os, "chmod", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
    assert svc._install_pii_key({"pii_key_secret": SECRET, "key_fingerprint": _fingerprint_of(SECRET)}, pii_dir)
    monkeypatch.setattr(svc.os, "chmod", original_chmod)

    no_users = env.tmp_path / "nousers.sqlite"
    conn = sqlite3.connect(no_users)
    conn.execute("CREATE TABLE t(a)")
    conn.commit()
    conn.close()
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._disable_restored_superadmins(no_users)
    assert ei.value.code == "BACKUP_SCHEMA_UNSUPPORTED"

    # checkpoint normally works; a sidecar that cannot be removed only warns
    ck = env.tmp_path / "ck.sqlite"
    shutil.copyfile(env.default_db, ck)
    svc._checkpoint_database(ck)
    blocked_wal = Path(str(ck) + "-wal")
    blocked_wal.mkdir()

    class _CheckpointOnlyConnection:
        """Make sqlite ignore the blocking directory; close() creates the sidecar."""

        def execute(self, _sql: str) -> None:
            return None

        def close(self) -> None:
            return None

    real_connect = svc.sqlite3.connect
    monkeypatch.setattr(svc.sqlite3, "connect", lambda *a, **k: _CheckpointOnlyConnection())
    try:
        svc._checkpoint_database(ck)
    finally:
        monkeypatch.setattr(svc.sqlite3, "connect", real_connect)
    blocked_wal.rmdir()

    # older alembic revision is upgraded via the isolated config
    from alembic import command as alembic_command
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    backend = Path(__file__).resolve().parents[2]
    cfg = Config(str(backend / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend / "alembic"))
    revisions = [rev.revision for rev in ScriptDirectory.from_config(cfg).walk_revisions()]
    older = next(rev for rev in revisions if rev != HEAD)
    old_db = env.tmp_path / "oldrev.sqlite"
    shutil.copyfile(env.default_db, old_db)
    conn = sqlite3.connect(old_db)
    conn.execute("DROP TABLE IF EXISTS alembic_version")
    conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
    conn.execute("INSERT INTO alembic_version VALUES (?)", (older,))
    conn.execute("UPDATE alembic_version SET version_num=?", (older,))
    conn.commit()
    conn.close()

    def fake_upgrade(_cfg, _rev):
        c = sqlite3.connect(old_db)
        c.execute("UPDATE alembic_version SET version_num=?", (HEAD,))
        c.commit()
        c.close()

    monkeypatch.setattr(alembic_command, "upgrade", fake_upgrade)
    assert svc._migrate_staging_database(old_db) == HEAD

    original_from_config = ScriptDirectory.from_config
    monkeypatch.setattr(ScriptDirectory, "from_config", classmethod(lambda cls, _c: (_ for _ in ()).throw(RuntimeError("x"))))
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._migrate_staging_database(old_db)
    assert ei.value.code == "BACKUP_SCHEMA_UNSUPPORTED"
    monkeypatch.setattr(ScriptDirectory, "from_config", original_from_config)


def test_verify_restored_audit_v2_chain(tmp_path):
    from app.core.audit_v2 import append_audit_v2
    from app.models.audit_v2 import AuditLogV2

    empty_db = tmp_path / "audit-empty.sqlite"
    empty_engine = create_engine(f"sqlite:///{empty_db.as_posix()}")
    AuditLogV2.__table__.create(empty_engine)
    empty_engine.dispose()
    svc._verify_restored_audit_v2_chain(empty_db)

    # 缺表/读库异常 → 映射为 BACKUP_AUDIT_CHAIN_BROKEN（不落通用 RESTORE_FAILED）
    no_table_db = tmp_path / "audit-no-table.sqlite"
    raw = sqlite3.connect(str(no_table_db))
    try:
        raw.execute("CREATE TABLE users (id INTEGER PRIMARY KEY)")
        raw.commit()
    finally:
        raw.close()
    with pytest.raises(svc.SpaceRestoreError) as no_table_err:
        svc._verify_restored_audit_v2_chain(no_table_db)
    assert no_table_err.value.code == "BACKUP_AUDIT_CHAIN_BROKEN"

    ok_db = tmp_path / "audit-ok.sqlite"
    ok_engine = create_engine(f"sqlite:///{ok_db.as_posix()}")
    AuditLogV2.__table__.create(ok_engine)
    Session = sessionmaker(bind=ok_engine, expire_on_commit=False)
    with Session() as db:
        append_audit_v2(action="login", session=db, user_id=1, username="admin")
    ok_engine.dispose()
    svc._verify_restored_audit_v2_chain(ok_db)

    tampered_db = tmp_path / "audit-tampered.sqlite"
    tampered_engine = create_engine(f"sqlite:///{tampered_db.as_posix()}")
    AuditLogV2.__table__.create(tampered_engine)
    TamperedSession = sessionmaker(bind=tampered_engine, expire_on_commit=False)
    with TamperedSession() as db:
        append_audit_v2(action="login", session=db, user_id=1, username="admin")
        db.execute(AuditLogV2.__table__.update().values(action="tampered"))
        db.commit()
    tampered_engine.dispose()
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._verify_restored_audit_v2_chain(tampered_db)
    assert ei.value.code == "BACKUP_AUDIT_CHAIN_BROKEN"

    # 真实库带 BEFORE UPDATE 触发器（audit_v2 TRIGGER_SQL）；高权限直接改库需先删触发器，
    # 删触发后再篡改仍必须被哈希链校验发现。
    from app.core.audit_v2 import TRIGGER_SQL

    trigger_db = tmp_path / "audit-trigger-tampered.sqlite"
    trigger_engine = create_engine(f"sqlite:///{trigger_db.as_posix()}")
    AuditLogV2.__table__.create(trigger_engine)
    TriggerSession = sessionmaker(bind=trigger_engine, expire_on_commit=False)
    with TriggerSession() as db:
        append_audit_v2(action="login", session=db, user_id=1, username="admin")
        for trigger_name, trigger_sql in TRIGGER_SQL:
            db.execute(text(trigger_sql))
        db.commit()
        with pytest.raises(Exception):
            db.execute(AuditLogV2.__table__.update().values(action="tampered"))
        db.rollback()
        for trigger_name, _trigger_sql in TRIGGER_SQL:
            db.execute(text(f"DROP TRIGGER IF EXISTS {trigger_name}"))
        db.execute(AuditLogV2.__table__.update().values(action="tampered"))
        db.commit()
    trigger_engine.dispose()
    with pytest.raises(svc.SpaceRestoreError) as trigger_err:
        svc._verify_restored_audit_v2_chain(trigger_db)
    assert trigger_err.value.code == "BACKUP_AUDIT_CHAIN_BROKEN"


def test_snapshot_control_and_missing_upload(env, monkeypatch):
    original_chmod = svc.os.chmod
    monkeypatch.setattr(svc.os, "chmod", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
    snap = svc._snapshot_control_database("job-chmod")
    assert snap.is_file()
    monkeypatch.setattr(svc.os, "chmod", original_chmod)
    snap.unlink()

    original_engine = svc.get_control_engine
    monkeypatch.setattr(svc, "get_control_engine", lambda: SimpleNamespace(url=SimpleNamespace(database=None)))
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc._control_database_path()
    assert ei.value.code == "RESTORE_ACTIVATION_FAILED"
    monkeypatch.setattr(svc, "get_control_engine", original_engine)

    job = svc.register_uploaded_job(
        env.admin, display_name="upload missing", backup_filename="missing.zip",
        actor_space_id="default", upload_path=str(env.tmp_path / "gone.zip"),
    )
    svc.run_restore_job(job["id"])
    failed = _job(job["id"])
    assert failed["status"] == "failed" and failed["error_code"] == "BACKUP_NOT_FOUND"
    assert _lock_holder() is None

    _make_backup(env, "boom.zip", raw_bytes=b"junk")
    job2 = _accept(env, "boom.zip")
    original_validate = svc._run_validation
    monkeypatch.setattr(svc, "_run_validation", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    svc.run_restore_job(job2["id"])
    failed2 = _job(job2["id"])
    assert failed2["status"] == "failed" and failed2["error_code"] == "RESTORE_FAILED"
    monkeypatch.setattr(svc, "_run_validation", original_validate)

    original_worker = svc._WORKER_LOCK

    class _NeverLock:
        def acquire(self, timeout=None):
            return False

        def release(self):
            pass

    monkeypatch.setattr(svc, "_WORKER_LOCK", _NeverLock())
    svc.run_restore_job("whatever")
    monkeypatch.setattr(svc, "_WORKER_LOCK", original_worker)

    class _RaiseLock:
        def acquire(self, timeout=None):
            raise AssertionError("should reach acquire")
    svc.run_restore_job("no-such-job")


# ---------------------------------------------------------------------------
# HTTP API journey (FastAPI TestClient with the spaces router only)
# ---------------------------------------------------------------------------


@pytest.fixture
def api_client(env):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.v1.system.spaces import router as spaces_router
    from app.core.security import get_current_user

    app = FastAPI()
    app.include_router(spaces_router, prefix="/api/v1/system")
    state = {"user": env.admin}
    app.dependency_overrides[get_current_user] = lambda: state["user"]
    with TestClient(app) as client:
        yield client, state


def test_api_restore_journey(env, api_client):
    client, state = api_client
    base = "/api/v1/system/spaces"
    assert client.get(base).status_code == 200
    assert client.get(f"{base}/restore-jobs").json()["data"]["total"] == 0
    state["user"] = env.normal
    assert client.post(f"{base}/restore", json={"backup_filename": "x.zip"}).status_code == 403
    state["user"] = env.admin
    assert client.post(f"{base}/restore", json={"backup_filename": "missing.zip"}).status_code == 404
    assert client.post(
        f"{base}/restore", json={"backup_filename": "../escape.zip"}
    ).status_code == 400
    _make_backup(env, "api.zip")
    resp = client.post(
        f"{base}/restore",
        json={"display_name": "API 空间", "backup_filename": "api.zip"},
    )
    assert resp.status_code == 202, resp.text
    job = resp.json()["data"]
    job_id = job["id"]
    target = job["target_space_id"]
    assert job["job_id"] == job_id and job["status"] == "pending"
    got = client.get(f"{base}/restore-jobs/{job_id}").json()["data"]
    assert got["status"] == "completed"
    assert client.get(f"{base}/restore-jobs").json()["data"]["total"] == 1
    assert client.get(f"{base}/restore-jobs/missing").status_code == 404
    spaces = client.get(base).json()["data"]
    assert any(s["id"] == target for s in spaces)

    reviews = client.get(f"{base}/{target}/reviews").json()["data"]["items"]
    assert len(reviews) == 3
    uid = reviews[0]["user_id"]
    approve = client.post(
        f"{base}/{target}/reviews/{uid}", json={"decision": "approve", "note": "ok"}
    )
    assert approve.status_code == 200
    assert approve.json()["data"]["status"] == "approved"
    assert client.post(
        f"{base}/{target}/reviews/{uid}", json={"decision": "approve"}
    ).status_code == 409
    assert client.post(
        f"{base}/{target}/reviews/99999", json={"decision": "approve"}
    ).status_code == 404
    assert client.post(
        f"{base}/{target}/reviews/1", json={"decision": "bogus"}
    ).status_code == 400
    assert client.get(f"{base}/sp_ffffffffffffffff/reviews").status_code == 404

    enter = client.post(f"{base}/{target}/enter")
    assert enter.status_code == 200
    assert enter.json()["data"]["space_id"] == target
    assert "access_token" in enter.json()["data"]
    from app.core.space_cookie import parse_space_cookie

    assert parse_space_cookie(client.cookies.get(svc.SPACE_COOKIE_NAME)) == target
    left = client.post(f"{base}/leave")
    assert left.status_code == 200
    assert left.json()["data"]["space_id"] == "default"

    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    created = client.post(
        f"{base}/restore-authorizations",
        json={"grantee_user_id": env.normal.id, "expires_at": future},
    )
    assert created.status_code == 200
    auth_id = created.json()["data"]["id"]
    listing = client.get(f"{base}/restore-authorizations")
    assert listing.status_code == 200
    assert any(a["id"] == auth_id for a in listing.json()["data"]["items"])
    assert client.post(
        f"{base}/restore-authorizations",
        json={"grantee_user_id": 99999, "expires_at": future},
    ).status_code == 404

    _make_backup(env, "api_grant.zip")
    state["user"] = env.normal
    granted = client.post(
        f"{base}/restore",
        json={
            "display_name": "授权空间",
            "backup_filename": "api_grant.zip",
            "grant_id": auth_id,
        },
    )
    assert granted.status_code == 202, granted.text
    mine = client.get(f"{base}/restore-jobs").json()["data"]["items"]
    assert len(mine) == 1
    assert client.get(f"{base}/restore-jobs/{job_id}").status_code == 403
    assert client.get(f"{base}/restore-authorizations").status_code == 403
    state["user"] = env.admin
    assert client.delete(f"{base}/restore-authorizations/{auth_id}").status_code == 409
    assert client.delete(f"{base}/restore-authorizations/none").status_code == 404
    second = client.post(
        f"{base}/restore-authorizations",
        json={"grantee_username": "worker", "expires_at": future},
    ).json()["data"]["id"]
    revoked = client.delete(f"{base}/restore-authorizations/{second}")
    assert revoked.status_code == 200
    assert revoked.json()["data"]["revoked_at"] is not None


def test_api_upload_restore_journey(env, api_client, monkeypatch):
    from app.api.v1.system import spaces as spaces_api

    client, state = api_client
    base = "/api/v1/system/spaces"
    state["user"] = env.admin
    _make_backup(env, "upload_src.zip")
    content = (env.backups / "upload_src.zip").read_bytes()
    resp = client.post(
        f"{base}/restore/upload",
        files={"backup_file": ("uploaded.zip", content, "application/zip")},
        data={"display_name": "上传空间"},
    )
    assert resp.status_code == 202, resp.text
    job_id = resp.json()["data"]["id"]
    assert client.get(f"{base}/restore-jobs/{job_id}").json()["data"]["status"] == "completed"

    empty = client.post(
        f"{base}/restore/upload",
        files={"backup_file": ("empty.zip", b"", "application/zip")},
    )
    assert empty.status_code == 400
    bad_name = client.post(
        f"{base}/restore/upload",
        files={"backup_file": ("notzip.txt", b"abc", "text/plain")},
    )
    assert bad_name.status_code == 400

    monkeypatch.setattr(spaces_api, "MAX_RESTORE_UPLOAD_BYTES", 4)
    too_big = client.post(
        f"{base}/restore/upload",
        files={"backup_file": ("toolarge.zip", b"123456789", "application/zip")},
    )
    assert too_big.status_code == 413
    monkeypatch.undo()
    state["user"] = env.normal
    forbidden = client.post(
        f"{base}/restore/upload",
        files={"backup_file": ("forbidden.zip", content, "application/zip")},
    )
    assert forbidden.status_code == 403
    state["user"] = env.admin

    original_register = svc.register_uploaded_job
    monkeypatch.setattr(
        svc,
        "register_uploaded_job",
        lambda *a, **k: (_ for _ in ()).throw(svc.SpaceRestoreError("RESTORE_IN_PROGRESS", None, 409)),
    )
    conflict = client.post(
        f"{base}/restore/upload",
        files={"backup_file": ("conflict.zip", content, "application/zip")},
    )
    assert conflict.status_code == 409
    monkeypatch.setattr(
        svc,
        "register_uploaded_job",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    boom = client.post(
        f"{base}/restore/upload",
        files={"backup_file": ("boom.zip", content, "application/zip")},
    )
    assert boom.status_code == 500
    monkeypatch.setattr(svc, "register_uploaded_job", original_register)


def test_api_service_error_translation(env, api_client, monkeypatch):
    client, state = api_client
    base = "/api/v1/system/spaces"
    state["user"] = env.admin

    def boom(*_a, **_k):
        raise svc.SpaceRestoreError("RESTORE_FAILED", "服务异常", 400)

    original_jobs = svc.list_restore_jobs
    monkeypatch.setattr(svc, "list_restore_jobs", boom)
    assert client.get(f"{base}/restore-jobs").status_code == 400
    monkeypatch.setattr(svc, "list_restore_jobs", original_jobs)

    monkeypatch.setattr(svc, "get_restore_job", boom)
    assert client.get(f"{base}/restore-jobs/some-id").status_code == 400
    monkeypatch.undo()

    monkeypatch.setattr(svc, "list_spaces_view", boom)
    assert client.get(base).status_code == 400
    monkeypatch.undo()

    monkeypatch.setattr(svc, "list_restore_authorizations", boom)
    assert client.get(f"{base}/restore-authorizations").status_code == 400
    monkeypatch.undo()

    monkeypatch.setattr(svc, "create_restore_authorization", boom)
    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    assert client.post(
        f"{base}/restore-authorizations",
        json={"grantee_user_id": 3, "expires_at": future},
    ).status_code == 400
    monkeypatch.undo()

    monkeypatch.setattr(svc, "revoke_restore_authorization", boom)
    assert client.delete(f"{base}/restore-authorizations/whatever").status_code == 400
    monkeypatch.undo()

    monkeypatch.setattr(svc, "list_space_reviews", boom)
    assert client.get(f"{base}/default/reviews").status_code == 400
    monkeypatch.undo()

    monkeypatch.setattr(svc, "review_restored_superadmin", boom)
    assert client.post(
        f"{base}/default/reviews/1", json={"decision": "approve"}
    ).status_code == 400
    monkeypatch.undo()

    monkeypatch.setattr(svc, "enter_space", boom)
    assert client.post(f"{base}/default/enter").status_code == 400
    monkeypatch.undo()

    monkeypatch.setattr(svc, "leave_space", boom)
    assert client.post(f"{base}/leave").status_code == 400
    monkeypatch.undo()

    monkeypatch.setattr(svc, "create_restore_job", boom)
    _make_backup(env, "errcase.zip")
    assert client.post(
        f"{base}/restore", json={"backup_filename": "errcase.zip"}
    ).status_code == 400
    monkeypatch.undo()

    monkeypatch.setattr(svc, "precheck_restore_request", boom)
    assert client.post(
        f"{base}/restore", json={"backup_filename": "errcase.zip"}
    ).status_code == 400
    monkeypatch.undo()

    # Non-default space context is rejected before any upload or action runs.
    spaces_api = __import__("app.api.v1.system.spaces", fromlist=["x"])
    monkeypatch.setattr(spaces_api, "get_current_space_id", lambda: "sp_ffffffffffffffff")
    assert client.get(f"{base}/restore-jobs").status_code == 403
    assert client.post(
        f"{base}/restore", json={"backup_filename": "errcase.zip"}
    ).status_code == 403
    monkeypatch.undo()
