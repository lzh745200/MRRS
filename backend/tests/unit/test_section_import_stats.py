# -*- coding: utf-8 -*-
"""板块导入 S6（管理员支持能力 §5）：空行/示例行计数、重复行告警、旧模板无元数据告警。"""

import asyncio
import io
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import openpyxl
from sqlalchemy import Integer

from app.api.v1 import supported_village as sv


class _Columns:
    """可迭代 + 可 get 的列集合替身（供 _section_label_map / coerce_cell）。"""

    def __init__(self, cols):
        self._cols = list(cols)

    def __iter__(self):
        return iter(self._cols)

    def get(self, key):
        for c in self._cols:
            if c.name == key:
                return c
        return None


def fake_model(columns, name="FakeSectionModel"):
    cols = [SimpleNamespace(name=n, comment=c, type=t) for n, c, t in columns]
    return SimpleNamespace(
        __name__=name,
        __tablename__=name.lower(),
        __table__=SimpleNamespace(columns=_Columns(cols)),
    )


class FakeWS:
    def __init__(self, rows):
        self.rows = list(rows)

    def iter_rows(self, *args, **kwargs):
        return iter(self.rows)


def _model():
    return fake_model(
        [
            ("total_population", "总人口", Integer()),
            ("total_households", "总户数", Integer()),
        ]
    )


class TestSectionImportStats:
    def test_empty_and_example_rows_counted(self, monkeypatch):
        monkeypatch.setattr(sv, "_save_section_data", MagicMock())
        ws = FakeWS(
            [
                ("总人口", "总户数"),
                (None, None),
                ("示例行", None),
                (100, 20),
            ]
        )
        result = sv._import_section_sheet(
            ws, _model(), 1, 2024, MagicMock(), include_errors=True
        )
        assert result["imported"] == 1
        assert result["failed"] == 0
        assert result["skipped_empty_rows"] == 1
        assert result["skipped_example_rows"] == 1
        assert "warnings" not in result

    def test_duplicate_rows_produce_warning(self, monkeypatch):
        monkeypatch.setattr(sv, "_save_section_data", MagicMock())
        ws = FakeWS(
            [
                ("总人口", "总户数"),
                (100, 20),
                (120, 25),
            ]
        )
        result = sv._import_section_sheet(
            ws, _model(), 1, 2024, MagicMock(), include_errors=True
        )
        assert result["imported"] == 2
        warnings = result["warnings"]
        assert warnings[0]["code"] == "DUPLICATE_ROW"
        assert warnings[0]["row"] == 3
        assert "第 3 行与第 2 行重复" in warnings[0]["message"]

    def test_old_contract_without_include_errors(self, monkeypatch):
        monkeypatch.setattr(sv, "_save_section_data", MagicMock())
        ws = FakeWS([("总人口", "总户数"), (None, None), (100, 20)])
        result = sv._import_section_sheet(ws, _model(), 1, 2024, MagicMock())
        assert result == {"imported": 1, "failed": 0}


class TestTemplateMeta:
    def test_returns_false_without_metadata(self, monkeypatch):
        monkeypatch.setattr(sv, "read_metadata", lambda _wb: None)
        assert sv._assert_template_matches(object(), 2025) is False

    def test_returns_true_with_metadata(self, monkeypatch):
        monkeypatch.setattr(sv, "read_metadata", lambda _wb: {"year": "2025", "section": "all"})
        assert sv._assert_template_matches(object(), 2025) is True

    def test_attach_warning_when_meta_missing(self):
        data = {"imported": 1}
        sv._attach_template_meta_warning(data, {"imported": 1}, False)
        assert data["template_meta_missing"] is True
        assert data["warnings"][0]["code"] == "TEMPLATE_META_MISSING"

    def test_attach_merges_existing_warnings(self):
        data = {"imported": 2}
        sv._attach_template_meta_warning(
            data, {"warnings": [{"code": "DUPLICATE_ROW", "row": 3, "message": "x"}]}, False
        )
        assert [w["code"] for w in data["warnings"]] == ["TEMPLATE_META_MISSING", "DUPLICATE_ROW"]

    def test_no_warning_when_meta_present(self):
        data = {"imported": 1}
        sv._attach_template_meta_warning(data, {"imported": 1}, True)
        assert "template_meta_missing" not in data
        assert "warnings" not in data

    def test_keeps_business_warnings_when_meta_present(self):
        warnings = [{"code": "DUPLICATE_ROW", "row": 3, "message": "x"}]
        data = {"imported": 2}
        sv._attach_template_meta_warning(data, {"warnings": warnings}, True)
        assert "template_meta_missing" not in data
        assert data["warnings"] == warnings

    def test_attach_meta_missing_without_business_warnings(self):
        data = {"imported": 1}
        sv._attach_template_meta_warning(data, {}, False)
        assert data["template_meta_missing"] is True
        assert [w["code"] for w in data["warnings"]] == ["TEMPLATE_META_MISSING"]


class TestImportAllAggregatesWarnings:
    def test_import_all_keeps_duplicate_warnings_with_template_meta(self):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "population"
        ws.append(["总户数", "总人数"])
        ws.append([100, 200])
        ws.append([120, 250])
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)

        class _FakeUpload:
            async def read(self, size=-1):
                return buf.read(size)

        with patch.object(sv, "_get_village_or_404", return_value=MagicMock()), \
                patch.object(sv, "read_metadata", return_value={"year": "2025", "section": "all"}), \
                patch.object(sv, "_save_section_data", MagicMock()), \
                patch.object(sv, "safe_commit", MagicMock()):
            resp = asyncio.run(
                sv.import_all_sections_data(
                    village_id=1,
                    year=2025,
                    file=_FakeUpload(),
                    current_user=MagicMock(),
                    db=MagicMock(),
                )
            )
        data = resp["data"]
        assert data["imported"] == 2
        assert "template_meta_missing" not in data
        assert [w["code"] for w in data["warnings"]] == ["DUPLICATE_ROW"]
        assert data["warnings"][0]["section_key"] == "population"


class TestDuplicatePolicy:
    def test_defaults_to_warn(self, monkeypatch):
        monkeypatch.delenv("SECTION_IMPORT_DUPLICATE_POLICY", raising=False)
        assert sv._duplicate_row_policy() == "warn"

    def test_reject_value(self, monkeypatch):
        monkeypatch.setenv("SECTION_IMPORT_DUPLICATE_POLICY", " Reject ")
        assert sv._duplicate_row_policy() == "reject"

    def test_unknown_value_falls_back_to_warn(self, monkeypatch):
        monkeypatch.setenv("SECTION_IMPORT_DUPLICATE_POLICY", "strict")
        assert sv._duplicate_row_policy() == "warn"

    def test_reject_policy_rejects_second_row(self, monkeypatch):
        monkeypatch.setenv("SECTION_IMPORT_DUPLICATE_POLICY", "reject")
        save = MagicMock()
        monkeypatch.setattr(sv, "_save_section_data", save)
        ws = FakeWS([("总人口", "总户数"), (100, 20), (120, 25)])
        result = sv._import_section_sheet(
            ws, _model(), 1, 2024, MagicMock(), include_errors=True
        )
        assert result["imported"] == 1
        assert result["failed"] == 1
        assert save.call_count == 1
        assert "第 3 行与第 2 行重复" in result["errors"][0]["message"]
        assert "warnings" not in result

    def test_warn_policy_keeps_both_rows(self, monkeypatch):
        monkeypatch.setenv("SECTION_IMPORT_DUPLICATE_POLICY", "warn")
        save = MagicMock()
        monkeypatch.setattr(sv, "_save_section_data", save)
        ws = FakeWS([("总人口", "总户数"), (100, 20), (120, 25)])
        result = sv._import_section_sheet(
            ws, _model(), 1, 2024, MagicMock(), include_errors=True
        )
        assert result["imported"] == 2
        assert result["failed"] == 0
        assert result["warnings"][0]["code"] == "DUPLICATE_ROW"
