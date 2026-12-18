"""接收记录数据域（F3）与 importer 预加载（F5）测试。

F3：GET /data-packages/received 原实现仅 require_admin、无组织过滤 —— 任意部门级
管理员可见全部组织的上报包元数据。现按「本组织 + 下级子树」过滤（未绑定组织的
管理员保持全部可见）。
F5：查询加 ``joinedload(DataPackage.importer)``，避免分页逐行懒加载 user（N+1）。
"""

from __future__ import annotations

from unittest.mock import Mock

import pytest
from sqlalchemy import event

from app.models.data_package import DataPackage
from app.models.organization import Organization
from app.models.user import User

BASE = "/api/v1/data-packages"


def _admin(org_id=None, uid=1):
    user = Mock()
    user.id = uid
    user.username = "admin"
    user.role = "admin"
    user.is_superuser = True
    user.is_active = True
    user.permissions_list = ["*"]
    user.organization_id = org_id
    return user


def _org(db, name, code, parent_id=None):
    org = Organization(name=name, code=code, is_active=True, parent_id=parent_id)
    db.add(org)
    db.commit()
    db.refresh(org)
    return org


def _pkg(db, org_id, code, **kwargs):
    pkg = DataPackage(
        package_code=code,
        org_id=org_id,
        file_path=f"/tmp/{code}.zip",
        file_name=f"{code}.zip",
        status=kwargs.pop("status", "imported"),
        type=kwargs.pop("type", "report"),
        version="1.0",
        record_count=1,
        data_types=["schools"],
        manifest={"org_code": "X"},
        **kwargs,
    )
    db.add(pkg)
    db.commit()
    db.refresh(pkg)
    return pkg


def _request_as(tc, user):
    """以指定当前用户发请求（临时覆盖 get_current_user，用完即还原）。"""
    from app.core.security import get_current_user

    tc.app.dependency_overrides[get_current_user] = lambda: user
    try:
        return tc.get(f"{BASE}/received")
    finally:
        tc.app.dependency_overrides.pop(get_current_user, None)


def test_bound_admin_only_sees_own_subtree(client_with_db):
    """绑定组织的管理员：只看本组织 + 下级子树的接收记录，看不到兄弟/其它组织。"""
    tc, db = client_with_db
    root = _org(db, "市局", "C100")
    child = _org(db, "县局", "C101", parent_id=root.id)
    other = _org(db, "邻市", "C200")
    # 手工补路径：get_subordinate_organizations 用 path 前缀匹配子树
    root.path = f"/{root.id}/"
    child.path = f"/{root.id}/{child.id}/"
    other.path = f"/{other.id}/"
    db.commit()
    _pkg(db, root.id, "PKG-ROOT")
    _pkg(db, child.id, "PKG-CHILD")
    _pkg(db, other.id, "PKG-OTHER")

    resp = _request_as(tc, _admin(root.id))
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    codes = {it["package_code"] for it in data["items"]}
    assert codes == {"PKG-ROOT", "PKG-CHILD"}
    assert data["total"] == 2


def test_unbound_admin_sees_all_orgs(client_with_db):
    """未绑定组织的管理员：保持不过滤（全部组织的接收记录）。"""
    tc, db = client_with_db
    org_a = _org(db, "市局甲", "C300")
    org_b = _org(db, "市局乙", "C301")
    _pkg(db, org_a.id, "PKG-A")
    _pkg(db, org_b.id, "PKG-B")

    resp = _request_as(tc, _admin(None))
    assert resp.status_code == 200, resp.text
    codes = {it["package_code"] for it in resp.json()["data"]["items"]}
    assert codes == {"PKG-A", "PKG-B"}


def test_received_preloads_importer_single_user_query(client_with_db):
    """F5：多行共享同一接收人时只查一次 users（原实现逐行懒加载 → N+1）。"""
    tc, db = client_with_db
    org = _org(db, "市局丙", "C400")
    importer = User(username="receiver", hashed_password="x", full_name="接收人甲", role="user")
    db.add(importer)
    db.commit()
    db.refresh(importer)
    _pkg(db, org.id, "PKG-I1", imported_by=importer.id)
    _pkg(db, org.id, "PKG-I2", imported_by=importer.id)

    engine = db.get_bind()
    user_queries = []

    def _before(conn, cursor, statement, parameters, context, executemany):
        if "users" in statement and statement.lstrip().upper().startswith("SELECT"):
            user_queries.append(statement)

    event.listen(engine, "before_cursor_execute", _before)
    try:
        resp = _request_as(tc, _admin(None))
    finally:
        event.remove(engine, "before_cursor_execute", _before)

    assert resp.status_code == 200, resp.text
    items = resp.json()["data"]["items"]
    assert {it["imported_by"] for it in items} == {"接收人甲"}
    assert len(user_queries) == 1


@pytest.mark.parametrize("org_id", [None, 1])
def test_received_requires_admin(client_with_db, org_id):
    """非管理员仍被 require_admin 拦在数据域判定之前（403）。"""
    tc, db = client_with_db
    org = _org(db, "市局丁", "C5" + str(org_id is None))
    _pkg(db, org.id, "PKG-SEC")
    viewer = Mock(id=9, username="v", role="viewer", is_superuser=False, is_active=True)
    viewer.organization_id = org_id
    resp = _request_as(tc, viewer)
    assert resp.status_code == 403
