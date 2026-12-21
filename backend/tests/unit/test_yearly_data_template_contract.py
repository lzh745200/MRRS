"""Regression contract for annual-data template headers and strict import.

The browser used to download an unrelated supported-village template.  These
tests pin the real model-backed headers and verify that a downloaded workbook
can be filled in and imported without losing duplicate-label columns.
"""

import io
from datetime import date
from types import SimpleNamespace

import openpyxl
import pytest
from fastapi import HTTPException
from sqlalchemy import Boolean, Column, Date, Float, Integer, MetaData, Numeric, String, Table, create_engine
from sqlalchemy.orm import sessionmaker

from app.api.v1.supported_village import (
    _SECTION_MODEL,
    _assert_template_matches,
    _import_section_sheet,
    _normalise_section_key,
    _select_section_sheet,
)
from app.models.base import Base
from app.models.supported_village import VillagePopulation
from app.services.yearly_data_template_service import (
    ANNUAL_TEMPLATE_META_SHEET,
    build_workbook,
    coerce_cell,
    field_label,
    field_specs,
    read_metadata,
    resolve_sheet_section,
    type_name,
    validate_record,
)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _population_row():
    values = {
        "total_households": 10,
        "total_population": 25,
        "resident_population": 20,
        "labor_force": 12,
        "migrant_workers": 5,
        "poverty_population": 4,
        "poverty_households": 2,
        "unstable_poverty_households": 1,
        "unstable_poverty_population": 3,
        "marginal_poverty_households": 1,
        "marginal_poverty_population": 2,
        "sudden_difficulty_households": 1,
        "sudden_difficulty_population": 4,
    }
    return values


def test_population_template_headers_are_unique_and_keep_units():
    specs = field_specs(VillagePopulation, "population")
    labels = [spec["label"] for spec in specs]
    assert len(labels) == len(set(labels)) == 13
    assert set(labels) >= {
        "脱贫不稳定户(户)",
        "脱贫不稳定户(人)",
        "边缘易致贫户(户)",
        "边缘易致贫户(人)",
        "突发严重困难户(户)",
        "突发严重困难户(人)",
    }
    wb = build_workbook(["population"], _SECTION_MODEL, 2026)
    headers = [cell for cell in next(wb["population"].iter_rows(min_row=3, max_row=3, values_only=True)) if cell]
    assert len(headers) == len(set(headers)) == 13
    assert read_metadata(wb) == {
        "format": "annual-yearly-data-template",
        "year": "2026",
        "section": "population",
    }


def test_downloaded_population_template_round_trips_all_columns(db):
    wb = build_workbook(["population"], _SECTION_MODEL, 2026)
    ws = wb["population"]
    values = _population_row()
    for index, spec in enumerate(field_specs(VillagePopulation, "population"), 1):
        ws.cell(row=4, column=index, value=values[spec["name"]])

    result = _import_section_sheet(
        ws, VillagePopulation, 7, 2026, db, section_key="population", include_errors=True
    )
    assert result == {"imported": 1, "failed": 0}
    row = db.query(VillagePopulation).one()
    assert row.supported_village_id == 7 and row.year == 2026
    for key, value in values.items():
        assert getattr(row, key) == value, key


def test_blank_template_does_not_create_a_record(db):
    wb = build_workbook(["population"], _SECTION_MODEL, 2026)
    result = _import_section_sheet(
        wb["population"], VillagePopulation, 7, 2026, db, section_key="population", include_errors=True
    )
    assert result == {"imported": 0, "failed": 0}
    assert db.query(VillagePopulation).count() == 0


def test_invalid_row_is_rejected_then_valid_row_succeeds(db):
    wb = build_workbook(["population"], _SECTION_MODEL, 2026)
    ws = wb["population"]
    columns = {str(cell.value).lstrip("*"): cell.column for cell in ws[3]}
    row_bad = {
        "总户数": 10.5,
        "总人数": 25,
        "常住人口": 20,
    }
    row_bad_relation = {
        "总户数": 10,
        "总人数": 25,
        "常住人口": 30,
    }
    row_ok = {"总户数": 10, "总人数": 25, "常住人口": 20}
    for row_index, payload in ((4, row_bad), (5, row_bad_relation), (6, row_ok)):
        for key, value in payload.items():
            ws.cell(row=row_index, column=columns[key], value=value)

    result = _import_section_sheet(
        ws, VillagePopulation, 7, 2026, db, section_key="population", include_errors=True
    )
    assert result["imported"] == 1 and result["failed"] == 2
    assert result["errors"][0]["row"] == 4
    assert "必须是整数" in result["errors"][0]["message"]
    assert result["errors"][1]["row"] == 5
    assert "常住人口不能超过总人数" in result["errors"][1]["message"]
    assert db.query(VillagePopulation).count() == 1
    assert db.query(VillagePopulation).one().total_households == 10


def test_partial_update_keeps_existing_values_and_validates_against_them(db):
    wb = build_workbook(["population"], _SECTION_MODEL, 2026)
    ws = wb["population"]
    columns = {str(cell.value).lstrip("*"): cell.column for cell in ws[3]}
    for key, value in {"总户数": 10, "总人数": 25, "常住人口": 20}.items():
        ws.cell(row=4, column=columns[key], value=value)
    assert _import_section_sheet(
        ws, VillagePopulation, 7, 2026, db, section_key="population", include_errors=True
    )["imported"] == 1

    ws.delete_rows(4)
    # 只改常住人口 26 > 旧总人数 25，应拒绝且不能覆盖旧值。
    ws.cell(row=4, column=columns["常住人口"], value=26)
    rejected = _import_section_sheet(
        ws, VillagePopulation, 7, 2026, db, section_key="population", include_errors=True
    )
    assert rejected["failed"] == 1 and "常住人口不能超过总人数" in rejected["errors"][0]["message"]
    assert db.query(VillagePopulation).one().resident_population == 20

    ws.cell(row=4, column=columns["常住人口"], value=23)
    accepted = _import_section_sheet(
        ws, VillagePopulation, 7, 2026, db, section_key="population", include_errors=True
    )
    assert accepted["imported"] == 1
    saved = db.query(VillagePopulation).one()
    assert saved.total_households == 10 and saved.resident_population == 23


def test_template_metadata_and_sheet_selection_reject_wrong_target():
    wb = build_workbook(["population", "income"], _SECTION_MODEL, 2026)
    _assert_template_matches(wb, 2026, "population")
    with pytest.raises(HTTPException) as year_error:
        _assert_template_matches(wb, 2025, "population")
    assert year_error.value.status_code == 400
    single = build_workbook(["income"], _SECTION_MODEL, 2026)
    with pytest.raises(HTTPException) as single_error:
        _assert_template_matches(single, 2026, "population")
    assert single_error.value.status_code == 400
    # 即使 active 是人口页，也必须按所选收入板块取工作表。
    wb.active = wb.sheetnames.index("population")
    assert _select_section_sheet(wb, "income").title == "income"
    with pytest.raises(HTTPException) as active_error:
        _select_section_sheet(single, "population")
    assert active_error.value.status_code == 400
    assert resolve_sheet_section("force_investment", _SECTION_MODEL) == "force-investment"


def test_old_unitless_shared_header_cannot_overwrite_a_column():
    """The old header produced duplicate columns; explicit full unit labels are required."""
    labels = [spec["label"] for spec in field_specs(VillagePopulation, "population")]
    assert "脱贫不稳定户" not in labels
    assert labels.count("脱贫不稳定户(户)") == labels.count("脱贫不稳定户(人)") == 1


def test_field_and_cell_helpers_cover_all_model_types_and_invalid_values():
    assert field_label(None, "fallback") == "fallback"
    assert field_label("   ", "fallback") == "fallback"
    assert _normalise_section_key(None) is None
    assert _normalise_section_key("force_investment") == "force-investment"

    table = Table(
        "template_cell_types",
        MetaData(),
        Column("flag", Boolean(), comment="是否启用"),
        Column("count", Integer(), comment="数量"),
        Column("amount", Float(), comment="金额"),
        Column("ratio", Numeric(10, 2), comment="比例"),
        Column("name", String(3), comment="名称"),
        Column("day", Date(), comment="日期"),
    )
    model = SimpleNamespace(__table__=table, __tablename__="template_cell_types")
    assert [type_name(table.columns[name].type) for name in table.columns.keys()] == [
        "是/否", "整数", "数值", "数值", "文本", "文本",
    ]
    assert coerce_cell(model, "flag", None) == (None, None)
    assert coerce_cell(model, "flag", "") == (None, None)
    assert coerce_cell(model, "not_a_column", "untouched") == ("untouched", None)
    assert coerce_cell(model, "flag", True) == (True, None)
    assert coerce_cell(model, "flag", "是") == (True, None)
    assert coerce_cell(model, "flag", "no") == (False, None)
    assert coerce_cell(model, "flag", "maybe")[0] is None
    assert "只能填写" in coerce_cell(model, "flag", "maybe")[1]
    assert coerce_cell(model, "count", True)[0] is None
    assert coerce_cell(model, "count", "not-a-number")[0] is None
    assert coerce_cell(model, "count", "NaN")[0] is None
    assert coerce_cell(model, "count", "1.5")[0] is None
    assert coerce_cell(model, "count", "2.0") == (2, None)
    assert coerce_cell(model, "amount", "1.25") == (1.25, None)
    assert coerce_cell(model, "amount", "1e309")[0] is None
    assert coerce_cell(model, "ratio", "2.5") == (2.5, None)
    assert coerce_cell(model, "name", 3)[0] is None
    assert coerce_cell(model, "name", "long")[0] is None
    assert coerce_cell(model, "name", " ok ") == ("ok", None)
    day = date(2026, 1, 2)
    assert coerce_cell(model, "day", day) == (day, None)
    # An actual model column without a comment is not in this synthetic table;
    # both comment-less and bracket-only comments still have a usable label.
    assert field_label("（单位）", "fallback") == "fallback"


def test_field_specs_keeps_labels_unique_for_extreme_comment_collisions():
    table = Table(
        "template_duplicate_labels",
        MetaData(),
        Column("c1", String(10), comment="A（c3）"),
        Column("c2", String(10), comment="A(x)"),
        Column("c3", String(10), comment="A(x)"),
    )
    model = SimpleNamespace(__table__=table, __tablename__="template_duplicate_labels")
    labels = [spec["label"] for spec in field_specs(model)]
    assert labels == ["A（c3）", "A(x)", "A（c3）#2"]
    assert len(labels) == len(set(labels))


def test_validate_record_reports_required_negative_and_population_bounds():
    assert validate_record(VillagePopulation, {"total_population": 1}) == []
    missing = validate_record(
        VillagePopulation, {"total_households": 10}, section_key="population"
    )
    assert any("缺少必填字段" in error for error in missing)
    zero_total = validate_record(
        VillagePopulation,
        {"total_households": 10, "total_population": 0, "resident_population": 0},
        section_key="population",
    )
    assert "总人数必须大于 0" in zero_total
    negative = validate_record(
        VillagePopulation, {"total_population": -1}, section_key="industry"
    )
    assert any("不能为负数" in error for error in negative)
    existing = SimpleNamespace(total_population=10, resident_population=8)
    over_resident = validate_record(
        VillagePopulation,
        {"resident_population": 11},
        existing=existing,
        section_key="population",
    )
    assert any("常住人口不能超过总人数" in error for error in over_resident)


def test_template_helpers_reject_empty_keys_and_cover_metadata_edges():
    with pytest.raises(ValueError):
        build_workbook([], _SECTION_MODEL, 2026)
    with pytest.raises(ValueError):
        build_workbook(["not-a-section"], _SECTION_MODEL, 2026)
    unknown = SimpleNamespace(
        __table__=Table("mystery_table", MetaData(), Column("id", Integer())),
        __tablename__="mystery_table",
    )
    assert resolve_sheet_section("mystery", {"mystery": unknown}) == "mystery"
    wb = openpyxl.Workbook()
    meta = wb.active
    meta.title = ANNUAL_TEMPLATE_META_SHEET
    meta.append([])
    meta.append(["only-one-cell"])
    meta.append([None, "ignored"])
    meta.append(["format", "not-our-template"])
    assert read_metadata(wb) is None


def test_import_error_details_are_capped_at_100_rows(db):
    wb = build_workbook(["population"], _SECTION_MODEL, 2026)
    ws = wb["population"]
    columns = {str(cell.value).lstrip("*"): cell.column for cell in ws[3]}
    for row_index in range(4, 106):
        ws.cell(row=row_index, column=columns["总户数"], value=10.5)
    result = _import_section_sheet(
        ws, VillagePopulation, 7, 2026, db, section_key="population", include_errors=True
    )
    assert result["imported"] == 0
    assert result["failed"] == 102
    assert len(result["errors"]) == 100
    assert db.query(VillagePopulation).count() == 0
