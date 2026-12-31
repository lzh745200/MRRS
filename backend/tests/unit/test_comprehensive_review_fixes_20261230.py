"""2026-12-30 全面复核确认缺陷的定向回归测试。

覆盖：即时备份跨线程数据空间上下文与外部目录隔离、权限包机器码零 DB 会话、
审计 user_id 负缓存、经费生命周期 created_by/列表/详情口径一致与 quota_lock IDOR、
预算缺省 organization_id 与可编辑字段、经费统计 year/village_id 过滤、
上报列表富化与 /preview 样例、报表订阅 Schema 完整性与 format/output_format 同步。
"""
import asyncio
import importlib
import pkgutil
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.models as _models_pkg
from app.core.space_context import current_space, get_current_space_id
from app.models.base import Base

for _m in pkgutil.iter_modules(_models_pkg.__path__):
    importlib.import_module("app.models." + _m.name)


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def db() -> Session:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _user(db: Session, uid: int, username: str, *, role="user", org=1, full_name=None, super_flag=False):
    from app.models.user import User

    u = User(
        id=uid,
        username=username,
        full_name=full_name,
        email=f"u{uid}@example.test",
        hashed_password="not-a-real-hash",
        role=role,
        is_superuser=super_flag,
        is_active=True,
        organization_id=org,
    )
    db.add(u)
    return u


def _seed_base(db: Session):
    from app.models.organization import Organization

    db.add_all([
        Organization(id=1, name="甲单位", code="520101", level="level_1"),
        Organization(id=2, name="乙单位", code="520102", level="level_1"),
    ])
    users = {
        "admin1": _user(db, 10, "admin1", role="admin", org=1, full_name="甲管理员"),
        "admin1b": _user(db, 11, "admin1b", role="admin", org=1, full_name="甲二管理员"),
        "admin2": _user(db, 20, "admin2", role="admin", org=2, full_name="乙管理员"),
        "alice": _user(db, 1, "alice", role="user", org=1, full_name="张三"),
        "bob": _user(db, 2, "bob", role="user", org=1, full_name="李四"),
        "dup": _user(db, 3, "dup", role="user", org=1, full_name="张三"),
        "legacy": _user(db, 4, "legacy_user", role="user", org=1, full_name="王老五"),
    }
    db.flush()
    return users


# 1. immediate_backup 跨线程空间上下文与外部目录隔离


def test_immediate_backup_captures_non_default_space_outside_caller_context():
    import app.services.immediate_backup as ib

    sid = "sp_0123456789abcdef"
    captured = {}

    class FakeThread:
        def __init__(self, *a, **kw):
            captured["target"] = kw["target"]

        def start(self):
            pass

    seen_spaces = []

    class FakeCtx:
        def __enter__(self):
            seen_spaces.append(("db_ctx", get_current_space_id()))
            return SimpleNamespace(name="space-db")

        def __exit__(self, *args):
            return False

    svc = MagicMock()
    svc.create_backup.return_value = MagicMock()
    mk_svc = MagicMock(return_value=svc)

    def fake_get_config(key, default=None):
        seen_spaces.append(("get_config", get_current_space_id()))
        return "C:/shared-backups"

    fake_lock = MagicMock()
    fake_lock.acquire.return_value = True
    with patch.object(ib, "_triggered_once", fake_lock):
        with patch("app.services.immediate_backup.threading.Thread", FakeThread):
            with current_space(sid):
                assert ib.trigger_immediate_backup("非默认空间备份", delay=0) is True
            assert get_current_space_id() == "default"
            with patch("app.core.transaction.get_db_context", return_value=FakeCtx()):
                with patch("app.services.backup_service.BackupService", mk_svc):
                    with patch("app.services.system_config_service.get_config", side_effect=fake_get_config):
                        captured["target"]()

    assert len(seen_spaces) >= 2 and all(s == sid for _, s in seen_spaces)
    assert mk_svc.call_args.kwargs["backup_dir"].replace("\\", "/").endswith(f"shared-backups/{sid}")
    assert fake_lock.release.called


# 2. permission_package 机器码不建默认库 Session；audit 负缓存不固化


def test_permission_package_machine_code_without_session_local(monkeypatch):
    from app.api.v1 import permission_package as pp
    from app.services.machine_code_service import MachineCodeService

    def forbidden_session():
        raise AssertionError("机器码获取不应打开 SessionLocal")

    monkeypatch.setattr("app.core.database.SessionLocal", forbidden_session)
    monkeypatch.setattr(MachineCodeService, "get_machine_code", staticmethod(lambda: "MC-123"))
    assert pp._resolve_local_machine_code() == "MC-123"


def test_audit_lookup_user_id_does_not_cache_negative(monkeypatch):
    from app.core import audit_middleware as am

    key = "brand_new_user_xyz"
    am._USER_ID_CACHE.pop(key, None)
    session = MagicMock()
    q = session.query.return_value
    q.filter.return_value = q
    q.first.side_effect = [None, (77,)]
    monkeypatch.setattr("app.core.database.SessionLocal", lambda: session)
    try:
        assert am._lookup_user_id(key) is None
        assert key not in am._USER_ID_CACHE
        assert am._lookup_user_id(key) == 77
        assert am._USER_ID_CACHE[key] == 77
    finally:
        am._USER_ID_CACHE.pop(key, None)


# 3. 经费生命周期：归属、列表/详情口径一致、quota_lock IDOR


def test_lifecycle_identity_aliases_branches(db):
    from app.api.v1 import fund_lifecycle as fl

    u = _seed_base(db)["alice"]  # full_name=张三，另有 dup 同 full_name
    assert fl._creator_identity_aliases(u, db) == ["alice"]
    legacy_u = SimpleNamespace(username="legacy_user", full_name="王老五")
    assert fl._creator_identity_aliases(legacy_u, db) == ["legacy_user", "王老五"]
    assert fl._creator_identity_aliases(SimpleNamespace(username="x", full_name="   "), db) == ["x"]
    assert fl._creator_identity_aliases(SimpleNamespace(username="", full_name=""), db) == []
    assert fl._creator_identity_aliases(SimpleNamespace(username="u", full_name="u"), db) == ["u"]
    assert fl._creator_identity_aliases(SimpleNamespace(username="u", full_name="曾用名"), None) == ["u"]


def test_lifecycle_list_matches_detail_and_created_by_uses_username(db, monkeypatch):
    from app.api.v1 import fund_lifecycle as fl
    from app.models.fund_lifecycle import FundContract
    from app.models.project import Project

    users = _seed_base(db)
    p1 = Project(name="甲村项目", organization_id=1, created_by=2)
    p2 = Project(name="乙村项目", organization_id=2, created_by=20)
    db.add_all([p1, p2])
    db.flush()

    c_proj = FundContract(project_id=p1.id, contract_no="HT-P1", contract_name="项目挂载合同", created_by="bob", contract_amount=10)
    c_alice = FundContract(project_id=None, contract_no="HT-A", contract_name="alice独立合同", created_by="alice", contract_amount=5)
    c_bob = FundContract(project_id=None, contract_no="HT-B", contract_name="bob独立合同", created_by="bob", contract_amount=5)
    c_ambig = FundContract(project_id=None, contract_no="HT-AMB", contract_name="冲突姓名合同", created_by="张三", contract_amount=5)
    c_org2 = FundContract(project_id=None, contract_no="HT-B2", contract_name="乙单位独立合同", created_by="admin2", contract_amount=5)
    db.add_all([c_proj, c_alice, c_bob, c_ambig, c_org2])
    db.commit()

    res_admin = _run(fl.list_contracts(None, None, 1, 20, current_user=users["admin1"], db=db))
    ids_admin = {i["id"] for i in res_admin["data"]["items"]}
    assert ids_admin == {c_proj.id, c_alice.id, c_bob.id} and c_ambig.id not in ids_admin

    res_admin2 = _run(fl.list_contracts(None, None, 1, 20, current_user=users["admin2"], db=db))
    assert {i["id"] for i in res_admin2["data"]["items"]} == {c_org2.id}

    res_alice = _run(fl.list_contracts(None, None, 1, 20, current_user=users["alice"], db=db))
    ids_alice = {i["id"] for i in res_alice["data"]["items"]}
    assert c_alice.id in ids_alice and c_bob.id not in ids_alice and c_org2.id not in ids_alice
    with pytest.raises(HTTPException) as ei:
        fl._assert_standalone_record_access(c_ambig, users["alice"], db=db)
    assert ei.value.status_code == 403

    c_wlw = FundContract(project_id=None, contract_no="HT-WLW", contract_name="王老五历史", created_by="王老五", contract_amount=3)
    db.add(c_wlw)
    db.commit()
    res_legacy = _run(fl.list_contracts(None, None, 1, 20, current_user=users["legacy"], db=db))
    assert c_wlw.id in {i["id"] for i in res_legacy["data"]["items"]}
    super_ns = SimpleNamespace(role="super_admin", is_superuser=True, username="root", id=999)
    res_su = _run(fl.list_contracts(None, None, 1, 50, current_user=super_ns, db=db))
    assert len(res_su["data"]["items"]) >= 5

    payload = fl.ContractCreate(contract_no="HT-NEW", contract_name="新合同", contract_amount=1)
    created = _run(fl.create_contract(payload, current_user=users["alice"], db=db))
    assert db.get(FundContract, created["data"]["id"]).created_by == "alice"

    # _scope_lifecycle_records 的 db=None 与 admin 无 org / 空子树分支
    assert fl._scope_lifecycle_records(db.query(FundContract), FundContract, users["alice"], db=None) is not None
    no_org_admin = SimpleNamespace(role="admin", is_superuser=False, organization_id=None, username="na", id=88)
    assert fl._scope_lifecycle_records(db.query(FundContract), FundContract, no_org_admin, db=db) is not None
    monkeypatch.setattr("app.core.data_permission._get_org_subtree", lambda d, o: ([], {}))
    empty_sub_admin = SimpleNamespace(role="admin", is_superuser=False, organization_id=1, username="nb", id=89)
    assert fl._scope_lifecycle_records(db.query(FundContract), FundContract, empty_sub_admin, db=db) is not None


def test_quota_lock_standalone_cross_org_forbidden(db):
    from app.api.v1 import fund_lifecycle as fl
    from app.models.fund import Fund

    users = _seed_base(db)
    f_other = Fund(
        name="乙组织独立经费", code="F-B2", amount=100, allocated_amount=50,
        organization_id=2, project_id=None, budget_locked=True, status="approved",
    )
    f_own = Fund(
        name="甲组织独立经费", code="F-A1", amount=100, allocated_amount=50,
        organization_id=1, project_id=None, budget_locked=True, status="approved",
    )
    db.add_all([f_other, f_own])
    db.commit()

    with pytest.raises(HTTPException) as ei:
        _run(fl.quota_lock(f_other.id, current_user=users["admin1"], db=db))
    assert ei.value.status_code == 403

    ok = _run(fl.quota_lock(f_own.id, current_user=users["admin1"], db=db))
    assert ok["data"]["lock_implemented"] is False and ok["data"]["locked"] is False


# 4. 预算缺省 organization_id 与编辑字段


def test_budget_default_org_visible_to_colleague_and_editable_fields(db):
    from app.api.v1 import fund_budgets as fb

    users = _seed_base(db)
    created = _run(fb.create_budget(
        fb.BudgetCreate(year=2026, category="基建", budget_amount=100, used_amount=25, description="初版说明"),
        current_user=users["admin1"], db=db,
    ))
    assert created["organization_id"] == 1 and created["used_amount"] == 25.0

    listed = _run(fb.get_budgets(year=2026, category=None, village_id=None, current_user=users["admin1b"], db=db))
    assert created["id"] in {r["id"] for r in listed["data"]["items"]}

    updated = _run(fb.update_budget(
        created["id"],
        fb.BudgetUpdate(year=2027, category="教育", description="改后说明"),
        current_user=users["admin1b"], db=db,
    ))
    assert updated["year"] == 2027 and updated["category"] == "教育" and updated["description"] == "改后说明"
    assert updated["used_amount"] == 25.0

    su = SimpleNamespace(id=999, role="super_admin", is_superuser=True, organization_id=None, username="root")
    su_created = _run(fb.create_budget(
        fb.BudgetCreate(year=2028, category="全局", budget_amount=10),
        current_user=su, db=db,
    ))
    assert su_created["organization_id"] is None


# 5. 经费统计 year / village_id 参数真实生效且受数据域约束


def test_fund_stats_year_and_village_filters(db):
    from app.api.v1 import funds as fapi
    from app.models.fund import Fund

    from datetime import date

    users = _seed_base(db)
    db.add_all([
        Fund(name="f1", code="F1", date=date(2024, 5, 1), village_id=11, amount=100, allocated_amount=80, used_amount=40, organization_id=1, is_active=True),
        Fund(name="f2", code="F2", date=date(2025, 6, 1), village_id=12, amount=200, allocated_amount=100, used_amount=50, organization_id=1, is_active=True),
        Fund(name="f3", code="F3", date=date(2024, 7, 1), village_id=11, amount=900, allocated_amount=900, used_amount=900, organization_id=2, is_active=True),
    ])
    db.commit()
    u = users["admin1"]

    s1 = fapi.fund_stats_summary(None, None, 2024, 11, db=db, current_user=u)
    assert s1["data"]["total_count"] == 1 and s1["data"]["total_amount"] == 100.0
    s_all = fapi.fund_stats_summary(None, None, None, None, db=db, current_user=u)
    assert s_all["data"]["total_count"] == 2

    t1 = fapi.fund_stats_by_type(None, None, 2024, 11, db=db, current_user=u)
    assert sum(v["count"] for v in t1["data"].values()) == 1
    t2 = fapi.fund_stats_by_type(2020, 2026, None, None, db=db, current_user=u)
    assert sum(v["count"] for v in t2["data"].values()) == 2

    yc = fapi.fund_stats_yearly_comparison(2020, 2030, None, None, db=db, current_user=u)
    assert {row["year"] for row in yc["data"]} == {2024, 2025}
    yc_v = fapi.fund_stats_yearly_comparison(None, None, None, 11, db=db, current_user=u)
    assert {row["year"] for row in yc_v["data"]} == {2024}
    yc_y = fapi.fund_stats_yearly_comparison(None, None, 2024, None, db=db, current_user=u)
    assert [row["year"] for row in yc_y["data"]] == [2024]

    ur = fapi.fund_stats_utilization(None, None, 2025, 12, db=db, current_user=u)
    assert ur["data"]["total_planned_investment"] == 100.0 and ur["data"]["overall_utilization_rate"] == 50.0


# 6. 数据上报：Schema 空值、列表富化/筛选、preview 样例


def test_data_report_response_none_title_and_enrich_branches(db):
    from app.api.v1.data.data import data_reports as dr
    from app.models.data_package import DataPackage
    from app.models.data_report import DataReport
    from app.schemas.data_report import DataReportResponse
    from app.services.data_report_service import DataReportService

    _seed_base(db)
    r0 = DataReportResponse.model_validate(SimpleNamespace(
        id=1, report_code="R0", title=None, report_type=None, status="draft",
        source_org_id=None, target_org_id=None,
    ))
    assert r0.title == "" and r0.report_type == ""

    assert dr._enrich_report_items(db, []) == []

    pkg = DataPackage(package_code="PKG-ENR-1", org_id=2, file_name="p.zip", file_path="", data_types='["villages"]', record_count=7)
    db.add(pkg)
    db.flush()
    submitted_now = datetime.now(timezone.utc)
    rep = DataReport(report_code="RP-ENR-1", package_id=pkg.id, title="上报甲", report_type="monthly", source_org_id=2, target_org_id=1, status="submitted", submitted_at=submitted_now)
    rep_no_pkg = DataReport(report_code="RP-ENR-2", package_id=None, title="无包", report_type="monthly", source_org_id=2, target_org_id=1, status="submitted", submitted_at=submitted_now)
    rep_null_orgs = DataReport(report_code="RP-ENR-3", package_id=99999, title="空组织", report_type="monthly", source_org_id=99999, target_org_id=99998, status="draft")
    db.add_all([rep, rep_no_pkg, rep_null_orgs])
    db.commit()

    items = dr._enrich_report_items(db, [rep, rep_no_pkg, rep_null_orgs])
    by_code = {i["report_code"]: i for i in items}
    assert by_code["RP-ENR-1"]["package_code"] == "PKG-ENR-1"
    assert by_code["RP-ENR-1"]["data_types"] == ["villages"]
    assert by_code["RP-ENR-1"]["record_count"] == 7
    assert by_code["RP-ENR-1"]["source_org_name"] == "乙单位"
    assert by_code["RP-ENR-2"]["package_code"] is None
    assert by_code["RP-ENR-3"]["source_org_name"] is None

    svc = DataReportService(db)
    now = datetime.now(timezone.utc)
    target = SimpleNamespace(id=10, org_id=1, organization_id=1)
    got = _run(dr.list_received_reports(
        "submitted", 1, 20, target, svc, source_org_id=2,
        start_date=now - timedelta(days=1), end_date=now + timedelta(days=1),
    ))
    assert {i["report_code"] for i in got["data"]["items"]} == {"RP-ENR-1", "RP-ENR-2"}
    assert _run(dr.list_received_reports(None, 1, 20, target, svc, source_org_id=999, start_date=None, end_date=None))["data"]["total"] == 0
    assert _run(dr.list_received_reports(None, 1, 20, target, svc, source_org_id=None, start_date=now + timedelta(days=1), end_date=None))["data"]["total"] == 0
    assert _run(dr.list_received_reports(None, 1, 20, target, svc, source_org_id=None, start_date=None, end_date=now - timedelta(days=2)))["data"]["total"] == 0


def test_preview_data_report_includes_sample_preview(db, monkeypatch):
    from app.api.v1.data.data import data_reports as dr
    from app.models.data_package import DataPackage
    from app.models.data_report import DataReport
    from app.services.data_package_service import DataPackageService

    _seed_base(db)
    pkg = DataPackage(package_code="PKG-PREV-1", org_id=2, file_name="p.zip", file_path="/nonexistent/p.zip", data_types='["villages"]', record_count=2)
    db.add(pkg)
    db.flush()
    rep = DataReport(report_code="RP-PREV-1", package_id=pkg.id, title="预览", report_type="monthly", source_org_id=2, target_org_id=1, status="submitted")
    db.add(rep)
    db.commit()

    sample_item = SimpleNamespace(model_dump=lambda: {"data_type": "villages", "total": 1, "sample": [{"id": 1}], "columns": ["id"]})

    async def fake_preview(self, package_id):
        return [sample_item]

    monkeypatch.setattr(DataPackageService, "preview_package_data", fake_preview)
    service = SimpleNamespace(db=db, get_report=lambda rid: db.get(DataReport, rid))
    perm = MagicMock()
    res = _run(dr.preview_data_report(rep.id, current_user=SimpleNamespace(id=10, org_id=1), service=service, permission_service=perm))
    assert res["data"]["preview"] == [{"data_type": "villages", "total": 1, "sample": [{"id": 1}], "columns": ["id"]}]
    assert res["data"]["package"]["package_id"] == pkg.id


# 7. 报表订阅：HTTP response_model 不剥字段 + format/output_format 同步


def test_subscription_http_schema_and_format_sync(db):
    from fastapi.testclient import TestClient

    from app.api.v1.data.data import reports as rmod
    from app.core.database import get_db
    from app.core.security import get_current_user

    users = _seed_base(db)
    app = FastAPI()
    app.include_router(rmod.router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: users["admin1"]
    client = TestClient(app, raise_server_exceptions=False)
    base = "/reports/subscriptions"

    r1 = client.post(base, json={
        "name": "月报A", "report_type": "fund_analysis", "format": "excel",
        "frequency": "monthly", "send_day": 5, "send_time": "08:30", "year": 2025,
    })
    assert r1.status_code == 200, r1.text
    body1 = r1.json()
    assert body1["format"] == "xlsx" and body1["output_format"] == "xlsx"
    assert body1["send_day"] == 5 and body1["send_time"] == "08:30" and body1["year"] == 2025

    r2 = client.post(base, json={"name": "月报B", "report_type": "comprehensive", "output_format": "pdf", "frequency": "weekly"})
    assert r2.status_code == 200, r2.text
    assert r2.json()["format"] == "pdf" and r2.json()["output_format"] == "pdf"

    r3 = client.post(base, json={"name": "月报C", "report_type": "comprehensive", "frequency": "daily"})
    assert r3.status_code == 200, r3.text
    assert r3.json()["format"] == "xlsx" and r3.json()["output_format"] == "xlsx"

    u1 = client.put(f"{base}/{body1['id']}", json={
        "output_format": "excel", "village_ids": [1, 2], "include_sections": ["a"], "year": 2026, "report_type": "project_progress",
    })
    assert u1.status_code == 200, u1.text
    ub1 = u1.json()
    assert ub1["format"] == "xlsx" and ub1["output_format"] == "xlsx"
    assert ub1["village_ids"] == [1, 2] and ub1["include_sections"] == ["a"] and ub1["year"] == 2026
    assert ub1["report_type"] == "project_progress"

    u2 = client.put(f"{base}/{body1['id']}", json={"format": "pdf", "village_ids": [], "include_sections": []})
    assert u2.status_code == 200, u2.text
    assert u2.json()["format"] == "pdf" and u2.json()["output_format"] == "pdf"
    assert u2.json()["village_ids"] is None and u2.json()["include_sections"] is None

    u3 = client.put(f"{base}/{body1['id']}", json={"year": 2024, "format": None})
    assert u3.status_code == 200, u3.text
    assert u3.json()["format"] == "pdf" and u3.json()["year"] == 2024

    u4 = client.put(f"{base}/{body1['id']}", json={"output_format": None, "name": None, "report_type": None, "frequency": None})
    assert u4.status_code == 200, u4.text
    assert u4.json()["format"] == "pdf" and u4.json()["name"] == "月报A"
