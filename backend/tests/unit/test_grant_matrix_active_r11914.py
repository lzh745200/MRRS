# -*- coding: utf-8 -*-
"""v1.19.14：单位授权矩阵启停（仅超管 + 二次确认 + 审计）与动作权威映射。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from app.api.v1 import org_grants as api
from app.core import action_guard_map as agm
from app.models.base import Base
from app.models.org_grant import OrgGrant
from app.models.organization import Organization
from app.models.system_config import SystemConfig
from app.services import effective_grant_service as egs

SUPER = SimpleNamespace(id=1, username="root", role="super_admin", is_superuser=True)
ADMIN = SimpleNamespace(id=2, username="admin", role="admin", is_superuser=False)
USER = SimpleNamespace(id=3, username="u", role="user", is_superuser=False)


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(
        engine,
        tables=[Organization.__table__, OrgGrant.__table__, SystemConfig.__table__],
    )
    session = sessionmaker(bind=engine)()
    egs.clear_cache()
    calls = {"work_log": [], "audit": []}
    monkeypatch.setattr(api, "write_work_log", lambda *a, **kw: calls["work_log"].append((a, kw)))
    monkeypatch.setattr(api, "assert_org_reachable", lambda *a, **kw: None)

    from app.utils.audit_logger import AuditLogger

    monkeypatch.setattr(
        AuditLogger, "log_safely", staticmethod(lambda **kw: calls["audit"].append(kw) or True)
    )
    try:
        yield session, calls
    finally:
        session.close()
        engine.dispose()
        egs.clear_cache()


def _org(session, code="C001", version=0, parent_id=None):
    org = Organization(name="某单位", code=code, grant_version=version, parent_id=parent_id)
    session.add(org)
    session.commit()
    session.refresh(org)
    return org


# ── effective_grant_service：停用标记 ──────────────────────────────────────


def test_suspended_key_and_service_flag(db):
    session, _calls = db
    org = _org(session, version=1)
    assert egs.suspended_config_key(org.id) == f"org_grant_suspended:{org.id}"
    assert egs.is_org_grant_suspended(session, org.id) is False
    session.add(SystemConfig(key=egs.suspended_config_key(org.id), value="1"))
    session.commit()
    assert egs.is_org_grant_suspended(session, org.id) is True


def test_suspended_org_matrix_is_inactive(db):
    session, _calls = db
    org = _org(session, version=2)
    session.add(OrgGrant(organization_id=org.id, module_key="projects", level="edit"))
    session.commit()
    assert egs.get_grant_matrix_for_org(session, org).active is True
    session.add(SystemConfig(key=egs.suspended_config_key(org.id), value="1"))
    session.commit()
    egs.clear_cache()
    matrix = egs.get_grant_matrix_for_org(session, org)
    assert matrix.active is False and matrix.levels == {}


def test_is_org_grant_suspended_swallows_db_error(caplog):
    class _BoomDB:
        def query(self, *_a, **_k):
            raise SQLAlchemyError("no such table: system_configs")

    with caplog.at_level("WARNING"):
        assert egs.is_org_grant_suspended(_BoomDB(), 1) is False


# ── org-grants 启停 API ────────────────────────────────────────────────────


class TestSetOrgGrantActive:
    def test_non_superuser_denied(self, db):
        session, _calls = db
        org = _org(session)
        with pytest.raises(HTTPException) as exc:
            api.set_org_grant_active(
                org.id, api.GrantActiveRequest(active=False), db=session, current_user=ADMIN
            )
        assert exc.value.status_code == 403

    def test_org_missing_404(self, db):
        session, _calls = db
        with pytest.raises(HTTPException) as exc:
            api.set_org_grant_active(
                99999, api.GrantActiveRequest(active=False), db=session, current_user=SUPER
            )
        assert exc.value.status_code == 404

    def test_suspend_then_resume_writes_audit_and_changes_state(self, db):
        session, calls = db
        org = _org(session, version=1)
        session.add(OrgGrant(organization_id=org.id, module_key="projects", level="edit"))
        session.commit()
        assert egs.get_grant_matrix_for_org(session, org).active is True

        # 第一次停用：落停用标记 → 矩阵 inactive → 审计 work_log + AuditLogger
        resp = api.set_org_grant_active(
            org.id, api.GrantActiveRequest(active=False), db=session, current_user=SUPER
        )
        data = resp["data"]
        assert data == {"organization_id": org.id, "active": False, "changed": True}
        assert egs.get_grant_matrix_for_org(session, org).active is False
        row = (
            session.query(SystemConfig)
            .filter(SystemConfig.key == egs.suspended_config_key(org.id))
            .first()
        )
        assert row is not None and row.value == "1"
        assert calls["work_log"] and calls["work_log"][-1][0][2] == "grant_active"
        assert calls["audit"] and calls["audit"][-1]["action"].value == "grant_matrix_toggle"

        # 重复停用：幂等，changed=False（走已有行分支）
        again = api.set_org_grant_active(
            org.id, api.GrantActiveRequest(active=False), db=session, current_user=SUPER
        )["data"]
        assert again["changed"] is False

        # 启用：删除标记 → 矩阵恢复 active
        resumed = api.set_org_grant_active(
            org.id, api.GrantActiveRequest(active=True), db=session, current_user=SUPER
        )["data"]
        assert resumed == {"organization_id": org.id, "active": True, "changed": True}
        assert egs.get_grant_matrix_for_org(session, org).active is True

        # 重复启用：无行可删 → changed=False
        resumed2 = api.set_org_grant_active(
            org.id, api.GrantActiveRequest(active=True), db=session, current_user=SUPER
        )["data"]
        assert resumed2["changed"] is False

    def test_audit_failure_does_not_block(self, db, monkeypatch):
        session, _calls = db
        org = _org(session)

        def boom(*_a, **_kw):
            raise ValueError("work log broken")

        monkeypatch.setattr(api, "write_work_log", boom)
        resp = api.set_org_grant_active(
            org.id, api.GrantActiveRequest(active=False), db=session, current_user=SUPER
        )
        assert resp["data"]["active"] is False


def test_set_org_grants_rejects_empty_matrix(db):
    session, _calls = db
    org = _org(session)
    with pytest.raises(HTTPException) as exc:
        api.set_org_grants(
            org.id, api.GrantSetRequest(grants={}), db=session, current_user=ADMIN
        )
    assert exc.value.status_code == 400
    assert "停用" in exc.value.detail


def test_active_route_requires_confirm_password_dependency():
    """启停路由必须挂二次确认依赖（X-Confirm-Password；缺失 428 / 错误 400）。"""
    from app.api.v1.deps import require_confirm_password

    route = next(
        r for r in api.router.routes if getattr(r, "path", "") == "/org-grants/{org_id}/active"
    )
    calls = [getattr(d, "call", None) for d in route.dependant.dependencies]
    assert require_confirm_password in calls


# ── 动作守卫权威映射（不从 edit 机械推导） ─────────────────────────────────


class TestAuthoritativeActionMap:
    def test_edit_derives_write_and_whitelisted_delete_only(self):
        assert agm.edit_derived_actions("villages") == ("write", "delete")
        assert agm.edit_derived_actions("system") == ("write",)
        assert agm.edit_derived_actions("users-orgs") == ("write",)
        assert agm.edit_derived_actions("roles") == ("write",)

    def test_manage_roles_never_derived(self):
        assert "manage_roles" in agm.NEVER_DERIVED_FROM_EDIT
        for module in list(agm.EDIT_ALLOWS_DELETE) + ["users-orgs", "roles", "system"]:
            assert "manage_roles" not in agm.edit_derived_actions(module)


@pytest.mark.asyncio
async def test_matrix_edit_does_not_grant_manage_roles(monkeypatch):
    """矩阵 edit 不得推导出 manage_roles；显式 RBAC 授予的 manage_roles 仍保留。"""
    from app.services import effective_permission_service as eps

    eps.clear_cache()

    async def fake_perms(self, user_id, db):
        # 显式授予 users-orgs:manage_roles 的场景
        return {"users-orgs:manage_roles"}, set()

    monkeypatch.setattr(
        "app.services.rbac_service.RBACService.get_user_permissions_with_restrictions",
        fake_perms,
    )
    matrix = egs.GrantMatrix(active=True, levels={"users-orgs": "edit", "projects": "edit"})
    monkeypatch.setattr(
        "app.services.effective_grant_service.get_grant_matrix", lambda _db, _u: matrix
    )
    monkeypatch.setattr(
        "app.api.v1.menus._get_user_accessible_menu_keys",
        lambda _u, _d, matrix=None: {"projects"},
    )
    user = SimpleNamespace(id=5, organization_id=1, organization=SimpleNamespace(grant_version=1))
    result = await eps.resolve(None, user)
    assert result.has("users-orgs:write")
    # 显式 RBAC 授予保留；但没有任何“由 edit 推导”的 manage_roles（只有原 RBAC 那条）
    assert result.has("users-orgs:manage_roles")
    actions = set(result.actions)
    actions.discard("users-orgs:manage_roles")
    assert not any(a.endswith(":manage_roles") for a in actions)

    # 仅 edit、无显式 RBAC manage_roles → 不出现 manage_roles
    async def empty_perms(self, user_id, db):
        return set(), set()

    monkeypatch.setattr(
        "app.services.rbac_service.RBACService.get_user_permissions_with_restrictions",
        empty_perms,
    )
    eps.clear_cache()
    result2 = await eps.resolve(None, user)
    assert "users-orgs:write" in result2.actions
    assert "users-orgs:manage_roles" not in result2.actions
    # 白名单外模块（projects? 在白名单 → delete 有；users-orgs 不在 → 无 delete）
    assert "users-orgs:delete" not in result2.actions


# ── 只读报告脚本 ───────────────────────────────────────────────────────────


def test_report_script_is_read_only_and_lists_active_orgs(tmp_path, capsys):
    import importlib.util
    from pathlib import Path

    script_path = Path(__file__).resolve().parents[3] / "scripts" / "report_grant_matrix_scope.py"
    spec = importlib.util.spec_from_file_location("report_grant_matrix_scope", script_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)

    db_path = tmp_path / "scope.db"
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(
        engine,
        tables=[Organization.__table__, OrgGrant.__table__, SystemConfig.__table__],
    )
    Session = sessionmaker(bind=engine)
    with Session() as s:
        root = Organization(name="甲单位", code="C001", grant_version=1)
        s.add(root)
        s.commit()
        child = Organization(name="乙单位", code="C002", grant_version=0, parent_id=root.id)
        s.add(child)
        s.commit()
        s.add(OrgGrant(organization_id=root.id, module_key="projects", level="edit"))
        s.add(OrgGrant(organization_id=root.id, module_key="funds", level="view"))
        s.commit()
        child_id, root_id = child.id, root.id
        # 被超管停用的单位不出现在激活清单
        other = Organization(name="丙单位", code="C003", grant_version=1)
        s.add(other)
        s.commit()
        s.add(SystemConfig(key=egs.suspended_config_key(other.id), value="1"))
        s.commit()
    engine.dispose()

    assert mod.main(["--db", str(db_path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["read_only"] is True
    assert payload["active_org_count"] == 2  # 甲（自身）与乙（继承甲）
    assert payload["suspended_org_count"] == 1
    by_id = {item["org_id"]: item for item in payload["active_orgs"]}
    assert set(by_id) == {root_id, child_id}
    assert by_id[root_id]["modules"]["edit"] == ["projects"]
    assert by_id[root_id]["modules"]["view"] == ["funds"]
    assert by_id[root_id]["enforce_would_block_modules"] == ["funds"]
    assert by_id[child_id]["modules"]["edit"] == ["projects"]  # 继承自父单位

    # 文本模式与错误路径
    assert mod.main(["--db", str(db_path)]) == 0
    text = capsys.readouterr().out
    assert "单位授权矩阵生效范围" in text and "C001" in text
    assert mod.main(["--db", str(tmp_path / "missing.db")]) == 2


def test_report_script_leaves_db_bytes_untouched_and_handles_space_hash_path(tmp_path, capsys):
    """只读报告：含空格/# 的库路径可正确打开，且运行前后库文件字节不变。"""
    import hashlib
    import importlib.util
    from pathlib import Path

    script_path = Path(__file__).resolve().parents[3] / "scripts" / "report_grant_matrix_scope.py"
    spec = importlib.util.spec_from_file_location("report_grant_matrix_scope2", script_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)

    folder = tmp_path / "report dir #1"
    folder.mkdir()
    db_path = folder / "scope db#a.sqlite"
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(
        engine,
        tables=[Organization.__table__, OrgGrant.__table__, SystemConfig.__table__],
    )
    with sessionmaker(bind=engine)() as s:
        org = Organization(name="甲单位", code="C001", grant_version=1)
        s.add(org)
        s.commit()
        s.add(OrgGrant(organization_id=org.id, module_key="projects", level="edit"))
        s.commit()
    engine.dispose()
    before = hashlib.sha256(db_path.read_bytes()).hexdigest()

    assert mod.main(["--db", str(db_path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["active_org_count"] == 1
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before


def test_get_org_grants_exposes_suspended_flag(db):
    """停用后 active=False 但显式矩阵仍在；GET 返回 suspended=True 以区分「未下发」。"""
    session, _calls = db
    org = _org(session, version=1)
    session.add(OrgGrant(organization_id=org.id, module_key="projects", level="edit"))
    session.commit()
    before = api.get_org_grants(org.id, db=session, current_user=SUPER)["data"]
    assert before["active"] is True and before["suspended"] is False

    api.set_org_grant_active(
        org.id, api.GrantActiveRequest(active=False), db=session,
        current_user=SUPER, _confirm=None,
    )
    after = api.get_org_grants(org.id, db=session, current_user=SUPER)["data"]
    assert after["active"] is False and after["suspended"] is True
    assert after["grants"] == {"projects": "edit"}
