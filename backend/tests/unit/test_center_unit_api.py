# -*- coding: utf-8 -*-
"""B4：units 模型与 /center、/unit 路由测试。"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.api.v1.center import (
    UnitCreateRequest,
    UnitGrantItem,
    UnitGrantsUpdateRequest,
    UnitUpdateRequest,
    create_unit,
    get_unit_detail,
    list_unit_grants,
    list_units,
    set_unit_grants,
    update_unit,
)
from app.api.v1.unit import get_my_unit
from app.models.unit import (
    DEFAULT_UNIT_GRANT_LEVEL,
    UNIT_STATUSES,
    UNIT_TYPES,
    VALID_UNIT_GRANT_LEVELS,
    Unit,
    UnitGrant,
    UnitLegacyMap,
)


@pytest.fixture()
def session(tmp_path):
    engine = sa.create_engine(f"sqlite:///{(tmp_path / 'units.db').as_posix()}")
    Unit.__table__.create(engine)
    UnitLegacyMap.__table__.create(engine)
    UnitGrant.__table__.create(engine)
    db = sessionmaker(bind=engine)()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _center():
    return SimpleNamespace(id=1, username="center", principal_type="center_admin")


def _unit_user(principal_type="unit_admin", unit_id=1, username="u1"):
    return SimpleNamespace(
        id=2, username=username, principal_type=principal_type, unit_id=unit_id
    )


def _seed(db):
    center = Unit(unit_code="C001", name="市级汇总中心", unit_type="center")
    db.add(center)
    db.flush()
    grassroots = Unit(
        unit_code="G001", name="甲乡基层点", unit_type="grassroots",
        parent_id=center.id, legacy_organization_id=10,
    )
    inactive = Unit(
        unit_code="G002", name="乙乡基层点", unit_type="grassroots", status="inactive",
    )
    db.add_all([grassroots, inactive])
    db.flush()
    db.add(UnitGrant(unit_id=grassroots.id, form_code="F01", grant_level="edit", updated_by=1))
    db.add(UnitGrant(unit_id=grassroots.id, form_code="F02", grant_level="view"))
    db.commit()
    return center, grassroots, inactive


class TestUnitModels:
    def test_constants_and_defaults(self, session):
        assert UNIT_TYPES == {"center", "grassroots"}
        assert UNIT_STATUSES == {"active", "inactive"}
        assert VALID_UNIT_GRANT_LEVELS == {"view", "edit", "none"}
        assert DEFAULT_UNIT_GRANT_LEVEL == "none"

        unit = Unit(unit_code="C9", name="默认值中心")
        session.add(unit)
        session.commit()
        session.refresh(unit)
        assert unit.unit_type == "grassroots"
        assert unit.status == "active"
        payload = unit.to_dict()
        assert payload["unit_code"] == "C9"
        assert payload["parent_id"] is None
        assert payload["created_at"] and payload["updated_at"]

        grant = UnitGrant(unit_id=unit.id, form_code="F9")
        session.add(grant)
        session.commit()
        session.refresh(grant)
        assert grant.grant_level == "none"
        assert grant.to_dict()["updated_at"]

        mapping = UnitLegacyMap(unit_id=unit.id, legacy_organization_id=99, legacy_org_name="旧组织")
        session.add(mapping)
        session.commit()
        session.refresh(mapping)
        assert mapping.to_dict()["legacy_org_name"] == "旧组织"

    def test_to_dict_without_timestamps(self):
        unit = Unit(id=1, unit_code="X", name="无时间戳", unit_type="center", status="active")
        assert unit.to_dict()["created_at"] is None
        assert UnitLegacyMap(id=1, unit_id=1, legacy_organization_id=1).to_dict()["created_at"] is None


class TestCenterUnitsList:
    @pytest.mark.asyncio
    async def test_list_and_filters(self, session):
        center, grassroots, inactive = _seed(session)

        resp = await list_units(
            unit_type=None, status=None, keyword=None, page=1, page_size=20,
            current_user=_center(), db=session,
        )
        assert resp["code"] == 200
        assert resp["data"]["total"] == 3
        assert len(resp["data"]["items"]) == 3

        by_type = await list_units(
            unit_type="center", status=None, keyword=None, page=1, page_size=20,
            current_user=_center(), db=session,
        )
        assert by_type["data"]["total"] == 1
        assert by_type["data"]["items"][0]["unit_code"] == "C001"

        by_status = await list_units(
            unit_type=None, status="inactive", keyword=None, page=1, page_size=20,
            current_user=_center(), db=session,
        )
        assert by_status["data"]["total"] == 1
        assert by_status["data"]["items"][0]["unit_code"] == "G002"

        by_code = await list_units(
            unit_type=None, status=None, keyword="G001", page=1, page_size=20,
            current_user=_center(), db=session,
        )
        assert by_code["data"]["total"] == 1
        assert by_code["data"]["items"][0]["id"] == grassroots.id

        by_name = await list_units(
            unit_type=None, status=None, keyword="甲乡", page=1, page_size=20,
            current_user=_center(), db=session,
        )
        assert by_name["data"]["total"] == 1

        page2 = await list_units(
            unit_type=None, status=None, keyword=None, page=2, page_size=2,
            current_user=_center(), db=session,
        )
        assert page2["data"]["total"] == 3
        assert len(page2["data"]["items"]) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "user",
        [
            SimpleNamespace(id=9, username="root", role="super_admin", is_superuser=True),
            _unit_user("unit_admin"),
            _unit_user("filler"),
        ],
    )
    async def test_list_forbidden_for_non_center(self, session, user):
        with pytest.raises(HTTPException) as exc:
            await list_units(
                unit_type=None, status=None, keyword=None, page=1, page_size=20,
                current_user=user, db=session,
            )
        assert exc.value.status_code == 403


class TestCenterCreateUnit:
    @pytest.mark.asyncio
    async def test_create_center_unit(self, session):
        with patch("app.api.v1.center.log_audit") as mock_audit:
            resp = await create_unit(
                UnitCreateRequest(unit_code="C100", name="新汇总中心", unit_type="center"),
                current_user=_center(), db=session,
            )
        assert resp["code"] == 200
        assert resp["data"]["unit_code"] == "C100"
        assert resp["data"]["parent_id"] is None
        assert session.query(Unit).filter(Unit.unit_code == "C100").count() == 1
        assert mock_audit.call_count == 1
        args, kwargs = mock_audit.call_args
        assert args[0] == "unit_create"
        assert kwargs["resource_type"] == "unit"
        assert kwargs["details"]["unit_code"] == "C100"

    @pytest.mark.asyncio
    async def test_create_grassroots_under_center(self, session):
        center, _g, _i = _seed(session)
        with patch("app.api.v1.center.log_audit"):
            resp = await create_unit(
                UnitCreateRequest(
                    unit_code="G100", name="新基层点", unit_type="grassroots",
                    parent_id=center.id, legacy_organization_id=77,
                ),
                current_user=_center(), db=session,
            )
        assert resp["data"]["parent_id"] == center.id
        assert resp["data"]["legacy_organization_id"] == 77

    @pytest.mark.asyncio
    async def test_create_duplicate_code_409(self, session):
        _seed(session)
        with pytest.raises(HTTPException) as exc:
            await create_unit(
                UnitCreateRequest(unit_code="C001", name="重复", unit_type="center"),
                current_user=_center(), db=session,
            )
        assert exc.value.status_code == 409

    @pytest.mark.asyncio
    async def test_create_parent_missing_404(self, session):
        with pytest.raises(HTTPException) as exc:
            await create_unit(
                UnitCreateRequest(
                    unit_code="G101", name="无上级", unit_type="grassroots", parent_id=9999,
                ),
                current_user=_center(), db=session,
            )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_create_parent_must_be_center(self, session):
        _c, grassroots, _i = _seed(session)
        with pytest.raises(HTTPException) as exc:
            await create_unit(
                UnitCreateRequest(
                    unit_code="G102", name="挂基层", unit_type="grassroots",
                    parent_id=grassroots.id,
                ),
                current_user=_center(), db=session,
            )
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_create_center_cannot_have_parent(self, session):
        center, _g, _i = _seed(session)
        with pytest.raises(HTTPException) as exc:
            await create_unit(
                UnitCreateRequest(
                    unit_code="C102", name="中心挂上级", unit_type="center",
                    parent_id=center.id,
                ),
                current_user=_center(), db=session,
            )
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_create_duplicate_legacy_org_409(self, session):
        _seed(session)  # 已存在 legacy_organization_id=10 的基层单位
        with pytest.raises(HTTPException) as exc:
            await create_unit(
                UnitCreateRequest(
                    unit_code="G109", name="重复映射", unit_type="grassroots",
                    legacy_organization_id=10,
                ),
                current_user=_center(), db=session,
            )
        assert exc.value.status_code == 409
        assert session.query(Unit).filter(Unit.unit_code == "G109").count() == 0

    @pytest.mark.asyncio
    async def test_create_integrity_error_maps_409(self, session):
        with patch(
            "app.api.v1.center.safe_commit",
            side_effect=IntegrityError("stmt", {}, Exception("dup")),
        ):
            with pytest.raises(HTTPException) as exc:
                await create_unit(
                    UnitCreateRequest(unit_code="C200", name="并发冲突", unit_type="center"),
                    current_user=_center(), db=session,
                )
        assert exc.value.status_code == 409
        assert session.query(Unit).filter(Unit.unit_code == "C200").count() == 0

    @pytest.mark.asyncio
    async def test_create_forbidden_for_legacy_admin(self, session):
        admin = SimpleNamespace(id=1, username="root", role="super_admin", is_superuser=True)
        with pytest.raises(HTTPException) as exc:
            await create_unit(
                UnitCreateRequest(unit_code="C201", name="越权", unit_type="center"),
                current_user=admin, db=session,
            )
        assert exc.value.status_code == 403


class TestCenterUnitDetail:
    @pytest.mark.asyncio
    async def test_detail_found_and_not_found(self, session):
        center, _g, _i = _seed(session)
        resp = await get_unit_detail(center.id, current_user=_center(), db=session)
        assert resp["data"]["unit_code"] == "C001"

        with pytest.raises(HTTPException) as exc:
            await get_unit_detail(9999, current_user=_center(), db=session)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_detail_forbidden_for_non_center(self, session):
        center, _g, _i = _seed(session)
        with pytest.raises(HTTPException) as exc:
            await get_unit_detail(center.id, current_user=_unit_user("filler", unit_id=center.id), db=session)
        assert exc.value.status_code == 403


class TestUnitMe:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("principal", ["unit_admin", "filler"])
    async def test_my_unit_with_grants(self, session, principal):
        _c, grassroots, _i = _seed(session)
        resp = await get_my_unit(
            current_user=_unit_user(principal, unit_id=grassroots.id), db=session,
        )
        data = resp["data"]
        assert data["principal_type"] == principal
        assert data["unit"]["unit_code"] == "G001"
        assert {g["form_code"]: g["grant_level"] for g in data["grants"]} == {
            "F01": "edit", "F02": "view",
        }

    @pytest.mark.asyncio
    async def test_me_rejects_center_and_legacy(self, session):
        _c, grassroots, _i = _seed(session)
        for user in (
            _center(),
            SimpleNamespace(id=9, username="root", role="super_admin", is_superuser=True),
        ):
            with pytest.raises(HTTPException) as exc:
                await get_my_unit(current_user=user, db=session)
            assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_me_requires_bound_unit(self, session):
        with pytest.raises(HTTPException) as exc:
            await get_my_unit(current_user=_unit_user("filler", unit_id=None), db=session)
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_me_unit_missing_404(self, session):
        with pytest.raises(HTTPException) as exc:
            await get_my_unit(current_user=_unit_user("filler", unit_id=8888), db=session)
        assert exc.value.status_code == 404


class TestUnitGrantsApi:
    @pytest.mark.asyncio
    async def test_list_grants_sorted(self, session):
        _c, grassroots, _i = _seed(session)
        resp = await list_unit_grants(grassroots.id, current_user=_center(), db=session)
        assert resp["data"]["total"] == 2
        assert [g["form_code"] for g in resp["data"]["items"]] == ["F01", "F02"]

    @pytest.mark.asyncio
    async def test_list_grants_missing_unit_404(self, session):
        with pytest.raises(HTTPException) as exc:
            await list_unit_grants(9999, current_user=_center(), db=session)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_list_grants_forbidden(self, session):
        _c, grassroots, _i = _seed(session)
        with pytest.raises(HTTPException) as exc:
            await list_unit_grants(grassroots.id, current_user=_unit_user("filler", unit_id=grassroots.id), db=session)
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_set_grants_upserts_and_audits(self, session):
        _c, grassroots, _i = _seed(session)
        payload = UnitGrantsUpdateRequest(
            grants=[
                UnitGrantItem(form_code="F01", grant_level="none"),
                UnitGrantItem(form_code="F03", grant_level="edit"),
            ]
        )
        with patch("app.api.v1.center.log_audit") as mock_audit:
            resp = await set_unit_grants(
                grassroots.id, payload, current_user=_center(), db=session,
            )
        data = {g["form_code"]: g["grant_level"] for g in resp["data"]["items"]}
        assert data == {"F01": "none", "F02": "view", "F03": "edit"}
        assert resp["data"]["total"] == 3
        assert mock_audit.call_count == 1
        args, kwargs = mock_audit.call_args
        assert args[0] == "unit_grants_set"
        assert kwargs["resource_id"] == str(grassroots.id)
        assert kwargs["details"]["forms"] == ["F01", "F03"]

    @pytest.mark.asyncio
    async def test_set_grants_empty_list_noop(self, session):
        _c, grassroots, _i = _seed(session)
        with patch("app.api.v1.center.log_audit"):
            resp = await set_unit_grants(
                grassroots.id, UnitGrantsUpdateRequest(grants=[]),
                current_user=_center(), db=session,
            )
        assert resp["data"]["total"] == 2

    @pytest.mark.asyncio
    async def test_set_grants_duplicate_form_400(self, session):
        _c, grassroots, _i = _seed(session)
        payload = UnitGrantsUpdateRequest(
            grants=[
                UnitGrantItem(form_code="F01", grant_level="edit"),
                UnitGrantItem(form_code="F01", grant_level="view"),
            ]
        )
        with pytest.raises(HTTPException) as exc:
            await set_unit_grants(grassroots.id, payload, current_user=_center(), db=session)
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_set_grants_missing_unit_404(self, session):
        with pytest.raises(HTTPException) as exc:
            await set_unit_grants(
                9999, UnitGrantsUpdateRequest(grants=[]),
                current_user=_center(), db=session,
            )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_set_grants_forbidden(self, session):
        _c, grassroots, _i = _seed(session)
        with pytest.raises(HTTPException) as exc:
            await set_unit_grants(
                grassroots.id, UnitGrantsUpdateRequest(grants=[]),
                current_user=_unit_user("unit_admin", unit_id=grassroots.id), db=session,
            )
        assert exc.value.status_code == 403


class TestUnitUpdate:
    @pytest.mark.asyncio
    async def test_empty_payload_no_op_audited(self, session):
        _c, grassroots, _i = _seed(session)
        with patch("app.api.v1.center.log_audit") as mock_audit:
            resp = await update_unit(
                grassroots.id, UnitUpdateRequest(), current_user=_center(), db=session,
            )
        assert resp["data"]["unit_code"] == "G001"
        assert mock_audit.call_args.kwargs["details"]["changed"] == []
        assert mock_audit.call_args.args[0] == "unit_update"

    @pytest.mark.asyncio
    async def test_update_name_and_status(self, session):
        _c, grassroots, _i = _seed(session)
        with patch("app.api.v1.center.log_audit") as mock_audit:
            resp = await update_unit(
                grassroots.id,
                UnitUpdateRequest(name="改名基层点", status="inactive"),
                current_user=_center(), db=session,
            )
        assert resp["data"]["name"] == "改名基层点"
        assert resp["data"]["status"] == "inactive"
        assert mock_audit.call_args.kwargs["details"]["changed"] == ["name", "status"]

    @pytest.mark.asyncio
    async def test_update_parent_link_and_clear(self, session):
        center, grassroots, _i = _seed(session)
        with patch("app.api.v1.center.log_audit") as mock_audit:
            resp = await update_unit(
                grassroots.id,
                UnitUpdateRequest(parent_id=center.id),
                current_user=_center(), db=session,
            )
            assert resp["data"]["parent_id"] == center.id
            assert mock_audit.call_args.kwargs["details"]["changed"] == ["parent_id"]

            cleared = await update_unit(
                grassroots.id,
                UnitUpdateRequest(parent_id=None),
                current_user=_center(), db=session,
            )
            assert cleared["data"]["parent_id"] is None

    @pytest.mark.asyncio
    async def test_update_parent_self_400(self, session):
        center, _g, _i = _seed(session)
        with pytest.raises(HTTPException) as exc:
            await update_unit(
                center.id, UnitUpdateRequest(parent_id=center.id),
                current_user=_center(), db=session,
            )
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_update_parent_missing_404(self, session):
        _c, grassroots, _i = _seed(session)
        with pytest.raises(HTTPException) as exc:
            await update_unit(
                grassroots.id, UnitUpdateRequest(parent_id=9999),
                current_user=_center(), db=session,
            )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_update_parent_must_be_center(self, session):
        _c, grassroots, inactive = _seed(session)
        with pytest.raises(HTTPException) as exc:
            await update_unit(
                grassroots.id, UnitUpdateRequest(parent_id=inactive.id),
                current_user=_center(), db=session,
            )
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_update_center_cannot_have_parent(self, session):
        center, _g, _i = _seed(session)
        other_center = Unit(unit_code="C002", name="第二中心", unit_type="center")
        session.add(other_center)
        session.commit()
        with pytest.raises(HTTPException) as exc:
            await update_unit(
                other_center.id, UnitUpdateRequest(parent_id=center.id),
                current_user=_center(), db=session,
            )
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_update_legacy_duplicate_409_and_valid_set(self, session):
        _c, grassroots, inactive = _seed(session)
        with pytest.raises(HTTPException) as exc:
            await update_unit(
                inactive.id, UnitUpdateRequest(legacy_organization_id=10),
                current_user=_center(), db=session,
            )
        assert exc.value.status_code == 409
        with patch("app.api.v1.center.log_audit") as mock_audit:
            resp = await update_unit(
                inactive.id, UnitUpdateRequest(legacy_organization_id=20),
                current_user=_center(), db=session,
            )
        assert resp["data"]["legacy_organization_id"] == 20
        assert mock_audit.call_args.kwargs["details"]["changed"] == ["legacy_organization_id"]
        cleared = await update_unit(
            inactive.id, UnitUpdateRequest(legacy_organization_id=None),
            current_user=_center(), db=session,
        )
        assert cleared["data"]["legacy_organization_id"] is None
        assert mock_audit.call_args.kwargs["details"]["changed"] == ["legacy_organization_id"]

    @pytest.mark.asyncio
    async def test_update_forbidden_and_missing(self, session):
        _c, grassroots, _i = _seed(session)
        with pytest.raises(HTTPException) as exc:
            await update_unit(
                grassroots.id, UnitUpdateRequest(name="x"),
                current_user=_unit_user("filler", unit_id=grassroots.id), db=session,
            )
        assert exc.value.status_code == 403
        with pytest.raises(HTTPException) as exc2:
            await update_unit(
                9999, UnitUpdateRequest(name="x"), current_user=_center(), db=session,
            )
        assert exc2.value.status_code == 404
