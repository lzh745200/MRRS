# -*- coding: utf-8 -*-
"""P1：单位签名密钥端点测试（中心：查看/吊销；基层：查看/生成/轮换）。"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.orm import sessionmaker

from app.api.v1.center import list_unit_keys, revoke_unit_key
from app.api.v1.unit import (
    UnitKeyValidDaysRequest,
    create_my_unit_key,
    list_my_unit_keys,
    rotate_my_unit_key,
)
from app.models.unit import Unit
from app.models.unit_package_key import UnitPackageKey
from app.services import unit_key_service as svc


@pytest.fixture()
def session(tmp_path):
    engine = sa.create_engine(f"sqlite:///{(tmp_path / 'unit_keys_api.db').as_posix()}")
    Unit.__table__.create(engine)
    UnitPackageKey.__table__.create(engine)
    db = sessionmaker(bind=engine)()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


@pytest.fixture(autouse=True)
def fake_secrets(monkeypatch):
    store = {}

    def _set(key, value):
        store[key] = value

    def _get(key):
        return store.get(key, "")

    monkeypatch.setattr(svc.runtime_secrets, "set_secret", _set)
    monkeypatch.setattr(svc.runtime_secrets, "get_secret", _get)
    return store


@pytest.fixture()
def units(session):
    center = Unit(unit_code="C001", name="汇总中心", unit_type="center")
    session.add(center)
    session.flush()
    grassroots = Unit(
        unit_code="G001", name="甲乡", unit_type="grassroots", parent_id=center.id,
    )
    other = Unit(unit_code="G002", name="乙乡", unit_type="grassroots", parent_id=center.id)
    session.add_all([grassroots, other])
    session.commit()
    return center, grassroots, other


def _center_user():
    return SimpleNamespace(id=1, username="center", principal_type="center_admin")


def _unit_user(unit_id, principal_type="unit_admin"):
    return SimpleNamespace(
        id=2, username="u1", principal_type=principal_type, unit_id=unit_id
    )


def _legacy_user():
    return SimpleNamespace(id=3, username="admin", role="admin", is_superuser=True)


@pytest.fixture()
def center_audit():
    with patch("app.api.v1.center.log_audit") as mock:
        yield mock


@pytest.fixture()
def unit_audit():
    with patch("app.api.v1.unit.log_audit") as mock:
        yield mock


class TestCenterListKeys:
    @pytest.mark.asyncio
    async def test_list_keys_ok(self, session, units, center_audit):
        _center, grassroots, _other = units
        svc.generate_key(session, grassroots.id)
        resp = await list_unit_keys(grassroots.id, current_user=_center_user(), db=session)
        assert resp["data"]["total"] == 1
        assert resp["data"]["items"][0]["key_id"].startswith("uk_")

    @pytest.mark.asyncio
    async def test_list_keys_unit_not_found(self, session, units, center_audit):
        with pytest.raises(HTTPException) as exc:
            await list_unit_keys(9999, current_user=_center_user(), db=session)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_list_keys_rejects_non_center(self, session, units, center_audit):
        _center, grassroots, _other = units
        with pytest.raises(HTTPException) as exc:
            await list_unit_keys(grassroots.id, current_user=_legacy_user(), db=session)
        assert exc.value.status_code == 403


class TestCenterRevokeKey:
    @pytest.mark.asyncio
    async def test_revoke_key_ok(self, session, units, center_audit):
        _center, grassroots, _other = units
        created = await create_my_unit_key(
            UnitKeyValidDaysRequest(), current_user=_unit_user(grassroots.id), db=session,
        )
        key_id = created["data"]["key_id"]
        resp = await revoke_unit_key(
            grassroots.id, key_id, current_user=_center_user(), db=session,
        )
        assert resp["data"]["status"] == "revoked"
        assert resp["data"]["revoked_at"] is not None
        assert center_audit.call_count == 1

    @pytest.mark.asyncio
    async def test_revoke_key_missing(self, session, units, center_audit):
        _center, grassroots, _other = units
        with pytest.raises(HTTPException) as exc:
            await revoke_unit_key(
                grassroots.id, "uk_missing", current_user=_center_user(), db=session,
            )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_revoke_key_of_other_unit_rejected(self, session, units, center_audit):
        _center, grassroots, other = units
        created = await create_my_unit_key(
            UnitKeyValidDaysRequest(), current_user=_unit_user(grassroots.id), db=session,
        )
        with pytest.raises(HTTPException) as exc:
            await revoke_unit_key(
                other.id, created["data"]["key_id"], current_user=_center_user(), db=session,
            )
        assert exc.value.status_code == 404
        stored = (
            session.query(UnitPackageKey)
            .filter(UnitPackageKey.key_id == created["data"]["key_id"])
            .one()
        )
        assert stored.status == "active"
        assert stored.revoked_at is None

    @pytest.mark.asyncio
    async def test_revoke_key_twice_conflict(self, session, units, center_audit):
        _center, grassroots, _other = units
        created = await create_my_unit_key(
            UnitKeyValidDaysRequest(), current_user=_unit_user(grassroots.id), db=session,
        )
        key_id = created["data"]["key_id"]
        await revoke_unit_key(grassroots.id, key_id, current_user=_center_user(), db=session)
        with pytest.raises(HTTPException) as exc:
            await revoke_unit_key(
                grassroots.id, key_id, current_user=_center_user(), db=session,
            )
        assert exc.value.status_code == 409

    @pytest.mark.asyncio
    async def test_revoke_key_unit_not_found(self, session, units, center_audit):
        _center, grassroots, _other = units
        created = await create_my_unit_key(
            UnitKeyValidDaysRequest(), current_user=_unit_user(grassroots.id), db=session,
        )
        with pytest.raises(HTTPException) as exc:
            await revoke_unit_key(
                9999, created["data"]["key_id"], current_user=_center_user(), db=session,
            )
        assert exc.value.status_code == 404


class TestUnitListKeys:
    @pytest.mark.asyncio
    async def test_unit_reads_own_keys(self, session, units, unit_audit):
        _center, grassroots, _other = units
        svc.generate_key(session, grassroots.id)
        resp = await list_my_unit_keys(current_user=_unit_user(grassroots.id), db=session)
        assert resp["data"]["total"] == 1

    @pytest.mark.asyncio
    async def test_filler_can_read(self, session, units, unit_audit):
        _center, grassroots, _other = units
        resp = await list_my_unit_keys(
            current_user=_unit_user(grassroots.id, principal_type="filler"), db=session,
        )
        assert resp["data"]["total"] == 0

    @pytest.mark.asyncio
    async def test_center_rejected(self, session, units, unit_audit):
        with pytest.raises(HTTPException) as exc:
            await list_my_unit_keys(current_user=_center_user(), db=session)
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_unbound_unit_user_rejected(self, session, units, unit_audit):
        with pytest.raises(HTTPException) as exc:
            await list_my_unit_keys(current_user=_unit_user(None), db=session)
        assert exc.value.status_code == 403


class TestUnitGenerateKey:
    @pytest.mark.asyncio
    async def test_generate_ok(self, session, units, unit_audit):
        _center, grassroots, _other = units
        resp = await create_my_unit_key(
            UnitKeyValidDaysRequest(), current_user=_unit_user(grassroots.id), db=session,
        )
        assert resp["data"]["status"] == "active"
        assert resp["data"]["unit_id"] == grassroots.id
        assert unit_audit.call_count == 1

    @pytest.mark.asyncio
    async def test_generate_with_valid_days(self, session, units, unit_audit):
        _center, grassroots, _other = units
        resp = await create_my_unit_key(
            UnitKeyValidDaysRequest(valid_days=30),
            current_user=_unit_user(grassroots.id), db=session,
        )
        assert resp["data"]["expires_at"] is not None

    @pytest.mark.asyncio
    async def test_filler_rejected(self, session, units, unit_audit):
        _center, grassroots, _other = units
        with pytest.raises(HTTPException) as exc:
            await create_my_unit_key(
                UnitKeyValidDaysRequest(),
                current_user=_unit_user(grassroots.id, principal_type="filler"), db=session,
            )
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_generate_conflict(self, session, units, unit_audit):
        _center, grassroots, _other = units
        await create_my_unit_key(
            UnitKeyValidDaysRequest(), current_user=_unit_user(grassroots.id), db=session,
        )
        with pytest.raises(HTTPException) as exc:
            await create_my_unit_key(
                UnitKeyValidDaysRequest(), current_user=_unit_user(grassroots.id), db=session,
            )
        assert exc.value.status_code == 409

    @pytest.mark.asyncio
    async def test_generate_unit_row_missing(self, session, units, unit_audit):
        # 账号绑定了 unit_id 但单位行已不存在（脏数据）→ 404
        with pytest.raises(HTTPException) as exc:
            await create_my_unit_key(
                UnitKeyValidDaysRequest(), current_user=_unit_user(9999), db=session,
            )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_generate_invalid_days_maps_400(self, session, units, unit_audit):
        _center, grassroots, _other = units
        # 绕过请求体校验（API 层校验本已拦截），直接验证服务层 invalid 错误码 → 400
        payload = UnitKeyValidDaysRequest.model_construct(valid_days=0)
        with pytest.raises(HTTPException) as exc:
            await create_my_unit_key(
                payload, current_user=_unit_user(grassroots.id), db=session,
            )
        assert exc.value.status_code == 400


class TestUnitRotateKey:
    @pytest.mark.asyncio
    async def test_rotate_ok(self, session, units, unit_audit):
        _center, grassroots, _other = units
        first = await create_my_unit_key(
            UnitKeyValidDaysRequest(), current_user=_unit_user(grassroots.id), db=session,
        )
        resp = await rotate_my_unit_key(
            UnitKeyValidDaysRequest(), current_user=_unit_user(grassroots.id), db=session,
        )
        assert resp["data"]["key_id"] != first["data"]["key_id"]
        assert resp["data"]["status"] == "active"
        assert unit_audit.call_count == 2

    @pytest.mark.asyncio
    async def test_rotate_filler_rejected(self, session, units, unit_audit):
        _center, grassroots, _other = units
        with pytest.raises(HTTPException) as exc:
            await rotate_my_unit_key(
                UnitKeyValidDaysRequest(),
                current_user=_unit_user(grassroots.id, principal_type="filler"), db=session,
            )
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_rotate_unit_row_missing(self, session, units, unit_audit):
        with pytest.raises(HTTPException) as exc:
            await rotate_my_unit_key(
                UnitKeyValidDaysRequest(), current_user=_unit_user(9999), db=session,
            )
        assert exc.value.status_code == 404
