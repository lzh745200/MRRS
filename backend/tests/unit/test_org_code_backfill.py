"""Tests for v1.19.12 organization-code backfill, scan script and Alembic migration.

The backfill never fabricates random ORG codes and never overwrites a non-empty
code.  It only trusts a pending (unreceipted) account package whose authoritative
six-digit target code maps to exactly one same-named empty-code organization.
Everything else stays untouched and is reported as blocking/manual-confirm.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
from pathlib import Path
from typing import Any, Optional

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

from app.services import org_code_backfill_service as backfill

BACKEND_DIR = Path(__file__).resolve().parents[2]
MIGRATION_PATH = BACKEND_DIR / "alembic" / "versions" / "org_code_backfill_001.py"
SCANNER_PATH = BACKEND_DIR / "scripts" / "scan_pending_account_packages.py"

# Mirrors the real columns used by the service: BaseModel `id`, export `issued_at`
# (not a fictional `exported_at`) and the receipt package_id unique key.
_SCHEMA_STATEMENTS = (
    "CREATE TABLE organizations ("
    "id INTEGER PRIMARY KEY, name VARCHAR(200) NOT NULL, code VARCHAR(50) UNIQUE)",
    "CREATE TABLE account_package_exports ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, package_id VARCHAR(64) NOT NULL UNIQUE, "
    "target_org_code VARCHAR(32) NOT NULL, meta TEXT, state VARCHAR(16) NOT NULL DEFAULT 'active', "
    "issued_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, expires_at DATETIME)",
    "CREATE TABLE account_package_receipts ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, package_id VARCHAR(64) NOT NULL UNIQUE)",
)

_PROTECT_NONEMPTY_TRIGGER = """
CREATE TRIGGER organizations_protect_nonempty_code
BEFORE UPDATE OF code ON organizations
WHEN OLD.code IS NOT NULL AND TRIM(OLD.code) <> ''
BEGIN
    SELECT RAISE(ABORT, 'nonempty organization code must not be updated');
END
"""


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def db_engine(tmp_path: Path):
    db_path = tmp_path / "org_code_backfill.sqlite"
    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    with engine.begin() as connection:
        for statement in _SCHEMA_STATEMENTS:
            connection.execute(text(statement))
        connection.execute(text(_PROTECT_NONEMPTY_TRIGGER))
    try:
        yield engine
    finally:
        engine.dispose()


def _add_org(connection, org_id: int, name: str, code: Optional[str]) -> None:
    connection.execute(
        text("INSERT INTO organizations (id, name, code) VALUES (:id, :name, :code)"),
        {"id": org_id, "name": name, "code": code},
    )


def _add_export(
    connection,
    package_id: str,
    target_org_code: str,
    *,
    name: Optional[str] = None,
    meta: Any = None,
    state: str = "active",
) -> None:
    if meta is None:
        meta_obj: dict[str, Any] = {}
        if name is not None:
            meta_obj["organization_name"] = name
        meta = json.dumps(meta_obj, ensure_ascii=False)
    elif not isinstance(meta, str):
        meta = json.dumps(meta, ensure_ascii=False)
    connection.execute(
        text(
            "INSERT INTO account_package_exports "
            "(package_id, target_org_code, meta, state, expires_at) "
            "VALUES (:package_id, :target_org_code, :meta, :state, NULL)"
        ),
        {
            "package_id": package_id,
            "target_org_code": target_org_code,
            "meta": meta,
            "state": state,
        },
    )


def _add_receipt(connection, package_id: str) -> None:
    connection.execute(
        text("INSERT INTO account_package_receipts (package_id) VALUES (:package_id)"),
        {"package_id": package_id},
    )


def _rows(engine) -> list[tuple[int, str, Optional[str]]]:
    with engine.connect() as connection:
        return [
            (int(row.id), str(row.name), row.code)
            for row in connection.execute(text("SELECT id, name, code FROM organizations ORDER BY id"))
        ]


def _codes(engine) -> dict[int, Optional[str]]:
    return {org_id: code for org_id, _name, code in _rows(engine)}


def _pending(
    package_id: str,
    target_org_code: Optional[str],
    name: Optional[str] = None,
    *,
    candidates: Optional[tuple[str, ...]] = None,
    problem: Optional[str] = None,
) -> backfill.PendingAccountPackage:
    names = tuple(candidates) if candidates is not None else ((name,) if name else ())
    if problem is None and len(names) != 1:
        problem = "conflicting_target_names" if len(names) > 1 else "missing_target_name"
    return backfill.PendingAccountPackage(
        package_id=package_id,
        target_org_code=target_org_code,
        organization_name=names[0] if problem is None and len(names) == 1 else None,
        name_candidates=names,
        name_problem=problem,
    )


@pytest.mark.parametrize("code", [None, "", "   "])
def test_is_empty_code_accepts_only_null_or_trim_empty(code):
    assert backfill.is_empty_code(code) is True
    assert backfill.OrganizationRow(1, "甲县", code).is_empty_code is True


@pytest.mark.parametrize("code", [" 522701 ", "ORG-12345678", "0", " 保持 ", "\t\n"])
def test_is_empty_code_never_treats_nonempty_as_empty(code):
    assert backfill.is_empty_code(code) is False
    assert backfill.OrganizationRow(1, "甲县", code).is_empty_code is False


def test_extract_organization_names_uses_declared_fields_only():
    assert backfill.extract_organization_names({"organization_name": " 甲县 "}) == ("甲县",)
    assert backfill.extract_organization_names(
        json.dumps({"target_org_name": "乙县"}, ensure_ascii=False)
    ) == ()
    assert backfill.extract_organization_names(
        {"organization_name": "甲县", "target_org_name": "乙县"}
    ) == ("甲县",)
    assert backfill.extract_organization_names(
        {"organization_names": ["甲县", "甲县", " 乙县 ", None], "organization": "另一个"}
    ) == ("甲县", "乙县")
    assert backfill.extract_organization_names({"organization": "丙县"}) == ("丙县",)
    assert backfill.extract_organization_names("not-json") == ()
    assert backfill.extract_organization_names(None) == ()


def test_plan_unique_pending_package_and_blocked_empty_organizations():
    organizations = (
        backfill.OrganizationRow(1, "甲县", None),
        backfill.OrganizationRow(2, "乙县", "   "),
        backfill.OrganizationRow(3, "丙县", "   "),
        backfill.OrganizationRow(4, "丁县", None),
        backfill.OrganizationRow(5, "旧占位机构", "ORG-KEEP"),
        backfill.OrganizationRow(6, "旧别名县", "520222"),
    )
    pending = (
        _pending("p1", "522701", "甲县"),
        _pending("p2", " 522702 ", "乙县"),
    )

    plan = backfill.build_backfill_plan(organizations, pending)

    assert [(item.organization_id, item.code, item.package_ids) for item in plan.assignments] == [
        (1, "522701", ("p1",)),
        (2, "522702", ("p2",)),
    ]
    assert plan.conflicts == ()
    assert plan.already_satisfied_package_ids == ()
    blocking = {item.organization_id: item.reason for item in plan.blocking}
    assert blocking == {
        3: "no_pending_package_evidence",
        4: "no_pending_package_evidence",
        5: "invalid_existing_code",
        6: "noncanonical_existing_code",
    }
    assert [org.id for org in plan.empty_organizations] == [1, 2, 3, 4]
    by_id = {item.organization_id: item for item in plan.blocking}
    assert by_id[3].current_code == "   "
    assert by_id[5].current_code == "ORG-KEEP"
    assert by_id[6].current_code == "520222"


def test_plan_conflicts_never_guess_or_claim_same_organization_twice():
    organizations = (
        backfill.OrganizationRow(1, "丙县", None),
        backfill.OrganizationRow(2, "丙县", ""),
        backfill.OrganizationRow(3, "戊县", None),
        backfill.OrganizationRow(4, "己县", None),
        backfill.OrganizationRow(5, "庚县", ""),
    )
    pending = (
        _pending("p1", "522722", "丙县"),
        _pending("p2", "522725", "戊县"),
        _pending("p3", "522726", "戊县"),
        _pending("p4", "522727", "己县"),
        _pending("p5", "522727", "庚县"),
        _pending("p6", "522728", "无此县"),
    )

    plan = backfill.build_backfill_plan(organizations, pending)

    assert plan.assignments == ()
    reasons = [item.reason for item in plan.conflicts]
    assert reasons.count("multiple_empty_organization_candidates") == 1
    assert reasons.count("organization_claimed_by_multiple_target_codes") == 2
    assert reasons.count("conflicting_target_names") == 1
    assert reasons.count("no_matching_empty_organization") == 1
    multiple = next(c for c in plan.conflicts if c.reason == "multiple_empty_organization_candidates")
    assert multiple.organization_ids == (1, 2)
    assert multiple.package_ids == ("p1",)
    claimed = [c for c in plan.conflicts if c.reason == "organization_claimed_by_multiple_target_codes"]
    assert {c.target_org_code for c in claimed} == {"522725", "522726"}
    assert all(c.organization_ids == (3,) for c in claimed)
    conflicting_names = next(c for c in plan.conflicts if c.reason == "conflicting_target_names")
    assert conflicting_names.organization_ids == (4, 5)
    blocking = {item.organization_id: item.reason for item in plan.blocking}
    assert blocking == {
        1: "multiple_empty_organization_candidates",
        2: "multiple_empty_organization_candidates",
        3: "organization_claimed_by_multiple_target_codes",
        4: "conflicting_target_names",
        5: "conflicting_target_names",
    }


def test_plan_preserves_existing_codes_and_reports_them_as_blocking():
    organizations = (
        backfill.OrganizationRow(1, "已填县", "522701"),
        backfill.OrganizationRow(2, "占位县", "522728"),
        backfill.OrganizationRow(3, "争用县", None),
        backfill.OrganizationRow(4, "旧别名县", "520222"),
        backfill.OrganizationRow(5, "别名冲突县", "  "),
    )
    pending = (
        _pending("p-satisfied", "522701", "已填县"),
        _pending("p-used", "522728", "争用县"),
        _pending("p-alias-satisfied", "520281", "旧别名县"),
    )

    plan = backfill.build_backfill_plan(organizations, pending)

    assert plan.assignments == ()
    assert plan.already_satisfied_package_ids == ("p-alias-satisfied", "p-satisfied")
    conflict_reasons = [(c.target_org_code, c.reason, c.organization_ids) for c in plan.conflicts]
    assert conflict_reasons == [
        ("522728", "target_code_already_used", (2,)),
    ]
    blocking = {item.organization_id: item.reason for item in plan.blocking}
    assert blocking == {
        3: "target_code_already_used",
        4: "noncanonical_existing_code",
        5: "no_pending_package_evidence",
    }
    assert next(item for item in plan.blocking if item.organization_id == 4).current_code == "520222"


def test_invalid_or_incomplete_pending_evidence_is_blocked_not_generated():
    organizations = (
        backfill.OrganizationRow(1, "甲县", None),
        backfill.OrganizationRow(2, "乙县", "   "),
    )
    pending = (
        _pending("p-bad-prefix", "ORG-123", "甲县"),
        _pending("p-bad-length", "12345", "甲县"),
        _pending("p-missing-code", "", "甲县"),
        _pending("p-missing-code-none", None, "乙县"),
        _pending("p-missing-name", "522701"),
        _pending("p-conflicting-name", "522702", candidates=("甲县", "乙县")),
    )

    plan = backfill.build_backfill_plan(organizations, pending)

    assert plan.assignments == ()
    reasons = [item.reason for item in plan.conflicts]
    assert reasons.count("invalid_target_code") == 2
    assert reasons.count("missing_target_code") == 2
    assert reasons.count("missing_target_name") == 1
    assert reasons.count("conflicting_target_names") == 1
    assert {item.reason for item in plan.blocking} == {"conflicting_target_names"}
    assert all(not (item.code or "").startswith("ORG-") for item in plan.assignments)


def test_pending_package_with_receipt_is_ignored_and_run_is_idempotent(db_engine, caplog):
    engine = db_engine
    with engine.begin() as connection:
        _add_org(connection, 1, "甲县", None)
        _add_org(connection, 2, "乙县", "   ")
        _add_org(connection, 3, "丙县", None)
        _add_export(connection, "p-pending", "522725", name="甲县")
        _add_export(connection, "p-received", "522726", name="乙县")
        _add_receipt(connection, "p-received")
        _add_export(connection, "p-received-two", "522722", name="丙县")
        _add_receipt(connection, "p-received-two")

    caplog.set_level(logging.INFO, logger=backfill.__name__)
    with engine.begin() as connection:
        first = backfill.run_org_code_backfill(connection)

    assert _codes(engine) == {1: "522725", 2: "   ", 3: None}
    assert [item.package_id for item in first.pending_account_packages] == ["p-pending"]
    assert first.pending_account_packages[0].issued_at is not None
    assert first.summary() == {
        "dry_run": 0,
        "pending_account_packages": 1,
        "empty_code_organizations_before": 3,
        "filled_from_pending_account_packages": 1,
        "organizations_updated": 1,
        "already_satisfied_packages": 0,
        "conflicts": 0,
        "blocking_manual_confirm": 2,
        "invalid_existing_codes": 0,
    }
    assert [item.organization_id for item in first.assignments] == [1]
    assert [(item.organization_id, item.reason) for item in first.blocking] == [
        (2, "no_pending_package_evidence"),
        (3, "no_pending_package_evidence"),
    ]
    assert "组织编码补齐执行统计" in caplog.text
    assert "organizations_updated" in caplog.text
    assert backfill.IRREVERSIBLE_NOTE in caplog.text

    snapshot = _rows(engine)
    with engine.begin() as connection:
        second = backfill.run_org_code_backfill(connection)

    assert _rows(engine) == snapshot
    assert second.assignments == ()
    assert second.summary()["organizations_updated"] == 0
    assert second.summary()["filled_from_pending_account_packages"] == 0
    assert second.summary()["already_satisfied_packages"] == 1
    assert second.already_satisfied_package_ids == ("p-pending",)
    assert second.summary()["blocking_manual_confirm"] == 2
    assert second.conflicts == ()


def test_run_never_updates_nonempty_codes_and_reports_historical_issues(db_engine):
    engine = db_engine
    with engine.begin() as connection:
        _add_org(connection, 1, "甲县", None)
        _add_org(connection, 2, "已填县", "522701")
        _add_org(connection, 3, "旧占位机构", "ORG-KEEP")
        _add_org(connection, 4, "旧别名县", "520222")
        _add_org(connection, 5, "保留空格县", " 522702 ")
        _add_export(connection, "p-fill", "522725", name="甲县")
        _add_export(connection, "p-satisfied", "522701", name="已填县")
        _add_export(connection, "p-no-empty", "522722", name="旧别名县")

    with engine.begin() as connection:
        guarded = connection.execute(
            text(backfill.UPDATE_EMPTY_ORGANIZATION_CODE_SQL),
            {"organization_id": 2, "code": "522722"},
        )
        assert guarded.rowcount == 0

    with engine.begin() as connection:
        result = backfill.run_org_code_backfill(connection)

    assert _codes(engine) == {
        1: "522725",
        2: "522701",
        3: "ORG-KEEP",
        4: "520222",
        5: " 522702 ",
    }
    assert result.already_satisfied_package_ids == ("p-satisfied",)
    assert result.summary()["invalid_existing_codes"] == 3
    blocking = {item.organization_id: item for item in result.blocking}
    assert {key: item.reason for key, item in blocking.items()} == {
        3: "invalid_existing_code",
        4: "noncanonical_existing_code",
        5: "noncanonical_existing_code",
    }
    assert blocking[3].current_code == "ORG-KEEP"
    assert blocking[4].current_code == "520222"
    assert blocking[5].current_code == " 522702 "
    assert any(c.reason == "no_matching_empty_organization" for c in result.conflicts)

    with engine.begin() as connection:
        guarded_after = connection.execute(
            text(backfill.UPDATE_EMPTY_ORGANIZATION_CODE_SQL),
            {"organization_id": 1, "code": "522722"},
        )
        assert guarded_after.rowcount == 0
    assert _codes(engine)[1] == "522725"


def test_dry_run_reports_plan_without_writing(db_engine):
    engine = db_engine
    with engine.begin() as connection:
        _add_org(connection, 1, "甲县", None)
        _add_export(connection, "p1", "522725", name="甲县")

    with engine.begin() as connection:
        result = backfill.run_org_code_backfill(connection, dry_run=True)

    assert _codes(engine) == {1: None}
    assert result.summary()["organizations_updated"] == 0
    assert result.summary()["filled_from_pending_account_packages"] == 1
    assert [item.organization_id for item in result.assignments] == [1]
    assert result.conflicts == ()
    assert result.blocking == ()

    with engine.begin() as connection:
        applied = backfill.run_org_code_backfill(connection)
    assert _codes(engine) == {1: "522725"}
    assert applied.summary()["organizations_updated"] == 1


def test_migration_upgrade_is_idempotent_and_downgrade_is_noop(db_engine, caplog):
    engine = db_engine
    with engine.begin() as connection:
        _add_org(connection, 1, "甲县", None)
        _add_org(connection, 2, "乙县", "   ")
        _add_org(connection, 3, "丙县", None)
        _add_org(connection, 4, "丙县", None)
        _add_org(connection, 5, "已填县", "522701")
        _add_org(connection, 6, "旧占位机构", "KEEP-0001")
        _add_org(connection, 7, "旧别名县", "520222")
        _add_export(connection, "p1", "522725", name="甲县")
        _add_export(connection, "p2", "522726", name="乙县")
        _add_export(connection, "p3", "522722", name="丙县")
        _add_export(connection, "p4", "522701", name="已填县")

    migration = _load_module("org_code_backfill_001_migration_test", MIGRATION_PATH)
    assert migration.revision == "org_code_backfill_001"
    assert migration.down_revision == "perf_link_deadline_indexes_001"
    assert migration.branch_labels is None
    assert migration.depends_on is None
    caplog.set_level(logging.INFO, logger=migration.__name__)

    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            migration.upgrade()

    codes_after_upgrade = _codes(engine)
    assert codes_after_upgrade == {
        1: "522725",
        2: "522726",
        3: None,
        4: None,
        5: "522701",
        6: "KEEP-0001",
        7: "520222",
    }
    assert "org_code_backfill_001 完成" in caplog.text
    assert "待人工确认" in caplog.text
    assert backfill.IRREVERSIBLE_NOTE in caplog.text
    assert "generate_code" not in caplog.text

    snapshot = _rows(engine)
    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            migration.upgrade()
    assert _rows(engine) == snapshot

    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            migration.downgrade()
    assert _rows(engine) == snapshot


def test_migration_skips_legacy_database_without_organizations_table(tmp_path, caplog):
    engine = sa.create_engine(f"sqlite:///{(tmp_path / 'no_orgs.sqlite').as_posix()}")
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "CREATE TABLE account_package_exports ("
                    "id INTEGER PRIMARY KEY, package_id VARCHAR(64), target_org_code VARCHAR(32), "
                    "meta TEXT, state VARCHAR(16), issued_at DATETIME, expires_at DATETIME)"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO account_package_exports "
                    "(package_id, target_org_code, meta) VALUES ('p1', '522725', '{\"organization_name\": \"甲县\"}')"
                )
            )
        migration = _load_module("org_code_backfill_001_skip_migration_test", MIGRATION_PATH)
        caplog.set_level(logging.WARNING, logger=migration.__name__)
        with engine.begin() as connection:
            context = MigrationContext.configure(connection)
            with Operations.context(context):
                migration.upgrade()
        assert "跳过" in caplog.text
        assert "缺少 organizations 表" in caplog.text
        with engine.connect() as connection:
            assert sa.inspect(connection).get_table_names() == ["account_package_exports"]
            assert connection.execute(
                text("SELECT target_org_code FROM account_package_exports WHERE package_id='p1'")
            ).scalar() == "522725"
    finally:
        engine.dispose()


def test_no_random_org_generator_remains_in_backfill_runtime_files():
    for path in (MIGRATION_PATH, SCANNER_PATH, Path(backfill.__file__)):
        source = path.read_text(encoding="utf-8")
        assert "generate_code" not in source
        assert "generated_fallback" not in source


def test_scanner_json_is_readonly_and_reports_blocking(db_engine, capsys):
    engine = db_engine
    db_path = Path(engine.url.database)
    package_dir = db_path.parent / "account_packages"
    package_dir.mkdir()
    for file_name in (
        "account-package-p-imported.apkg",
        "account-package-p-pending.apkg",
        "account-package-p-unknown.apkg",
    ):
        (package_dir / file_name).write_bytes(b"placeholder")
    (package_dir / "notes.txt").write_text("ignored", encoding="utf-8")

    with engine.begin() as connection:
        _add_org(connection, 1, "甲县", None)
        _add_org(connection, 2, "丙县", None)
        _add_org(connection, 3, "乙县", "KEEP-0001")
        _add_export(connection, "p-pending", "522725", name="甲县")
        _add_export(connection, "p-imported", "522726", name="乙县")
        _add_receipt(connection, "p-imported")

    scanner = _load_module("scan_pending_account_packages_test", SCANNER_PATH)
    before_hash = hashlib.sha256(db_path.read_bytes()).hexdigest()
    before_files = sorted(path.name for path in package_dir.iterdir())

    exit_code = scanner.main(
        [
            "--database",
            str(db_path),
            "--package-dir",
            str(package_dir),
            "--json",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)

    assert payload["read_only"] is True
    assert payload["database"] == str(db_path.resolve())
    assert payload["summary"] == {
        "pending_account_packages": 1,
        "empty_code_organizations": 2,
        "package_backfill_candidates": 1,
        "already_satisfied_packages": 0,
        "conflicts": 0,
        "blocking_manual_confirm": 2,
        "invalid_existing_codes": 1,
        "unimported_package_files": 2,
    }
    assert [item["package_id"] for item in payload["pending_account_packages"]] == ["p-pending"]
    package = payload["pending_account_packages"][0]
    assert package["organization_name"] == "甲县"
    assert package["issued_at"]
    assert "exported_at" not in package
    assert payload["empty_code_organizations"] == [
        {
            "id": 1,
            "name": "甲县",
            "code": None,
            "planned_action": "backfill_from_pending_package",
            "target_org_code": "522725",
            "package_ids": ["p-pending"],
            "blocking_reason": None,
        },
        {
            "id": 2,
            "name": "丙县",
            "code": None,
            "planned_action": "blocking_manual_confirm",
            "target_org_code": None,
            "package_ids": [],
            "blocking_reason": "no_pending_package_evidence",
        },
    ]
    blocking = {item["organization_id"]: item["reason"] for item in payload["blocking_manual_confirm"]}
    assert blocking == {2: "no_pending_package_evidence", 3: "invalid_existing_code"}
    assert payload["package_assignments"][0]["code"] == "522725"
    directory = payload["package_directory"]
    assert directory["exists"] is True
    assert directory["total_apkg_files"] == 3
    assert directory["unimported_count"] == 2
    assert {item["file_name"]: item["status"] for item in directory["files"]} == {
        "account-package-p-imported.apkg": "imported",
        "account-package-p-pending.apkg": "pending_receipt",
        "account-package-p-unknown.apkg": "unregistered",
    }

    # Nothing was written to the database or package directory.
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before_hash
    assert sorted(path.name for path in package_dir.iterdir()) == before_files

    readonly_engine = scanner.open_readonly_engine(db_path)
    try:
        with pytest.raises(sa.exc.OperationalError):
            with readonly_engine.begin() as connection:
                connection.execute(text("UPDATE organizations SET code = 'WRITE' WHERE id = 1"))
    finally:
        readonly_engine.dispose()
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before_hash

    assert (
        scanner.main(
            [
                "--database",
                str(db_path),
                "--package-dir",
                str(package_dir),
                "--json",
                "--strict",
            ]
        )
        == 2
    )
    capsys.readouterr()
    assert (
        scanner.main(
            [
                "--database",
                str(db_path),
                "--package-dir",
                str(package_dir),
            ]
        )
        == 0
    )
    text_output = capsys.readouterr().out
    assert "blocking/manual-confirm" in text_output
    assert "生成兜底" not in text_output
    assert "target_org_code=522725" in text_output
    assert "KEEP-0001" in text_output
