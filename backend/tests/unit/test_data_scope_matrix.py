# -*- coding: utf-8 -*-
"""数据范围矩阵回归（T06 固化）：四入口 × 多角色/范围，禁止部门 admin 跨组织。"""

from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.data_permission import (
    apply_scope_filter,
    apply_scope_to_query,
    check_record_access,
    get_accessible_org_ids,
    has_unrestricted_data_scope,
)
from app.models.supported_village import SupportedVillage


def _user(role="user", *, is_superuser=False, data_scope=None, org=10, uid=1):
    return SimpleNamespace(
        id=uid, role=role, is_superuser=is_superuser,
        organization_id=org, data_scope=data_scope,
    )


ROLES = {
    "super_admin": (_user("super_admin", data_scope="all"), True),
    "is_superuser": (_user("user", is_superuser=True, data_scope="all"), True),
    "dept_admin_all": (_user("admin", data_scope="all"), False),
    "dept_admin": (_user("admin"), False),
    "regular_all": (_user("user", data_scope="all"), False),
    "regular_self": (_user("user", data_scope="self"), False),
    "admin_no_org": (_user("admin", org=None), False),
}


@pytest.fixture(scope="module")
def session():
    engine = create_engine("sqlite://")
    return sessionmaker(bind=engine)()


def _sql(query) -> str:
    return str(query.statement.compile(compile_kwargs={"literal_binds": True}))


@pytest.mark.parametrize("name", list(ROLES))
def test_has_unrestricted_only_true_admin(name):
    user, expected = ROLES[name]
    assert has_unrestricted_data_scope(user) is expected


@pytest.mark.parametrize("name,expected", [
    ("super_admin", True), ("is_superuser", True),
    ("dept_admin_all", False), ("dept_admin", False),
    ("regular_all", False), ("regular_self", False), ("admin_no_org", False),
])
def test_apply_scope_to_query_matrix(session, name, expected):
    user, _ = ROLES[name]
    query = session.query(SupportedVillage)
    sql = _sql(apply_scope_to_query(query, SupportedVillage, user))
    unrestricted = "WHERE" not in sql.upper()
    assert unrestricted is expected, f"{name}: {sql}"


@pytest.mark.parametrize("name,expected_unrestricted", [
    ("super_admin", True), ("is_superuser", True),
    ("dept_admin_all", False), ("dept_admin", False),
    ("regular_all", False), ("regular_self", False), ("admin_no_org", False),
])
def test_apply_scope_filter_matrix(session, name, expected_unrestricted):
    user, _ = ROLES[name]
    query = session.query(SupportedVillage)
    sql = _sql(apply_scope_filter(query, user, SupportedVillage))
    unrestricted = "WHERE" not in sql.upper()
    assert unrestricted is expected_unrestricted, f"{name}: {sql}"
    if not expected_unrestricted:
        # 部门 admin（含 data_scope=all）只能本组织或仅本人，绝不能无过滤
        assert ("organization_id" in sql) or ("created_by" in sql)
        if name in ("dept_admin_all", "dept_admin"):
            assert "organization_id IN (10)" in sql


@pytest.mark.parametrize("name,org10_c1,org10_c2,org20_c1", [
    ("super_admin", True, True, True),
    ("is_superuser", True, True, True),
    ("dept_admin_all", True, True, False),
    ("dept_admin", True, True, False),
    ("regular_all", True, False, True),
    ("regular_self", True, False, True),
    ("admin_no_org", True, False, True),
])
def test_check_record_access_matrix(name, org10_c1, org10_c2, org20_c1):
    user, _ = ROLES[name]
    r_org10_c1 = SimpleNamespace(organization_id=10, created_by=1)
    r_org10_c2 = SimpleNamespace(organization_id=10, created_by=2)
    r_org20_c1 = SimpleNamespace(organization_id=20, created_by=1)
    assert check_record_access(r_org10_c1, user) is org10_c1
    assert check_record_access(r_org10_c2, user) is org10_c2
    assert check_record_access(r_org20_c1, user) is org20_c1


@pytest.mark.parametrize("name,expected", [
    ("super_admin", None), ("is_superuser", None),
    ("dept_admin_all", [10]), ("dept_admin", [10]),
    ("regular_all", []), ("regular_self", []), ("admin_no_org", []),
])
def test_get_accessible_org_ids_matrix(name, expected):
    user, _ = ROLES[name]
    assert get_accessible_org_ids(user, db=None) == expected


def test_dept_admin_cannot_escape_org_via_any_entry(session):
    """同一账号在四入口口径一致：admin + data_scope=all 不得跨组织。"""
    user = _user("admin", data_scope="all", org=10)
    query = session.query(SupportedVillage)
    assert "organization_id = 10" in _sql(apply_scope_to_query(query, SupportedVillage, user))
    assert "organization_id IN (10)" in _sql(apply_scope_filter(query, user, SupportedVillage))
    assert check_record_access(SimpleNamespace(organization_id=20, created_by=1), user) is False
    assert get_accessible_org_ids(user, db=None) == [10]
