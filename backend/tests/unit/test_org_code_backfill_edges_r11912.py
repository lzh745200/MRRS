"""补测 org_code_backfill_service 的剩余行/分支覆盖（v1.19.12 验收）。

覆盖旧测试未命中的分支：``_json_value`` 的 datetime/回退路径、``_table_names``
探测失败、``_build_pending_package`` 三类名称证据、``_owners_index`` 的空 owner key
与别名归一 key、``_package_group_evidence`` 的跨包冲突/重复名去重、
``_read_organization_code`` 无行、``OrgCodeBackfillResult.to_dict`` 以及
``run_org_code_backfill`` 的 ``conditional_update_skipped`` 补偿分支。
"""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import text

from app.services import org_code_backfill_service as backfill
from tests.unit.test_org_code_backfill import (  # noqa: F401 - 复用夹具与构造器
    _add_export,
    _add_org,
    _pending,
    _rows,
    db_engine,
)


def test_json_value_variants():
    assert backfill._json_value(None) is None
    assert backfill._json_value("x") == "x"
    assert backfill._json_value(3) == 3
    assert backfill._json_value(1.5) == 1.5
    assert backfill._json_value(True) is True
    assert backfill._json_value(datetime(2026, 12, 24, 8, 30, 0)) == "2026-12-24T08:30:00"

    class Weird:
        def __str__(self) -> str:
            return "weird-value"

    assert backfill._json_value(Weird()) == "weird-value"


def test_pending_package_to_dict_serializes_datetime_and_fallback():
    stamp = datetime(2026, 12, 24, 9, 0, 0)
    weird = object()
    package = backfill.PendingAccountPackage(
        package_id="p1",
        target_org_code="522725",
        organization_name="甲县",
        name_candidates=("甲县",),
        name_problem=None,
        state="active",
        issued_at=stamp,
        expires_at=weird,
    )

    payload = package.to_dict()

    assert payload["issued_at"] == "2026-12-24T09:00:00"
    assert payload["expires_at"] == str(weird)
    assert payload["name_candidates"] == ["甲县"]
    assert payload["name_problem"] is None


def test_table_names_returns_empty_set_when_inspect_fails(monkeypatch):
    def boom(_connection):
        raise RuntimeError("inspect failed")

    monkeypatch.setattr(backfill, "sa_inspect", boom)

    assert backfill._table_names(object()) == set()
    assert backfill.has_organizations_table(object()) is False


def test_load_pending_account_packages_classifies_name_problems(db_engine):
    engine = db_engine
    with engine.begin() as connection:
        _add_export(connection, "p-no-name", "522725", meta="{}")
        _add_export(connection, "p-two-names", "522726", meta={"organization_names": ["甲县", "乙县"]})
        _add_export(connection, "p-single-name", "522727", meta={"organization_name": "丙县"})
        connection.execute(
            text("UPDATE account_package_exports SET state = '' WHERE package_id = 'p-no-name'")
        )
        connection.execute(
            text(
                "UPDATE account_package_exports SET target_org_code = '   ' "
                "WHERE package_id = 'p-single-name'"
            )
        )

    with engine.connect() as connection:
        packages = backfill.load_pending_account_packages(connection)

    by_id = {item.package_id: item for item in packages}
    missing = by_id["p-no-name"]
    assert missing.name_problem == "missing_target_name"
    assert missing.organization_name is None
    assert missing.name_candidates == ()
    assert missing.state is None

    two_names = by_id["p-two-names"]
    assert two_names.name_problem == "conflicting_target_names"
    assert two_names.organization_name is None
    assert two_names.name_candidates == ("甲县", "乙县")
    assert two_names.state == "active"

    single = by_id["p-single-name"]
    assert single.name_problem is None
    assert single.organization_name == "丙县"
    assert single.name_candidates == ("丙县",)
    assert single.target_org_code is None
    assert single.state == "active"


def test_plan_handles_tab_only_code_and_whitespace_alias_owner_keys():
    organizations = (
        backfill.OrganizationRow(1, "制表符县", "\t"),
        backfill.OrganizationRow(2, "旧别名县", " 520222 "),
        backfill.OrganizationRow(3, "空码县", None),
    )
    pending = (
        _pending("p-tab", "522725", "制表符县"),
        _pending("p-alias", "520281", "旧别名县"),
    )

    plan = backfill.build_backfill_plan(organizations, pending)

    assert plan.assignments == ()
    assert plan.already_satisfied_package_ids == ("p-alias",)
    assert [(c.target_org_code, c.reason) for c in plan.conflicts] == [
        ("522725", "no_matching_empty_organization"),
    ]
    blocking = {item.organization_id: item for item in plan.blocking}
    assert {key: item.reason for key, item in blocking.items()} == {
        1: "invalid_existing_code",
        2: "noncanonical_existing_code",
        3: "no_pending_package_evidence",
    }
    assert blocking[1].current_code == "\t"
    assert blocking[2].current_code == " 520222 "


def test_plan_dedupes_repeated_declared_names_across_packages():
    organizations = (backfill.OrganizationRow(1, "甲县", None),)
    pending = (
        _pending("p1", "522725", "甲县"),
        _pending("p2", "522725", "甲县"),
    )

    plan = backfill.build_backfill_plan(organizations, pending)

    assert [(item.organization_id, item.code, item.package_ids) for item in plan.assignments] == [
        (1, "522725", ("p1", "p2")),
    ]
    assert plan.conflicts == ()
    assert plan.blocking == ()


def test_plan_conflicting_target_names_across_two_packages_blocks_candidates():
    organizations = (
        backfill.OrganizationRow(1, "甲县", None),
        backfill.OrganizationRow(2, "乙县", None),
    )
    pending = (
        _pending("p1", "522725", "甲县"),
        _pending("p2", "522725", "乙县"),
    )

    plan = backfill.build_backfill_plan(organizations, pending)

    assert plan.assignments == ()
    conflict = next(c for c in plan.conflicts if c.reason == "conflicting_target_names")
    assert conflict.target_org_code == "522725"
    assert conflict.organization_name is None
    assert conflict.organization_ids == (1, 2)
    assert conflict.package_ids == ("p1", "p2")
    assert "声明组织名: 甲县, 乙县" in conflict.detail
    assert {item.organization_id: item.reason for item in plan.blocking} == {
        1: "conflicting_target_names",
        2: "conflicting_target_names",
    }


def test_plan_package_with_self_conflicting_names_reports_declared_names():
    organizations = (
        backfill.OrganizationRow(1, "甲县", None),
        backfill.OrganizationRow(2, "乙县", None),
    )
    pending = (_pending("p1", "522725", candidates=("甲县", "乙县")),)

    plan = backfill.build_backfill_plan(organizations, pending)

    assert plan.assignments == ()
    conflict = next(c for c in plan.conflicts if c.reason == "conflicting_target_names")
    assert conflict.organization_name is None
    assert conflict.organization_ids == (1, 2)
    assert conflict.package_ids == ("p1",)
    assert "声明组织名: 甲县, 乙县" in conflict.detail


def test_read_organization_code_handles_present_and_missing_rows(db_engine):
    with db_engine.begin() as connection:
        _add_org(connection, 1, "甲县", "522725")

    with db_engine.connect() as connection:
        assert backfill._read_organization_code(connection, 1) == "522725"
        assert backfill._read_organization_code(connection, 999) is None


def test_run_reports_conditional_update_skipped_when_trigger_blocks_update(db_engine):
    engine = db_engine
    with engine.begin() as connection:
        _add_org(connection, 1, "甲县", None)
        _add_export(connection, "p1", "522725", name="甲县")
        connection.execute(
            text(
                "CREATE TRIGGER skip_update_for_test BEFORE UPDATE OF code ON organizations "
                "WHEN NEW.code = '522725' BEGIN SELECT RAISE(IGNORE); END"
            )
        )

    with engine.begin() as connection:
        result = backfill.run_org_code_backfill(connection)

    assert _rows(engine) == [(1, "甲县", None)]
    assert result.assignments == ()
    assert result.summary()["organizations_updated"] == 0
    assert result.summary()["filled_from_pending_account_packages"] == 0
    assert result.summary()["blocking_manual_confirm"] == 1
    assert result.summary()["conflicts"] == 1
    conflict = result.conflicts[0]
    assert conflict.reason == "conditional_update_skipped"
    assert conflict.target_org_code == "522725"
    assert conflict.organization_name == "甲县"
    assert conflict.organization_ids == (1,)
    assert conflict.package_ids == ("p1",)
    assert conflict.detail == backfill._CONFLICT_DETAILS["conditional_update_skipped"]
    blocking = result.blocking[0]
    assert blocking.organization_id == 1
    assert blocking.organization_name == "甲县"
    assert blocking.current_code is None
    assert blocking.reason == "conditional_update_skipped"
    assert blocking.detail == backfill._BLOCKING_DETAILS["conditional_update_skipped"]


def test_result_to_dict_and_log_result_emits_warning(caplog):
    assignment = backfill.BackfillAssignment(1, "甲县", "522725", ("p1",))
    conflict = backfill.BackfillConflict(
        "no_matching_empty_organization", "522726", "乙县", (), ("p2",), "冲突详情"
    )
    blocking = backfill.BlockingManualConfirm(2, "丙县", None, "no_pending_package_evidence", "阻断详情")
    pending = backfill.PendingAccountPackage("p1", "522725", "甲县", ("甲县",), None)
    result = backfill.OrgCodeBackfillResult(
        dry_run=False,
        pending_account_packages=(pending,),
        assignments=(assignment,),
        conflicts=(conflict,),
        blocking=(blocking,),
        already_satisfied_package_ids=("p-old",),
        empty_organizations_before=2,
    )

    payload = result.to_dict()

    assert payload["dry_run"] is False
    assert payload["summary"]["organizations_updated"] == 1
    assert payload["pending_account_packages"][0]["package_id"] == "p1"
    assert payload["package_assignments"][0]["code"] == "522725"
    assert payload["conflicts"][0]["reason"] == "no_matching_empty_organization"
    assert payload["blocking_manual_confirm"][0]["organization_id"] == 2
    assert payload["already_satisfied_package_ids"] == ["p-old"]
    assert payload["irreversible_note"] == backfill.IRREVERSIBLE_NOTE

    custom = logging.getLogger("tests.org_code_backfill.custom_logger")
    caplog.set_level(logging.INFO, logger=custom.name)
    backfill._log_result(custom, result)
    assert "组织编码补齐执行统计" in caplog.text
    assert "conflicts=1 blocking_manual_confirm=1" in caplog.text


def test_run_accepts_custom_logger(db_engine, caplog):
    engine = db_engine
    with engine.begin() as connection:
        _add_org(connection, 1, "甲县", None)
        _add_export(connection, "p1", "522725", name="甲县")

    custom = logging.getLogger("tests.org_code_backfill.run_logger")
    caplog.set_level(logging.INFO, logger=custom.name)
    with engine.begin() as connection:
        result = backfill.run_org_code_backfill(connection, log=custom)

    assert result.summary()["organizations_updated"] == 1
    assert "组织编码补齐执行统计" in caplog.text
    assert "保留原值待人工确认" not in caplog.text
