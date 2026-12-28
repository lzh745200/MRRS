# -*- coding: utf-8 -*-
"""P1：unit_package_keys 模型 + unit_key_service 生命周期测试。"""
from datetime import datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from app.core.account_package_keys import key_fingerprint
from app.core.grant_signing import generate_keypair
from app.models.unit import Unit
from app.models.unit_package_key import (
    KEY_STATUS_ACTIVE,
    KEY_STATUS_RETIRED,
    KEY_STATUS_REVOKED,
    UNIT_PACKAGE_KEY_ALGORITHM,
    UNIT_PACKAGE_KEY_STATUSES,
    UnitPackageKey,
)
from app.services import unit_key_service as svc
from app.services.unit_key_service import UnitKeyError

T0 = datetime(2026, 1, 1, 0, 0, 0)


@pytest.fixture()
def session(tmp_path):
    engine = sa.create_engine(f"sqlite:///{(tmp_path / 'unit_keys.db').as_posix()}")
    Unit.__table__.create(engine)
    UnitPackageKey.__table__.create(engine)
    db = sessionmaker(bind=engine)()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


@pytest.fixture()
def unit(session):
    row = Unit(unit_code="G100", name="甲乡", unit_type="grassroots")
    session.add(row)
    session.commit()
    return row


@pytest.fixture(autouse=True)
def secret_store(monkeypatch):
    """用内存字典替换本机密钥文件读写，避免测试触碰 runtime_secrets.json。"""
    store = {}

    def _set(key, value):
        store[key] = value

    def _get(key):
        return store.get(key, "")

    monkeypatch.setattr(svc.runtime_secrets, "set_secret", _set)
    monkeypatch.setattr(svc.runtime_secrets, "get_secret", _get)
    return store


class TestModel:
    def test_constants(self):
        assert UNIT_PACKAGE_KEY_STATUSES == {"active", "retired", "revoked"}
        assert UNIT_PACKAGE_KEY_ALGORITHM == "ed25519"

    def test_to_dict(self, session, unit):
        key = svc.generate_key(session, unit.id, now=T0)
        data = key.to_dict()
        assert data["key_id"] == key.key_id
        assert data["status"] == KEY_STATUS_ACTIVE
        assert data["algorithm"] == "ed25519"
        assert data["not_before"] == T0.isoformat()
        assert data["expires_at"] is None
        assert data["revoked_at"] is None
        assert "private" not in data


class TestGenerate:
    def test_generate_creates_active_key(self, session, unit, secret_store):
        key = svc.generate_key(session, unit.id, now=T0)
        assert key.key_id.startswith("uk_")
        assert key.status == KEY_STATUS_ACTIVE
        assert key.fingerprint == key_fingerprint(key.public_key)
        assert key.not_before == T0
        assert key.expires_at is None
        # 私钥只写本机密钥文件，不进表
        assert svc.secret_name(key.key_id) in secret_store
        assert len(secret_store[svc.secret_name(key.key_id)]) == 64

    def test_generate_with_valid_days(self, session, unit):
        key = svc.generate_key(session, unit.id, valid_days=30, now=T0)
        assert key.expires_at == T0 + timedelta(days=30)

    def test_generate_unit_not_found(self, session):
        with pytest.raises(UnitKeyError) as exc:
            svc.generate_key(session, 9999)
        assert exc.value.code == svc.CODE_NOT_FOUND

    def test_generate_invalid_days(self, session, unit):
        with pytest.raises(UnitKeyError) as exc:
            svc.generate_key(session, unit.id, valid_days=0)
        assert exc.value.code == svc.CODE_INVALID

    def test_generate_conflict_when_active_exists(self, session, unit):
        svc.generate_key(session, unit.id, now=T0)
        with pytest.raises(UnitKeyError) as exc:
            svc.generate_key(session, unit.id, now=T0)
        assert exc.value.code == svc.CODE_CONFLICT

    def test_generate_secret_write_failure_leaves_no_row(self, session, unit, monkeypatch):
        def _boom(key, value):
            raise RuntimeError("disk full")

        monkeypatch.setattr(svc.runtime_secrets, "set_secret", _boom)
        with pytest.raises(UnitKeyError) as exc:
            svc.generate_key(session, unit.id, now=T0)
        assert "无法保存本机私钥材料" in str(exc.value)
        assert session.query(UnitPackageKey).count() == 0


class TestRotate:
    def test_rotate_retires_old_and_creates_new(self, session, unit):
        old = svc.generate_key(session, unit.id, now=T0)
        new = svc.rotate_key(session, unit.id, now=T0 + timedelta(days=1))
        session.refresh(old)
        assert old.status == KEY_STATUS_RETIRED
        assert new.status == KEY_STATUS_ACTIVE
        assert new.key_id != old.key_id
        assert new.unit_id == unit.id

    def test_rotate_without_active_creates_first(self, session, unit):
        new = svc.rotate_key(session, unit.id, valid_days=10, now=T0)
        assert new.status == KEY_STATUS_ACTIVE
        assert new.expires_at == T0 + timedelta(days=10)

    def test_rotate_unit_not_found(self, session):
        with pytest.raises(UnitKeyError) as exc:
            svc.rotate_key(session, 9999)
        assert exc.value.code == svc.CODE_NOT_FOUND

    def test_rotate_invalid_days_keeps_old_active(self, session, unit):
        old = svc.generate_key(session, unit.id, now=T0)
        with pytest.raises(UnitKeyError) as exc:
            svc.rotate_key(session, unit.id, valid_days=0, now=T0 + timedelta(days=1))
        assert exc.value.code == svc.CODE_INVALID
        session.refresh(old)
        assert old.status == KEY_STATUS_ACTIVE
        assert session.query(UnitPackageKey).count() == 1

    def test_rotate_secret_write_failure_keeps_old_active(self, session, unit, monkeypatch):
        old = svc.generate_key(session, unit.id, now=T0)

        def _boom(key, value):
            raise RuntimeError("disk full")

        monkeypatch.setattr(svc.runtime_secrets, "set_secret", _boom)
        with pytest.raises(UnitKeyError) as exc:
            svc.rotate_key(session, unit.id, now=T0 + timedelta(days=1))
        assert "无法保存本机私钥材料" in str(exc.value)
        session.refresh(old)
        assert old.status == KEY_STATUS_ACTIVE
        assert session.query(UnitPackageKey).count() == 1


class TestRevoke:
    def test_revoke_marks_revoked(self, session, unit):
        key = svc.generate_key(session, unit.id, now=T0)
        revoked = svc.revoke_key(session, key.key_id, now=T0 + timedelta(days=5))
        assert revoked.status == KEY_STATUS_REVOKED
        assert revoked.revoked_at == T0 + timedelta(days=5)

    def test_revoke_missing_key(self, session):
        with pytest.raises(UnitKeyError) as exc:
            svc.revoke_key(session, "uk_missing")
        assert exc.value.code == svc.CODE_NOT_FOUND

    def test_revoke_twice_conflict(self, session, unit):
        key = svc.generate_key(session, unit.id, now=T0)
        svc.revoke_key(session, key.key_id, now=T0 + timedelta(days=1))
        with pytest.raises(UnitKeyError) as exc:
            svc.revoke_key(session, key.key_id, now=T0 + timedelta(days=2))
        assert exc.value.code == svc.CODE_CONFLICT


class TestValidity:
    def test_valid_window(self, session, unit):
        key = svc.generate_key(session, unit.id, valid_days=10, now=T0)
        assert svc.key_invalid_reason(key, T0) is None
        assert svc.key_valid_at(key, T0 + timedelta(days=9)) is True
        assert svc.key_invalid_reason(key, T0 - timedelta(seconds=1)) == "not_yet_valid"
        assert svc.key_invalid_reason(key, T0 + timedelta(days=10)) == "expired"
        assert svc.key_valid_at(key, T0 + timedelta(days=10)) is False

    def test_no_expiry_no_revocation(self, session, unit):
        key = svc.generate_key(session, unit.id, now=T0)
        assert svc.key_invalid_reason(key, T0 + timedelta(days=3650)) is None

    def test_revoked_only_after_revoke_time(self, session, unit):
        key = svc.generate_key(session, unit.id, now=T0)
        svc.revoke_key(session, key.key_id, now=T0 + timedelta(days=5))
        session.refresh(key)
        assert svc.key_invalid_reason(key, T0 + timedelta(days=4)) is None
        assert svc.key_invalid_reason(key, T0 + timedelta(days=5)) == "revoked"


class TestGetActiveKey:
    def test_returns_active_key(self, session, unit):
        key = svc.generate_key(session, unit.id, now=T0)
        found = svc.get_active_key(session, unit.id, now=T0 + timedelta(days=1))
        assert found is not None and found.key_id == key.key_id

    def test_returns_none_when_no_keys(self, session, unit):
        assert svc.get_active_key(session, unit.id, now=T0) is None

    def test_skips_expired_active_key(self, session, unit):
        svc.generate_key(session, unit.id, valid_days=1, now=T0)
        assert svc.get_active_key(session, unit.id, now=T0 + timedelta(days=2)) is None

    def test_list_keys_ordered(self, session, unit):
        first = svc.generate_key(session, unit.id, now=T0)
        second = svc.rotate_key(session, unit.id, now=T0 + timedelta(days=1))
        ids = [k.key_id for k in svc.list_keys(session, unit.id)]
        assert ids == [first.key_id, second.key_id]


class TestSignAndVerify:
    def test_sign_and_verify_ok(self, session, unit):
        key = svc.generate_key(session, unit.id, now=T0)
        payload = {"package_id": "pkg-1", "rows": 3}
        header = svc.sign_package(session, key.key_id, payload, now=T0 + timedelta(hours=1))
        assert header["key_id"] == key.key_id
        assert header["algorithm"] == "ed25519"
        assert header["fingerprint"] == key.fingerprint
        assert header["signed_at"] == (T0 + timedelta(hours=1)).isoformat()
        # 传 datetime 与 ISO 字符串两种 signed_at 都可验签
        ok = svc.verify_package(
            session, key_id=key.key_id, payload=payload,
            signature=header["signature"], signed_at=T0 + timedelta(hours=1),
        )
        assert ok == {
            "valid": True, "reason": "ok", "key_id": key.key_id, "fingerprint": key.fingerprint,
        }
        ok_str = svc.verify_package(
            session, key_id=key.key_id, payload=payload,
            signature=header["signature"], signed_at=header["signed_at"],
        )
        assert ok_str["valid"] is True

    def test_sign_unknown_key(self, session):
        with pytest.raises(UnitKeyError) as exc:
            svc.sign_package(session, "uk_missing", {"a": 1})
        assert exc.value.code == svc.CODE_NOT_FOUND

    def test_sign_retired_key_rejected(self, session, unit):
        old = svc.generate_key(session, unit.id, now=T0)
        svc.rotate_key(session, unit.id, now=T0 + timedelta(days=1))
        with pytest.raises(UnitKeyError) as exc:
            svc.sign_package(session, old.key_id, {"a": 1}, now=T0 + timedelta(days=2))
        assert exc.value.code == svc.CODE_CONFLICT

    def test_sign_expired_key_rejected(self, session, unit):
        key = svc.generate_key(session, unit.id, valid_days=1, now=T0)
        with pytest.raises(UnitKeyError) as exc:
            svc.sign_package(session, key.key_id, {"a": 1}, now=T0 + timedelta(days=2))
        assert "expired" in str(exc.value)

    def test_sign_missing_secret(self, session, unit, secret_store):
        key = svc.generate_key(session, unit.id, now=T0)
        secret_store.clear()
        with pytest.raises(UnitKeyError) as exc:
            svc.sign_package(session, key.key_id, {"a": 1}, now=T0)
        assert "缺少" in str(exc.value)

    def test_sign_invalid_private_hex(self, session, unit, secret_store):
        key = svc.generate_key(session, unit.id, now=T0)
        secret_store[svc.secret_name(key.key_id)] = "zz-not-hex"
        with pytest.raises(UnitKeyError) as exc:
            svc.sign_package(session, key.key_id, {"a": 1}, now=T0)
        assert "非法" in str(exc.value)

    def test_sign_private_public_mismatch(self, session, unit, secret_store):
        key = svc.generate_key(session, unit.id, now=T0)
        other_private, _other_public = generate_keypair()
        secret_store[svc.secret_name(key.key_id)] = other_private
        with pytest.raises(UnitKeyError) as exc:
            svc.sign_package(session, key.key_id, {"a": 1}, now=T0)
        assert "不匹配" in str(exc.value)

    def test_verify_unknown_key(self, session):
        result = svc.verify_package(
            session, key_id="uk_missing", payload={"a": 1}, signature="ab", signed_at=T0,
        )
        assert result == {"valid": False, "reason": "key_not_found"}

    @pytest.mark.parametrize("bad_signed_at", [None, "not-a-date", 12345])
    def test_verify_invalid_signed_at(self, session, unit, bad_signed_at):
        key = svc.generate_key(session, unit.id, now=T0)
        result = svc.verify_package(
            session, key_id=key.key_id, payload={"a": 1}, signature="ab",
            signed_at=bad_signed_at,
        )
        assert result == {"valid": False, "reason": "invalid_signed_at"}

    def test_verify_not_yet_valid(self, session, unit):
        key = svc.generate_key(session, unit.id, now=T0)
        result = svc.verify_package(
            session, key_id=key.key_id, payload={"a": 1}, signature="ab",
            signed_at=T0 - timedelta(seconds=1),
        )
        assert result["reason"] == "not_yet_valid"

    def test_verify_expired(self, session, unit):
        key = svc.generate_key(session, unit.id, valid_days=1, now=T0)
        result = svc.verify_package(
            session, key_id=key.key_id, payload={"a": 1}, signature="ab",
            signed_at=T0 + timedelta(days=2),
        )
        assert result["reason"] == "expired"

    def test_verify_revoked_after_sign_time_still_valid(self, session, unit):
        key = svc.generate_key(session, unit.id, now=T0)
        payload = {"package_id": "pkg-2"}
        header = svc.sign_package(session, key.key_id, payload, now=T0 + timedelta(hours=1))
        svc.revoke_key(session, key.key_id, now=T0 + timedelta(days=5))
        # 吊销前签发的历史包仍有效
        before = svc.verify_package(
            session, key_id=key.key_id, payload=payload,
            signature=header["signature"], signed_at=header["signed_at"],
        )
        assert before["valid"] is True
        # 吊销时刻及之后签发的包被拒
        after = svc.verify_package(
            session, key_id=key.key_id, payload=payload,
            signature=header["signature"], signed_at=T0 + timedelta(days=5),
        )
        assert after == {"valid": False, "reason": "revoked"}

    def test_verify_bad_signature(self, session, unit):
        key = svc.generate_key(session, unit.id, now=T0)
        payload = {"package_id": "pkg-3"}
        header = svc.sign_package(session, key.key_id, payload, now=T0)
        tampered = {"package_id": "pkg-3-tampered"}
        result = svc.verify_package(
            session, key_id=key.key_id, payload=tampered,
            signature=header["signature"], signed_at=T0,
        )
        assert result == {"valid": False, "reason": "bad_signature"}
