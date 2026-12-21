"""年度数据模板与导入校验的单一字段契约。

模板表头、单元格类型和导入解析都从年度数据模型列生成，避免手工维护的
“年份/项目/数值”示例表与真实录入字段脱节。API 层只负责鉴权、读取工作簿
和写库；字段标签、必填校验与模板结构集中在这里。
"""

from __future__ import annotations

import io
import math
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterable, List, Optional, Tuple

from sqlalchemy import Boolean, Float, Integer, Numeric, String


ANNUAL_TEMPLATE_META_SHEET = "_mrrs_meta"

SECTION_TITLES: Dict[str, str] = {
    "population": "人口",
    "income": "收入",
    "force-investment": "帮扶投入",
    "industry": "产业",
    "infrastructure": "基础设施",
    "party-building": "党建",
    "medical": "医疗",
    "consumption": "消费帮扶",
    "employment": "就业",
    "education": "教育",
    "committee": "村委会",
}

# 与 SectionDataForm.vue 的关键字段规则保持一致；导入是服务端最终防线。
SECTION_REQUIRED: Dict[str, Tuple[str, ...]] = {
    "population": ("total_households", "total_population", "resident_population"),
    "income": ("per_capita_income", "collective_income"),
    "industry": ("investment",),
    "infrastructure": ("investment",),
    "party-building": ("investment",),
    "medical": ("investment",),
    "education": ("investment",),
}

SKIP_COLUMNS = frozenset(
    {"id", "supported_village_id", "year", "created_at", "updated_at", "sync_version"}
)


def field_specs(model: Any, section_key: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return the user-editable columns of an annual-data model in model order."""
    required = set(SECTION_REQUIRED.get(section_key or "", ()))
    columns = [col for col in model.__table__.columns if col.name not in SKIP_COLUMNS]
    base_labels = {col.name: field_label(col.comment, col.name) for col in columns}
    label_counts: Dict[str, int] = {}
    for label in base_labels.values():
        label_counts[label] = label_counts.get(label, 0) + 1
    used_labels: set = set()
    specs: List[Dict[str, Any]] = []
    for col in columns:
        label = base_labels[col.name]
        if label_counts[label] > 1:
            # 人口模型里“脱贫不稳定户(户)/(人)”等注释去掉单位后会重名。
            # 重名表头会让导入时列被覆盖到同一属性，故只对重名列保留完整单位。
            label = (col.comment or col.name).strip()
        if label in used_labels:
            # 注释原文也重复时退回到属性名；极端的注释碰撞再加序号，保证唯一。
            stem = f"{base_labels[col.name]}（{col.name}）"
            label = stem
            serial = 2
            while label in used_labels:
                label = f"{stem}#{serial}"
                serial += 1
        used_labels.add(label)
        specs.append(
            {
                "name": col.name,
                "label": label,
                "required": col.name in required,
                "type": type_name(col.type),
            }
        )
    return specs


def field_label(comment: Optional[str], name: str) -> str:
    """与旧导入表头契约一致：模型注释中的括号单位是说明，不是列名的一部分。"""
    if not comment:
        return name
    return comment.split("(")[0].split("（")[0].strip() or name


def type_name(column_type: Any) -> str:
    if isinstance(column_type, Boolean):
        return "是/否"
    if isinstance(column_type, Integer):
        return "整数"
    if isinstance(column_type, (Float, Numeric)):
        return "数值"
    if isinstance(column_type, String):
        return "文本"
    return "文本"


def coerce_cell(model: Any, attr: str, value: Any) -> Tuple[Any, Optional[str]]:  # noqa: C901 - 逐列类型分支
    """Strictly convert one Excel cell.  Blank -> (None, None); invalid -> (None, reason).

    The legacy ``_coerce_section_value`` truncates 12.7 to 12, maps an unknown
    boolean to False and silently turns bad numbers into NULL.  Those behaviours
    are unsafe for imports; this helper rejects the row instead.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, None
    col = model.__table__.columns.get(attr)
    if col is None:
        return value, None
    label = field_label(col.comment, attr)
    col_type = col.type

    if isinstance(col_type, Boolean):
        if isinstance(value, bool):
            return value, None
        token = str(value).strip().lower()
        if token in {"是", "1", "true", "yes", "y"}:
            return True, None
        if token in {"否", "0", "false", "no", "n"}:
            return False, None
        return None, f"{label}只能填写“是”或“否”"

    if isinstance(col_type, Integer) or isinstance(col_type, (Float, Numeric)):
        if isinstance(value, bool):
            return None, f"{label}必须是数字"
        try:
            number = Decimal(str(value).strip())
        except (InvalidOperation, ValueError, TypeError):
            return None, f"{label}必须是数字"
        if not number.is_finite():
            return None, f"{label}必须是有限数字，不能为 NaN 或无穷大"
        is_integer = isinstance(col_type, Integer)
        if is_integer:
            if number != number.to_integral_value():
                return None, f"{label}必须是整数"
            return int(number), None
        converted = float(number)
        if not math.isfinite(converted):
            return None, f"{label}超出可保存的数值范围"
        return converted, None

    if isinstance(col_type, String):
        if not isinstance(value, str):
            return None, f"{label}必须是文本"
        cleaned = value.strip()
        max_length = getattr(col_type, "length", None)
        if max_length and len(cleaned) > max_length:
            return None, f"{label}长度不能超过 {max_length} 个字符"
        return cleaned, None
    return value, None


def validate_record(
    model: Any,
    data: Dict[str, Any],
    existing: Any = None,
    section_key: Optional[str] = None,
) -> List[str]:
    """Business rules shared by template imports after per-cell conversion."""
    if not section_key:
        return []
    errors: List[str] = []
    labels = {
        col.name: field_label(col.comment, col.name)
        for col in model.__table__.columns
        if col.name not in SKIP_COLUMNS
    }
    if existing is None:
        missing = [labels.get(attr, attr) for attr in SECTION_REQUIRED.get(section_key, ()) if attr not in data]
        if missing:
            errors.append("缺少必填字段：" + "、".join(missing))
    for attr, value in data.items():
        col = model.__table__.columns.get(attr)
        if col is not None and isinstance(col.type, (Integer, Float, Numeric)) and value is not None and value < 0:
            errors.append(f"{labels.get(attr, attr)}不能为负数")
    if section_key == "population":
        total = data.get("total_population")
        resident = data.get("resident_population")
        if total is None and existing is not None:
            total = _numeric_attr(existing, "total_population")
        if resident is None and existing is not None:
            resident = _numeric_attr(existing, "resident_population")
        if total is not None and total <= 0:
            errors.append("总人数必须大于 0")
        if total is not None and resident is not None and resident > total:
            errors.append("常住人口不能超过总人数")
    return errors


def _numeric_attr(row: Any, attr: str) -> Optional[float]:
    value = getattr(row, attr, None)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _sheet_aliases(model_map: Dict[str, Any]) -> Dict[str, str]:
    aliases: Dict[str, str] = {}
    for key, model in model_map.items():
        for alias in (key, key.replace("-", "_"), model.__tablename__, SECTION_TITLES.get(key, "")):
            if alias:
                aliases[alias.strip().lower()] = key
    return aliases


def resolve_sheet_section(name: str, model_map: Dict[str, Any]) -> Optional[str]:
    return _sheet_aliases(model_map).get(str(name).strip().lower())


def build_workbook(keys: Iterable[str], model_map: Dict[str, Any], year: int) -> Any:
    """Build a styled workbook whose headers equal the real import label map."""
    import openpyxl
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    keys = list(keys)
    if not keys or any(key not in model_map for key in keys):
        raise ValueError("年度数据模板板块列表为空或包含未知板块")
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    header_fill = PatternFill("solid", fgColor="1F4E3D")
    title_font = Font(bold=True, size=14, color="1F4E3D")
    guide_rows: List[List[Any]] = [
        ["工作表（板块标识）", "模板表头", "字段名", "类型", "是否必填", "填写说明"],
    ]

    for key in keys:
        model = model_map[key]
        specs = field_specs(model, key)
        ws = wb.create_sheet(title=key)
        last_col = get_column_letter(len(specs))
        ws["A1"] = f"{year} 年 {SECTION_TITLES.get(key, key)}年度数据填报表（板块：{key}）"
        ws["A1"].font = title_font
        ws.merge_cells(f"A1:{last_col}1")
        ws["A2"] = (
            "先在页面选择与本表相同的年度，再下载并导入；星号 * 为必填项。"
            "空白单元格表示不修改该字段（新记录仍须填写全部必填项）；要改成 0 请显式填 0。"
            "数字列不可填文本，负数、非整数和超长文本会被逐行拒绝。"
        )
        ws["A2"].alignment = Alignment(wrap_text=True)
        ws.merge_cells(f"A2:{last_col}2")
        ws.row_dimensions[1].height = 26
        ws.row_dimensions[2].height = 46
        for index, spec in enumerate(specs, 1):
            cell = ws.cell(row=3, column=index, value=("*" if spec["required"] else "") + spec["label"])
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.comment = Comment(
                f"字段：{spec['name']}\n类型：{spec['type']}\n"
                f"必填：{'是' if spec['required'] else '否'}",
                "MRRS",
            )
            ws.column_dimensions[get_column_letter(index)].width = min(
                max(16, len(spec["label"]) * 2 + 4), 46
            )
            guide_rows.append(
                [
                    f"{key} / {SECTION_TITLES.get(key, key)}",
                    ("*" if spec["required"] else "") + spec["label"],
                    spec["name"],
                    spec["type"],
                    "是" if spec["required"] else "否",
                    "星号字段新记录必填" if spec["required"] else "可留空；留空不覆盖已有值",
                ]
            )
        ws.freeze_panes = "A4"
        ws.auto_filter.ref = f"A3:{last_col}3"

        # Drill-down values only: no sample data row, so an uploaded untouched
        # template can never create a fake record.
        integer_dv = DataValidation(type="whole", operator="greaterThanOrEqual", formula1="0")
        decimal_dv = DataValidation(type="decimal", operator="greaterThanOrEqual", formula1="0")
        for index, spec in enumerate(specs, 1):
            if spec["type"] == "整数":
                integer_dv.add(f"{get_column_letter(index)}4:{get_column_letter(index)}1048576")
            elif spec["type"] == "数值":
                decimal_dv.add(f"{get_column_letter(index)}4:{get_column_letter(index)}1048576")
        ws.add_data_validation(integer_dv)
        ws.add_data_validation(decimal_dv)

    guide = wb.create_sheet("使用说明")
    guide["A1"] = f"{year} 年帮扶村年度数据导入说明"
    guide["A1"].font = title_font
    guide.append([])
    for line in (
        "1. 工作簿只用于一个年度、一个帮扶村；请在年度数据页先选中正确年度，再导入。",
        "2. 每个板块工作表只保留表头并向下填写一条本村记录；已有本年度记录时，空白列不覆盖原值。",
        "3. 不读取“使用说明”和隐藏的 _mrrs_meta 工作表；模板年份不符会被拒绝，请重新下载。",
        "4. 导入结果会列出失败行号与原因；失败行不写入，已成功的行可修正后重试。",
        "5. 村委会成员名单不在本模板内，请在“村委会成员”页面维护。",
    ):
        guide.append([line])
        guide.merge_cells(start_row=guide.max_row, start_column=1, end_row=guide.max_row, end_column=6)
        guide.cell(guide.max_row, 1).alignment = Alignment(wrap_text=True)
    guide.append([])
    for row in guide_rows:
        guide.append(row)
    guide.column_dimensions["A"].width = 26
    guide.column_dimensions["B"].width = 36
    guide.column_dimensions["C"].width = 30
    guide.column_dimensions["D"].width = 10
    guide.column_dimensions["E"].width = 10
    guide.column_dimensions["F"].width = 44

    meta = wb.create_sheet(ANNUAL_TEMPLATE_META_SHEET)
    meta.append(["format", "annual-yearly-data-template"])
    meta.append(["year", str(year)])
    meta.append(["section", keys[0] if len(keys) == 1 else "all"])
    meta.sheet_state = "hidden"
    return wb


def workbook_bytes(keys: Iterable[str], model_map: Dict[str, Any], year: int) -> bytes:
    keys = list(keys)
    wb = build_workbook(keys, model_map, year)
    output = io.BytesIO()
    wb.save(output)
    return output.getvalue()


def read_metadata(wb: Any) -> Optional[Dict[str, str]]:
    if ANNUAL_TEMPLATE_META_SHEET not in wb.sheetnames:
        return None
    metadata: Dict[str, str] = {}
    for row in wb[ANNUAL_TEMPLATE_META_SHEET].iter_rows(values_only=True):
        if row and len(row) >= 2 and row[0] is not None:
            metadata[str(row[0])] = "" if row[1] is None else str(row[1])
    if metadata.get("format") != "annual-yearly-data-template":
        return None
    return metadata
