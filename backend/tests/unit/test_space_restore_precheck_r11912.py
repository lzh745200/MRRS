"""v1.19.13 恢复前只读预检（precheck_backup_file / POST /system/spaces/restore/precheck）。

约束（评审原始要求）：
- 只读：不写库、不建作业、不写审计、不落文件；
- 最小信息：只回探布尔提示（available / encrypted / pii_key_valid）；
- 仅授权者：本地超管或持有效恢复预授权者；其余 403；
- 不接收/不记录口令、密钥或口令比对结果。
"""

from __future__ import annotations

import json
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.core.control_db import control_session
from app.models.control import ControlAuditLog, RestoreJob
from app.services import space_restore_service as svc
from tests.unit.test_space_restore import (  # noqa: F401 - 复用夹具
    SECRET,
    Env,
    _make_backup,
    env,
)


def _precheck(env: Env, name: str = "good.zip", **kwargs):
    return svc.precheck_backup_file(env.admin, name, actor_space_id="default", **kwargs)


def test_precheck_plain_zip_with_valid_pii_key(env):
    _make_backup(env, "good.zip")
    result = _precheck(env)
    assert result == {"available": True, "encrypted": False, "pii_key_valid": True}
    # 响应里绝不出现密钥材料/指纹
    assert SECRET not in json.dumps(result)
    assert "key_fingerprint" not in json.dumps(result)


def test_precheck_missing_backup_is_unavailable(env):
    result = _precheck(env, "nope.zip")
    assert result == {"available": False, "encrypted": False, "pii_key_valid": None}


def test_precheck_invalid_filename_rejected(env):
    with pytest.raises(svc.SpaceRestoreError) as ei:
        _precheck(env, "../escape.zip")
    assert ei.value.code == "BACKUP_INVALID_NAME"


def test_precheck_forbidden_for_non_superadmin(env):
    _make_backup(env, "good.zip")
    with pytest.raises(svc.SpaceRestoreError) as ei:
        svc.precheck_backup_file(env.normal, "good.zip", actor_space_id="default")
    assert ei.value.status_code == 403
    assert ei.value.code == "RESTORE_FORBIDDEN"


def test_precheck_allowed_for_authorized_grantee(env):
    _make_backup(env, "good.zip")
    auth = svc.create_restore_authorization(
        env.admin,
        grantee_user_id=env.normal.id,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
    )
    result = svc.precheck_backup_file(
        env.normal, "good.zip", grant_id=auth["id"], actor_space_id="default"
    )
    assert result["available"] is True and result["pii_key_valid"] is True
    # 预检不消费预授权：授权仍可正常使用
    with control_session() as db:
        from app.models.control import RestoreAuthorization

        row = db.get(RestoreAuthorization, auth["id"])
        assert row is not None and row.consumed_at is None


def test_precheck_encrypted_backup_reports_unknown(env):
    path = env.backups / "enc.zip"
    path.write_bytes(b"MRRMS_BACKUP_ENCRYPTED_V1" + b"\x00" * 64)
    result = _precheck(env, "enc.zip")
    assert result == {"available": True, "encrypted": True, "pii_key_valid": None}


def test_precheck_pii_metadata_missing_secret_or_fingerprint(env):
    no_secret = env.backups / "no_secret.zip"
    with zipfile.ZipFile(no_secret, "w") as zf:
        zf.writestr("backup_info.json", json.dumps({"key_fingerprint": "abcd"}))
    assert _precheck(env, "no_secret.zip")["pii_key_valid"] is False

    no_fp = env.backups / "no_fp.zip"
    with zipfile.ZipFile(no_fp, "w") as zf:
        zf.writestr("backup_info.json", json.dumps({"pii_key_secret": SECRET}))
    assert _precheck(env, "no_fp.zip")["pii_key_valid"] is False

    mismatch = _make_backup(env, "bad_fp.zip", fingerprint="0000000000000000")
    assert _precheck(env, "bad_fp.zip")["pii_key_valid"] is False
    assert mismatch.is_file()


def test_precheck_unreadable_zip_keeps_unknown(env):
    (env.backups / "raw.zip").write_bytes(b"not-a-zip")
    result = _precheck(env, "raw.zip")
    assert result == {"available": True, "encrypted": False, "pii_key_valid": None}


def test_precheck_is_read_only_and_never_logs_secret(env, caplog):
    _make_backup(env, "good.zip")
    with caplog.at_level("DEBUG"):
        result = _precheck(env)
    assert result["pii_key_valid"] is True
    with control_session() as db:
        assert db.query(RestoreJob).count() == 0
        assert db.query(ControlAuditLog).count() == 0
    assert SECRET not in caplog.text
    # 连指纹也不应出现在日志/响应里
    from app.core.pii_crypto import _fingerprint_of

    assert _fingerprint_of(SECRET) not in caplog.text


def test_precheck_endpoint_smoke(env):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.v1.system import spaces as spaces_api
    from app.core.security import get_current_user as security_get_current_user

    _make_backup(env, "good.zip")
    app = FastAPI()
    app.include_router(spaces_api.router)
    current = {"actor": env.admin}

    async def fake_current_user():
        return current["actor"]

    app.dependency_overrides[security_get_current_user] = fake_current_user
    client = TestClient(app)

    resp = client.post("/spaces/restore/precheck", json={"backup_filename": "good.zip"})
    assert resp.status_code == 200
    assert resp.json()["data"] == {
        "available": True,
        "encrypted": False,
        "pii_key_valid": True,
    }
    missing = client.post("/spaces/restore/precheck", json={"backup_filename": "nope.zip"})
    assert missing.status_code == 200 and missing.json()["data"]["available"] is False
    bad = client.post("/spaces/restore/precheck", json={"backup_filename": "../x.zip"})
    assert bad.status_code == 400
    current["actor"] = env.normal
    forbidden = client.post("/spaces/restore/precheck", json={"backup_filename": "good.zip"})
    assert forbidden.status_code == 403
