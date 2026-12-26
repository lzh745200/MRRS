# -*- coding: utf-8 -*-
"""audit_logs_v2 只读查询接口测试。"""
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.orm import sessionmaker

from app.api.v1.system.audit import get_audit_logs_v2
from app.core.audit_v2 import append_audit_v2
from app.models.audit_v2 import AuditLogV2


@pytest.fixture()
def session(tmp_path):
    engine = sa.create_engine(f"sqlite:///{(tmp_path / 'v2.db').as_posix()}")
    AuditLogV2.__table__.create(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    append_audit_v2(action="login", session=db, username="u1", status="success", level="info")
    append_audit_v2(action="export", session=db, username="u2", status="failed", level="warning")
    append_audit_v2(action="login", session=db, username="u1", status="success", level="info")
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _admin():
    return SimpleNamespace(id=1, role="super_admin", is_superuser=True)


class TestAuditV2ListApi:
    @pytest.mark.asyncio
    async def test_list_all_and_pagination(self, session):
        resp = await get_audit_logs_v2(page=1, page_size=50, current_user=_admin(), db=session)
        assert resp["code"] == 200
        data = resp["data"]
        assert data["total"] == 3
        assert len(data["items"]) == 3
        assert data["items"][0]["id"] > data["items"][1]["id"] > data["items"][2]["id"]
        assert data["items"][0]["created_at"]

        page2 = await get_audit_logs_v2(page=2, page_size=2, current_user=_admin(), db=session)
        assert page2["data"]["total"] == 3
        assert len(page2["data"]["items"]) == 1

    @pytest.mark.asyncio
    async def test_filters(self, session):
        resp = await get_audit_logs_v2(
            action="login", username="u1", status="success", level="info",
            page=1, page_size=50, current_user=_admin(), db=session,
        )
        assert resp["data"]["total"] == 2
        assert all(item["action"] == "login" and item["username"] == "u1" for item in resp["data"]["items"])

    @pytest.mark.asyncio
    async def test_non_admin_forbidden(self, session):
        with pytest.raises(HTTPException) as exc:
            await get_audit_logs_v2(
                page=1, page_size=50,
                current_user=SimpleNamespace(id=2, role="user", is_superuser=False), db=session,
            )
        assert exc.value.status_code == 403


def test_to_dict_created_at_none_branch():
    row = AuditLogV2(action="x")
    assert row.to_dict()["created_at"] is None
