"""app.api.v1.auth.rbac 覆盖率攻坚测试

模块现状：既有 test_rbac_* 针对 services.rbac_service / models.rbac，
本文件补齐 api 层 rbac.py 全部端点分支（92 缺口行）。

策略：
- require_admin() 返回的闭包依赖 get_current_active_user，
  覆盖后者即可让真实管理员校验逻辑执行（顺带覆盖 security.py 检查器）。
- TransactionManager.transaction 以 contextmanager 替换，yield 可控 mock 会话。
- rbac_service 以 MagicMock + AsyncMock 注入。
"""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import app.api.v1.auth.rbac as rbac_mod
from app.core.database import get_db
from app.core.security import get_current_active_user, get_current_user
from app.services.rbac_service import Permission


# ==================== 公共设施 ====================


def _user(uid=1, role="admin", is_superuser=None, organization_id=1):
    if is_superuser is None:
        is_superuser = role == "admin"
    return SimpleNamespace(
        id=uid,
        role=role,
        username="u",
        is_superuser=is_superuser,
        organization_id=organization_id,
    )


def _q(**kw):
    q = MagicMock()
    for attr in ("filter", "order_by", "offset", "limit", "join", "options", "group_by"):
        getattr(q, attr).return_value = q
    q.delete.return_value = 0
    q.scalar.return_value = kw.get("scalar")
    q.first.return_value = kw.get("first")
    q.all.return_value = kw.get("all", [])
    return q


def _db_with(queries):
    db = MagicMock()
    db.query = MagicMock(side_effect=list(queries))
    return db


@pytest.fixture
def rbac_client():
    from app.main import app

    original = app.dependency_overrides.copy()
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides = original


def _as_user(client, user):
    """注入登录用户；管理员检查器走真实 _admin_checker 逻辑"""
    client.app.dependency_overrides[get_current_user] = lambda: user
    client.app.dependency_overrides[get_current_active_user] = lambda: user


def _use_db(client, db):
    client.app.dependency_overrides[get_db] = lambda: db


def _tx(sess):
    @contextmanager
    def _fake(db):
        yield sess

    return patch.object(rbac_mod.TransactionManager, "transaction", _fake)


def _svc_patch(**methods):
    svc = MagicMock()
    for name, ret in methods.items():
        setattr(svc, name, AsyncMock(return_value=ret))
    return patch.object(rbac_mod, "rbac_service", svc), svc


# ==================== POST /rbac/check ====================


class TestCheckPermission:
    def test_check(self, rbac_client):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        p, svc = _svc_patch(check_permission=True)
        with p:
            resp = rbac_client.post("/api/v1/rbac/check", json={"permission": "user:read"})
        assert resp.status_code == 200
        data = resp.json()
        assert data == {
            "code": 200,
            "message": "success",
            "success": True,
            "has_permission": True,
            "permission": "user:read",
            "user_id": "1",
        }
        svc.check_permission.assert_awaited_once()

    def test_check_commits_access_log(self, rbac_client):
        _as_user(rbac_client, _user())
        db = MagicMock()
        _use_db(rbac_client, db)
        p, _ = _svc_patch(check_permission=True)
        with p:
            resp = rbac_client.post("/api/v1/rbac/check", json={"permission": "user:read"})
        assert resp.status_code == 200
        db.commit.assert_called_once()

    def test_check_commit_failure_does_not_break_response(self, rbac_client):
        from sqlalchemy.exc import SQLAlchemyError

        _as_user(rbac_client, _user())
        db = MagicMock()
        # db.commit 的数据库类失败（safe_commit 原样重抛）不得影响权限判定响应
        db.commit.side_effect = SQLAlchemyError("disk full")
        _use_db(rbac_client, db)
        p, _ = _svc_patch(check_permission=False)
        with p:
            resp = rbac_client.post("/api/v1/rbac/check", json={"permission": "user:read"})
        assert resp.status_code == 200
        assert resp.json()["has_permission"] is False
        db.rollback.assert_called_once()


# ==================== GET /rbac/user/{uid}/permissions|roles ====================


class TestUserPermissionsAndRoles:
    def test_permissions_self(self, rbac_client):
        _as_user(rbac_client, _user(uid=1, role="viewer"))
        _use_db(rbac_client, MagicMock())
        p, _ = _svc_patch(get_user_permissions={"user:read"}, get_user_roles=[{"name": "普通"}])
        with p:
            resp = rbac_client.get("/api/v1/rbac/user/1/permissions")
        assert resp.status_code == 200
        data = resp.json()
        assert data["user_id"] == "1"
        assert data["permissions"] == ["user:read"]
        assert data["roles"] == [{"name": "普通"}]

    def test_permissions_admin_views_other(self, rbac_client):
        _as_user(rbac_client, _user(uid=1, role="admin"))
        _use_db(rbac_client, MagicMock())
        p, _ = _svc_patch(get_user_permissions=set(), get_user_roles=[])
        with p:
            resp = rbac_client.get("/api/v1/rbac/user/2/permissions")
        assert resp.status_code == 200

    def test_permissions_forbidden_for_other(self, rbac_client):
        _as_user(rbac_client, _user(uid=1, role="viewer"))
        resp = rbac_client.get("/api/v1/rbac/user/2/permissions")
        assert resp.status_code == 403

    def test_roles_success(self, rbac_client):
        _as_user(rbac_client, _user(uid=1))
        _use_db(rbac_client, MagicMock())
        p, _ = _svc_patch(get_user_roles=[{"name": "管理员"}])
        with p:
            resp = rbac_client.get("/api/v1/rbac/user/1/roles")
        assert resp.status_code == 200
        assert resp.json() == {
            "code": 200,
            "message": "success",
            "success": True,
            "data": [{"name": "管理员"}],
            "count": 1,
        }

    def test_roles_forbidden_for_other(self, rbac_client):
        _as_user(rbac_client, _user(uid=1, role="viewer"))
        resp = rbac_client.get("/api/v1/rbac/user/2/roles")
        assert resp.status_code == 403


# ==================== 角色 CRUD ====================


class TestRoleCrud:
    def test_create_role(self, rbac_client):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        sess = MagicMock()
        p, svc = _svc_patch(create_role="role-1")
        with p, _tx(sess):
            resp = rbac_client.post(
                "/api/v1/rbac/roles",
                json={"name": "审计员", "description": "d", "permissions": ["user:read"], "is_system": False},
            )
        assert resp.status_code == 200
        assert resp.json()["role_id"] == "role-1"
        assert "审计员" in resp.json()["message"]
        svc.create_role.assert_awaited_once()

    def test_create_role_non_admin_403(self, rbac_client):
        _as_user(rbac_client, _user(role="viewer"))
        resp = rbac_client.post(
            "/api/v1/rbac/roles",
            json={"name": "x", "description": "d", "permissions": []},
        )
        assert resp.status_code == 403

    def test_list_roles(self, rbac_client):
        _as_user(rbac_client, _user())
        r1, r2 = MagicMock(), MagicMock()
        r1.to_dict.return_value = {"id": "r1"}
        r2.to_dict.return_value = {"id": "r2"}
        _use_db(rbac_client, _db_with([_q(scalar=2), _q(all=[r1, r2])]))
        resp = rbac_client.get("/api/v1/rbac/roles?skip=0&limit=50")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 2
        assert data["data"] == [{"id": "r1"}, {"id": "r2"}]

    def test_get_role_found(self, rbac_client):
        _as_user(rbac_client, _user())
        role = MagicMock()
        role.to_dict.return_value = {"id": "r1", "name": "管理员"}
        _use_db(rbac_client, _db_with([_q(first=role), _q(all=[("user:read",), ("user:write",)])]))
        resp = rbac_client.get("/api/v1/rbac/roles/r1")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["permissions"] == ["user:read", "user:write"]

    def test_get_role_not_found(self, rbac_client):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, _db_with([_q(first=None)]))
        resp = rbac_client.get("/api/v1/rbac/roles/ghost")
        assert resp.status_code == 404
        # R28-M17 契约订正：原实现返回裸 JSON {"error": "角色不存在"}（既非本仓
        # 信封，也与同文件 update_role/delete_role 的 HTTPException(detail=str)
        # 不一致，前端 _extractServerMessage 读不到）。现统一为 HTTPException
        # → FastAPI 默认 {"detail": "角色不存在"}，与兄弟端点同形。
        assert resp.json()["detail"] == "角色不存在"

    def test_update_role_full(self, rbac_client):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        role = MagicMock()
        sess = _db_with([_q(first=role), _q()])  # 角色查询 + RolePermission 删除链
        with _tx(sess):
            resp = rbac_client.put(
                "/api/v1/rbac/roles/r1",
                json={"name": "新名", "description": "d2", "is_active": False, "permissions": ["a", "b"]},
            )
        assert resp.status_code == 200
        assert role.name == "新名"
        assert role.description == "d2"
        assert role.is_active is False
        assert sess.add.call_count == 2
        sess.flush.assert_called_once()
        sess.refresh.assert_called_once_with(role)
        assert "新名" in resp.json()["message"]

    def test_update_role_not_found(self, rbac_client):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        with _tx(_db_with([_q(first=None)])):
            resp = rbac_client.put("/api/v1/rbac/roles/ghost", json={"name": "x"})
        assert resp.status_code == 404

    def test_delete_role_success(self, rbac_client):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        role = MagicMock()
        role.is_system = False
        role.name = "临时"
        sess = _db_with([_q(first=role)])
        with _tx(sess):
            resp = rbac_client.delete("/api/v1/rbac/roles/r1")
        assert resp.status_code == 200
        sess.delete.assert_called_once_with(role)
        assert "临时" in resp.json()["message"]

    def test_delete_role_not_found(self, rbac_client):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        with _tx(_db_with([_q(first=None)])):
            resp = rbac_client.delete("/api/v1/rbac/roles/ghost")
        assert resp.status_code == 404

    def test_delete_system_role_rejected(self, rbac_client):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        role = MagicMock()
        role.is_system = True
        with _tx(_db_with([_q(first=role)])):
            resp = rbac_client.delete("/api/v1/rbac/roles/sys")
        assert resp.status_code == 400

    def test_get_role_users(self, rbac_client):
        _as_user(rbac_client, _user())
        row = SimpleNamespace(id=1, username="zhang", full_name="张三", email="zhang@example.com", role="admin", is_active=True)
        _use_db(rbac_client, _db_with([_q(all=[row])]))
        resp = rbac_client.get("/api/v1/rbac/roles/r1/users")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 1
        assert data["data"][0]["username"] == "zhang"
        # email 现随 full_name 一并返回（角色关联用户弹窗的"邮箱"列需要）
        assert data["data"][0]["email"] == "zhang@example.com"


# ==================== 权限分配 ====================


class TestAssignAndRevoke:
    def test_assign_newly_granted(self, rbac_client):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        p, svc = _svc_patch(assign_role={"success": True, "newly_granted": True})
        with p, _tx(MagicMock()):
            resp = rbac_client.post(
                "/api/v1/rbac/assign/role",
                json={"user_id": 2, "role_id": "r1", "expires_at": "2026-12-31T00:00:00"},
            )
        assert resp.status_code == 200
        assert resp.json()["newly_granted"] is True
        assert "已完成分配" in resp.json()["message"]
        # expires_at 被转为 isoformat 字符串
        assert svc.assign_role.await_args.kwargs["expires_at"] == "2026-12-31T00:00:00"

    def test_assign_already_exists(self, rbac_client):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        p, _ = _svc_patch(assign_role={"success": True, "newly_granted": False})
        with p, _tx(MagicMock()):
            resp = rbac_client.post("/api/v1/rbac/assign/role", json={"user_id": 2, "role_id": "r1"})
        assert resp.status_code == 200
        assert "无需操作" in resp.json()["message"]

    def test_assign_failure_400(self, rbac_client):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        p, _ = _svc_patch(assign_role={"success": False})
        with p, _tx(MagicMock()):
            resp = rbac_client.post("/api/v1/rbac/assign/role", json={"user_id": 2, "role_id": "r1"})
        assert resp.status_code == 400

    def test_revoke_role_success(self, rbac_client):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        p, _ = _svc_patch(revoke_role=True)
        with p, _tx(MagicMock()):
            resp = rbac_client.request("DELETE", "/api/v1/rbac/revoke/role", json={"user_id": 2, "role_id": "r1"})
        assert resp.status_code == 200
        assert "撤销成功" in resp.json()["message"]

    def test_revoke_role_failure_400(self, rbac_client):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        p, _ = _svc_patch(revoke_role=False)
        with p, _tx(MagicMock()):
            resp = rbac_client.request("DELETE", "/api/v1/rbac/revoke/role", json={"user_id": 2, "role_id": "r1"})
        assert resp.status_code == 400

    def test_grant_permission_with_skipped(self, rbac_client):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        p, _ = _svc_patch(grant_permissions_batch={"granted": ["a"], "skipped": ["b"], "failed": []})
        with p, _tx(MagicMock()):
            resp = rbac_client.post(
                "/api/v1/rbac/grant/permission",
                json={"user_id": 2, "permissions": ["a", "b"], "expires_at": "2026-12-31T00:00:00"},
            )
        assert resp.status_code == 200
        msg = resp.json()["message"]
        assert "新增 1" in msg and "跳过(已存在) 1" in msg

    def test_grant_permission_no_skipped(self, rbac_client):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        p, _ = _svc_patch(grant_permissions_batch={"granted": ["a"], "skipped": [], "failed": []})
        with p, _tx(MagicMock()):
            resp = rbac_client.post("/api/v1/rbac/grant/permission", json={"user_id": 2, "permissions": ["a"]})
        assert "跳过" not in resp.json()["message"]

    def test_revoke_permission_all_success(self, rbac_client):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        p, _ = _svc_patch(revoke_permissions_batch=(["a"], []))
        with p, _tx(MagicMock()):
            resp = rbac_client.post("/api/v1/rbac/revoke/permission", json={"user_id": 2, "permissions": ["a"]})
        data = resp.json()
        assert data["success"] is True
        assert data["revoked"] == ["a"]

    def test_revoke_permission_with_failed(self, rbac_client):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        p, _ = _svc_patch(revoke_permissions_batch=([], ["x"]))
        with p, _tx(MagicMock()):
            resp = rbac_client.post("/api/v1/rbac/revoke/permission", json={"user_id": 2, "permissions": ["x"]})
        assert resp.json()["success"] is False

    def test_save_permissions_full_message(self, rbac_client):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        p, _ = _svc_patch(save_permissions={"granted": ["a"], "revoked": ["b"], "skipped": ["c"]})
        with p, _tx(MagicMock()):
            resp = rbac_client.post(
                "/api/v1/rbac/save-permissions",
                json={"user_id": 2, "permissions": ["a"], "expires_at": "2026-12-31T00:00:00"},
            )
        msg = resp.json()["message"]
        assert "授予 1" in msg and "撤销 1" in msg and "跳过(已存在) 1" in msg

    def test_save_permissions_minimal_message(self, rbac_client):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        p, _ = _svc_patch(save_permissions={"granted": ["a"], "revoked": [], "skipped": []})
        with p, _tx(MagicMock()):
            resp = rbac_client.post("/api/v1/rbac/save-permissions", json={"user_id": 2, "permissions": ["a"]})
        msg = resp.json()["message"]
        assert "撤销" not in msg and "跳过" not in msg


class TestRbacOrgAndSuperuserGuards:
    """R1：角色定义仅超管可改；用户定向写路由非超管须同组织（fail-closed）。"""

    @staticmethod
    def _db_with_target(org_id):
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
            organization_id=org_id
        )
        return db

    @pytest.mark.parametrize(
        "method,path,body",
        [
            ("post", "/api/v1/rbac/roles", {"name": "x", "description": "d", "permissions": []}),
            ("put", "/api/v1/rbac/roles/r1", {"name": "x"}),
            ("delete", "/api/v1/rbac/roles/r1", None),
        ],
    )
    def test_role_definition_writes_require_superuser(self, rbac_client, method, path, body):
        _as_user(rbac_client, _user(role="admin", is_superuser=False))
        req = getattr(rbac_client, method)
        resp = req(path, json=body) if body is not None else req(path)
        assert resp.status_code == 403
        assert "超级管理员" in resp.json()["detail"]

    def test_assign_same_org_non_super_admin_allowed(self, rbac_client):
        _as_user(rbac_client, _user(role="admin", is_superuser=False, organization_id=1))
        db = self._db_with_target(1)
        _use_db(rbac_client, db)
        p, svc = _svc_patch(assign_role={"success": True, "newly_granted": True})
        with p, _tx(MagicMock()):
            resp = rbac_client.post(
                "/api/v1/rbac/assign/role", json={"user_id": 2, "role_id": "r1"}
            )
        assert resp.status_code == 200
        svc.assign_role.assert_awaited_once()
        db.query.assert_called_once()

    def test_assign_cross_org_denied_before_service(self, rbac_client):
        _as_user(rbac_client, _user(role="admin", is_superuser=False, organization_id=1))
        _use_db(rbac_client, self._db_with_target(2))
        p, svc = _svc_patch(assign_role={"success": True, "newly_granted": True})
        with p:
            resp = rbac_client.post(
                "/api/v1/rbac/assign/role", json={"user_id": 2, "role_id": "r1"}
            )
        assert resp.status_code == 403
        svc.assign_role.assert_not_awaited()

    def test_target_missing_denied(self, rbac_client):
        _as_user(rbac_client, _user(role="admin", is_superuser=False, organization_id=1))
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = None
        _use_db(rbac_client, db)
        p, svc = _svc_patch(assign_role={"success": True, "newly_granted": True})
        with p:
            resp = rbac_client.post(
                "/api/v1/rbac/assign/role", json={"user_id": 2, "role_id": "r1"}
            )
        assert resp.status_code == 403
        svc.assign_role.assert_not_awaited()

    def test_target_without_organization_denied(self, rbac_client):
        _as_user(rbac_client, _user(role="admin", is_superuser=False, organization_id=1))
        _use_db(rbac_client, self._db_with_target(None))
        p, svc = _svc_patch(assign_role={"success": True, "newly_granted": True})
        with p:
            resp = rbac_client.post(
                "/api/v1/rbac/assign/role", json={"user_id": 2, "role_id": "r1"}
            )
        assert resp.status_code == 403
        svc.assign_role.assert_not_awaited()

    def test_operator_without_organization_denied_without_query(self, rbac_client):
        _as_user(rbac_client, _user(role="admin", is_superuser=False, organization_id=None))
        db = MagicMock()
        _use_db(rbac_client, db)
        p, svc = _svc_patch(assign_role={"success": True, "newly_granted": True})
        with p:
            resp = rbac_client.post(
                "/api/v1/rbac/assign/role", json={"user_id": 2, "role_id": "r1"}
            )
        assert resp.status_code == 403
        db.query.assert_not_called()
        svc.assign_role.assert_not_awaited()

    @pytest.mark.parametrize(
        "method,path,body",
        [
            ("post", "/api/v1/rbac/assign/role", {"user_id": 2, "role_id": "r1"}),
            ("delete", "/api/v1/rbac/revoke/role", {"user_id": 2, "role_id": "r1"}),
            ("post", "/api/v1/rbac/grant/permission", {"user_id": 2, "permissions": ["a"]}),
            ("post", "/api/v1/rbac/revoke/permission", {"user_id": 2, "permissions": ["a"]}),
            ("post", "/api/v1/rbac/save-permissions", {"user_id": 2, "permissions": ["a"]}),
        ],
    )
    def test_all_user_targeted_writes_reject_cross_org(self, rbac_client, method, path, body):
        _as_user(rbac_client, _user(role="admin", is_superuser=False, organization_id=1))
        _use_db(rbac_client, self._db_with_target(2))
        p, svc = _svc_patch(
            revoke_role=True,
            grant_permissions_batch={"granted": [], "skipped": [], "failed": []},
            revoke_permissions_batch=([], []),
            save_permissions={"granted": [], "revoked": [], "skipped": []},
        )
        with p:
            resp = rbac_client.request(method.upper(), path, json=body)
        assert resp.status_code == 403
        for name in (
            "assign_role",
            "revoke_role",
            "grant_permissions_batch",
            "revoke_permissions_batch",
            "save_permissions",
        ):
            getattr(svc, name).assert_not_called()


# ==================== 权限列表 / 前端专用 ====================


class TestPermissionLists:
    def test_list_permissions(self, rbac_client):
        _as_user(rbac_client, _user())
        resp = rbac_client.get("/api/v1/rbac/permissions")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == len(Permission)
        assert data["success"] is True
        assert isinstance(data["categories"], dict) and data["categories"]


# ==================== 系统保留角色名/编码（2026-11-28） ====================


class TestReservedRoleNames:
    """RBAC 自建角色不得占用四个系统角色值，避免与 users.role 语义混淆。"""

    @pytest.mark.parametrize(
        "reserved", ["super_admin", "admin", "user", "viewer", "ADMIN", " User "]
    )
    def test_create_role_rejects_system_role_name(self, rbac_client, reserved):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        resp = rbac_client.post(
            "/api/v1/rbac/roles",
            json={
                "name": reserved,
                "description": "d",
                "permissions": [],
                "is_system": False,
            },
        )
        assert resp.status_code == 400, resp.text[:300]
        detail = resp.json()["detail"]
        assert "系统内置" in detail or "保留" in detail, detail

    @pytest.mark.parametrize("reserved", ["super_admin", "admin", "user", "viewer"])
    def test_create_role_rejects_system_role_code(self, rbac_client, reserved):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        resp = rbac_client.post(
            "/api/v1/rbac/roles",
            json={
                "name": "审计员",
                "code": reserved,
                "description": "d",
                "permissions": [],
                "is_system": False,
            },
        )
        assert resp.status_code == 400, resp.text[:300]
        detail = resp.json()["detail"]
        assert "系统内置" in detail or "保留" in detail, detail

    def test_update_role_rejects_reserved_name(self, rbac_client):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        resp = rbac_client.put("/api/v1/rbac/roles/7", json={"name": "admin"})
        assert resp.status_code == 400, resp.text[:300]
        detail = resp.json()["detail"]
        assert "系统内置" in detail or "保留" in detail, detail

    def test_update_role_rejects_reserved_code(self, rbac_client):
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        resp = rbac_client.put("/api/v1/rbac/roles/7", json={"code": "SUPER_ADMIN"})
        assert resp.status_code == 400, resp.text[:300]
        detail = resp.json()["detail"]
        assert "系统内置" in detail or "保留" in detail, detail

    def test_update_system_role_keeps_reserved_name_allowed(self, rbac_client):
        """系统角色保留名未变更时，仍可更新描述等非权限字段。"""
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        role = MagicMock()
        role.is_system = True
        role.name = "admin"
        role.code = "ADMIN"
        role.description = "old"
        sess = _db_with([_q(first=role), _q()])
        with _tx(sess):
            resp = rbac_client.put(
                "/api/v1/rbac/roles/7",
                json={"name": "admin", "code": "admin", "description": "系统管理员"},
            )
        assert resp.status_code == 200, resp.text[:300]
        assert role.description == "系统管理员"

    def test_update_system_role_rejects_permission_matrix_change(self, rbac_client):
        """系统内置角色的权限矩阵不允许被任何 admin 改写。"""
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        role = MagicMock()
        role.is_system = True
        role.name = "admin"
        role.code = "ADMIN"
        sess = _db_with([_q(first=role), _q()])
        with _tx(sess):
            resp = rbac_client.put("/api/v1/rbac/roles/7", json={"permissions": ["user:read"]})
        assert resp.status_code == 400, resp.text[:300]
        assert "权限不可修改" in resp.json()["detail"]

    def test_update_system_role_rejects_deactivate(self, rbac_client):
        """系统内置角色不允许被停用（会让所有引用账号同时失去该角色）。"""
        _as_user(rbac_client, _user())
        _use_db(rbac_client, MagicMock())
        role = MagicMock()
        role.is_system = True
        role.name = "admin"
        role.code = "ADMIN"
        sess = _db_with([_q(first=role), _q()])
        with _tx(sess):
            resp = rbac_client.put("/api/v1/rbac/roles/7", json={"is_active": False})
        assert resp.status_code == 400, resp.text[:300]
        assert "不可停用" in resp.json()["detail"]

