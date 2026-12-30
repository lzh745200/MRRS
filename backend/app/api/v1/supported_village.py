"""帮扶村管理 API 路由"""

# 数据权限过滤已迁移到 app.core.data_scope_adapter.apply_scope_filter()
# 支持组织树展开（org_children 含下级组织），与 school.py 行为一致

import contextlib
import io
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, cast

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File
from fastapi.responses import StreamingResponse, FileResponse
from pydantic import AliasChoices, BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.async_utils import run_in_thread
from app.core.config import settings
from app.core.database import get_db
from app.core.error_messages import HELP_ADMIN, HELP_TECH, four_part
from app.core.response import ok_list, success_response
from app.core.security import get_current_user
from app.core.upload_security import sanitize_filename
from app.utils.upload_helper import read_upload_with_limit
from app.models.user import User
from app.models.audit import AuditAction
from app.utils.common import dict_keys_to_camel, StringHelper
from app.utils.time_utils import utcnow_naive
from app.models.supported_village import (
    SupportedVillage,
    VillagePopulation,
    VillageIncome,
    ForceInvestment,
    IndustrySupport,
    InfrastructureImprovement,
    PartyBuildingSupport,
    MedicalSupport,
    ConsumptionSupport,
    EmploymentSupport,
    EducationSupport,
    VillageCommitteeInfo,
    VillageCommitteeMember,
)
from app.core.data_permission import check_record_access
from app.core.data_permission import apply_scope_filter
from app.api.v1.deps import enforce_admin_include_deleted, build_viewable_because, require_action
from app.schemas.supported_village import SupportedVillageCreate, SupportedVillageUpdate
from app.core.transaction import safe_commit, savepoint
from app.services.approval_workflow_service import ApprovalWorkflowService
from app.services.approval_gate import (
    DELETED_KEY,
    open_change_approval,
    requires_approval,
)
from app.services.yearly_rollforward_service import (
    RollforwardError,
    apply_rollforward,
    build_prefill,
)
from app.services.yearly_data_template_service import (
    SECTION_TITLES,
    SECTION_REQUIRED,
    coerce_cell,
    field_label,
    read_metadata,
    resolve_sheet_section,
    validate_record,
    workbook_bytes,
)

from app.utils.audit_logger import AuditAction as AuditLogAction

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/supported-villages", tags=["帮扶村管理"])

# 禁止写入静态目录的「可被浏览器当文档执行」的扩展名。
# 区块附件落盘在 settings.UPLOAD_DIR/sections，而该目录经 /uploads 静态挂载
# 对外提供（无需鉴权）；允许 .html/.svg 等即形成未认证可达的存储型 XSS。
_BLOCKED_ATTACHMENT_EXTENSIONS = {
    ".html", ".htm", ".xhtml", ".shtml", ".svg", ".xml",
    ".js", ".mjs", ".vbs", ".hta", ".jsp", ".php",
}


# ── 列表排序白名单 ──
# 前端 el-table 以列 prop 名（camelCase）传 sort_by，后端列名为 snake_case；
# 两者都登记。用白名单而非 getattr(model, name)，避免越界解析到非列属性
# （如 metadata / relationship）后在 .asc()/.desc() 处抛错。
_SORTABLE_COLUMNS = {
    "id": SupportedVillage.id,
    "sequence_no": SupportedVillage.sequence_no,
    "sequenceNo": SupportedVillage.sequence_no,
    "department": SupportedVillage.department,
    "support_unit": SupportedVillage.support_unit,
    "supportUnit": SupportedVillage.support_unit,
    "village_name": SupportedVillage.village_name,
    "villageName": SupportedVillage.village_name,
    "county": SupportedVillage.county,
    "city": SupportedVillage.city,
    "region_scope": SupportedVillage.region_scope,
    "regionScope": SupportedVillage.region_scope,
    "created_at": SupportedVillage.created_at,
    "createdAt": SupportedVillage.created_at,
}


def _resolve_village_sort(sort_by: Optional[str], sort_order: Optional[str]):
    """解析列表排序表达式。

    默认（无有效 sort_by）按 ``id`` 倒序——最新创建的记录排在最前。
    历史缺陷：旧实现固定 ``order_by(SupportedVillage.id)`` 升序，新建记录 id 最大、
    落在最后一页，而前端新建成功后会重置到第 1 页，导致"提交成功却看不到新记录"。
    """
    column = _SORTABLE_COLUMNS.get(sort_by) if sort_by else None
    if column is None:
        return SupportedVillage.id.desc()
    return column.desc() if (sort_order or "").lower() == "desc" else column.asc()


def _apply_village_approval_result(db: Session, task) -> None:
    """审批通过后**真正应用**帮扶村变更（W27 真门禁，注册到 ApprovalWorkflowService）。

    ## 为什么需要它
    原实现是空函数 ``_ = (db, task)``：审批「通过/驳回」对帮扶村零效果，而变更在
    提交时已即时落库 —— 审批中心纯装饰（W26 检测 C2「审批伪闭环」）。

    ## change_data 约定（由本模块 update/delete 端点写入）
    * 更新：``{"字段": 新值, ...}``（扁平字典，便于审批页字段级 diff）
    * 删除：``{"__deleted__": True}``

    ## 语义
    * 删除标记 → 置 ``is_active=False`` + ``deleted_at``（与 delete_village 一致）；
    * 否则逐字段 ``setattr``（跳过主键/归属审计列/保留键）；
    * 实体已被并发删除或不存在 → 记 WARNING 并放弃，不抛错（审批不应因实体消失而失败）。
    """
    from app.services.approval_gate import apply_field_changes, is_delete_marker

    data = getattr(task, "change_data", None) or {}
    village_id = getattr(task, "entity_id", None)
    if village_id is None:
        logger.warning("帮扶村审批回写：任务缺少 entity_id（task=%s）", getattr(task, "id", None))
        return

    village = db.query(SupportedVillage).filter(SupportedVillage.id == village_id).first()
    if village is None:
        logger.warning(
            "帮扶村审批回写：记录不存在，放弃（village_id=%s task=%s）",
            village_id, getattr(task, "id", None),
        )
        return

    if is_delete_marker(data):
        village.is_active = False
        village.deleted_at = datetime.now(timezone.utc)
    else:
        applied = apply_field_changes(village, data)
        if applied == 0:
            logger.info(
                "帮扶村审批回写：无字段需要应用（village_id=%s task=%s）",
                village_id, getattr(task, "id", None),
            )
    db.flush()


ApprovalWorkflowService.register_entity_apply_handler("supported_village", _apply_village_approval_result)


class BatchDeleteRequest(BaseModel):
    ids: List[int]
    confirm_password: Optional[str] = ""


class PurgeRequest(BaseModel):
    """彻底删除（回收站清空单条）— 二次密码确认防误删"""
    confirm_password: str = ""


class YearCopyRequest(BaseModel):
    """年度数据复制请求。

    H2d（功能恒 422 修复）：字段名为 camelCase(fromYear/toYear)且必填，但
    CamelToSnakeMiddleware 会把请求体键名转为 from_year/to_year，Pydantic 找
    不到必填 camelCase 字段 → POST /yearly/copy 恒抛 422，年度复制 100% 不可用。
    照搬 TransitionFundingItem(H2b) 样板：populate_by_name + AliasChoices 同时
    兼容中间件转换后的 snake_case 与未经中间件的 camelCase。
    """

    model_config = {"populate_by_name": True}

    fromYear: int = Field(validation_alias=AliasChoices("fromYear", "from_year"))
    toYear: int = Field(validation_alias=AliasChoices("toYear", "to_year"))


class YearlySectionData(BaseModel):
    """年度区块数据 — 字段由各 section 动态决定，路由层过滤安全属性"""
    year: Optional[int] = None
    model_config = {"extra": "allow"}


class YearlyRollforwardRequest(BaseModel):
    """批量沿用上年年度数据请求。

    字段名以 snake_case 为准（CamelToSnakeMiddleware 会把前端 camelCase 键名转为
    snake_case）；AliasChoices + populate_by_name 同时兼容未经中间件的 camelCase
    直接调用，照搬 YearCopyRequest 的 H2d 修复样板。

    - section_keys：板块白名单（必须属于 _SECTION_MODEL 的 key），非空；
    - from_year：来源年份，缺省为 year-1；与 year 相同则拒绝（无意义复制）；
    - overwrite：写入语义二选一——False（默认）只填空、不覆盖本年度已有非空值；
      True 以上年值覆盖本年度值（前端写入前二次确认）。
    """

    model_config = {"populate_by_name": True}

    section_keys: List[str] = Field(
        ...,
        min_length=1,
        validation_alias=AliasChoices("section_keys", "sectionKeys"),
        description="板块白名单（population/income/... /committee）",
    )
    from_year: Optional[int] = Field(
        None,
        validation_alias=AliasChoices("from_year", "fromYear"),
        description="来源年份，缺省为上一年（year-1）",
    )
    overwrite: bool = Field(
        False,
        validation_alias=AliasChoices("overwrite", "allow_overwrite", "allowOverwrite"),
        description="False=只填空不覆盖本年度已有非空值；True=覆盖本年度值",
    )


# ── 年度数据 Section → Model 映射 ──
_SECTION_MODEL: Dict[str, Any] = {
    "population": VillagePopulation,
    "income": VillageIncome,
    "force-investment": ForceInvestment,
    "industry": IndustrySupport,
    "infrastructure": InfrastructureImprovement,
    "party-building": PartyBuildingSupport,
    "medical": MedicalSupport,
    "consumption": ConsumptionSupport,
    "employment": EmploymentSupport,
    "education": EducationSupport,
    "committee": VillageCommitteeInfo,
}

# ── 导入导出列定义 ──
_IMPORT_COLUMNS = [
    ("village_name", "帮扶村名称"),
    ("department", "部门单位"),
    ("support_unit", "帮扶单位"),
    ("province", "省"),
    ("city", "市"),
    ("county", "县/市"),
    ("township", "乡镇"),
    ("village_category", "村庄类别"),
    ("is_three_regions", "是否三区三州"),
    ("is_key_county", "是否重点帮扶县"),
    ("is_revitalization_tier", "是否振兴梯队"),
    ("longitude", "经度"),
    ("latitude", "纬度"),
    ("altitude", "海拔"),
    ("area_sq_km", "面积(km²)"),
    ("households", "户数"),
    ("description", "备注"),
]

# 预计算，避免重复 destructure
_FIELD_NAMES = [col[0] for col in _IMPORT_COLUMNS]
_HEADER_NAMES = [col[1] for col in _IMPORT_COLUMNS]

# 表头标签 → 模型字段（覆盖官方模板 VILLAGE_FIELDS 19 列 + 旧平铺格式别名）
# 官方模板：表头第 6 行、首列"序号"、表头带必填 * 前缀
_IMPORT_LABEL_MAP = {
    "各部门各单位": "department",
    "部门单位": "department",
    "具体帮扶单位": "support_unit",
    "帮扶单位": "support_unit",
    "定点帮扶村": "village_name",
    "帮扶村名称": "village_name",
    "省": "province",
    "市": "city",
    "县/市": "county",
    "县 / 市": "county",
    "乡镇": "township",
    "地区范围": "region_scope",
    "是否属于三区三州": "is_three_regions",
    "是否三区三州": "is_three_regions",
    "是否属于边疆地区": "is_border_area",
    "是否属于民族地区": "is_ethnic_area",
    "是否属于革命地区": "is_revolutionary_area",
    "是否属于160个国家乡村振兴重点帮扶县": "is_key_county",
    "是否重点帮扶县": "is_key_county",
    "是否振兴梯队": "is_revitalization_tier",
    "省级乡村振兴示范创建对象": "is_provincial_demo",
    "百村示范创建对象": "is_hundred_village_demo",
    "梯次振兴发展对象": "is_tiered_development",
    "是否跨省": "is_cross_province",
    "是否跨市": "is_cross_city",
    "是否跨大单位协作帮扶": "is_cross_unit_cooperation",
    "是否纳入总盘子": "is_in_overall_plan",
    "2021年以来获得的国家或省级表彰": "honors",
    "经度": "longitude",
    "纬度": "latitude",
}

_BOOL_IMPORT_FIELDS = frozenset({
    "is_three_regions", "is_border_area", "is_ethnic_area", "is_revolutionary_area",
    "is_key_county", "is_revitalization_tier", "is_provincial_demo",
    "is_hundred_village_demo", "is_tiered_development", "is_cross_province",
    "is_cross_city", "is_cross_unit_cooperation", "is_in_overall_plan",
})


class _ImportRowRejected(Exception):
    """M6：导入行业务性拒绝（重名/校验失败）——用于触发 SAVEPOINT 回滚该行。"""


# 年度数据辅助函数中需要跳过的元数据列
_SKIP_COLUMNS = frozenset({"id", "supported_village_id", "year", "created_at", "updated_at"})


# ═══════════════════════════════════════════════════════════════
#  辅助函数
# ═══════════════════════════════════════════════════════════════

def _get_section_data(db: Session, model: Any, village_id: int, year: int) -> Optional[Dict]:
    row = db.query(model).filter(
        model.supported_village_id == village_id, model.year == year
    ).first()
    if not row:
        return None
    result = {}
    for col in model.__table__.columns:
        if col.name in _SKIP_COLUMNS:
            continue
        val = getattr(row, col.name)
        result[col.name] = val
    # 村委会板块：加载成员列表
    if model is VillageCommitteeInfo:
        members = db.query(VillageCommitteeMember).filter(
            VillageCommitteeMember.committee_info_id == row.id
        ).all()
        result["members"] = [
            dict_keys_to_camel({
                "name": m.name,
                "position": m.position,
                "phone": m.phone,
                "is_veteran": m.is_veteran,
                "remark": m.remark,
            })
            for m in members
        ]
    return dict_keys_to_camel(result)


def _copy_section_data(db: Session, model: Any, village_id: int, from_year: int, to_year: int) -> bool:
    src = db.query(model).filter(
        model.supported_village_id == village_id, model.year == from_year
    ).first()
    if not src:
        return False
    existing = db.query(model).filter(
        model.supported_village_id == village_id, model.year == to_year
    ).first()
    if existing:
        return False
    new_row = model()
    new_row.supported_village_id = village_id
    new_row.year = to_year
    for col in model.__table__.columns:
        if col.name in _SKIP_COLUMNS:
            continue
        setattr(new_row, col.name, getattr(src, col.name, None))
    db.add(new_row)
    return True


def _save_section_data(db: Session, model: Any, village_id: int, year: int, data: dict):
    row = db.query(model).filter(
        model.supported_village_id == village_id, model.year == year
    ).first()
    if not row:
        row = model()
        row.supported_village_id = village_id
        row.year = year
        db.add(row)
    # 处理村委会成员子表
    members_data = data.pop("members", None)
    # 将 camelCase 键转为 snake_case 以匹配模型属性名
    snake_data = {}
    for key, value in data.items():
        if key in _SKIP_COLUMNS:
            continue
        snake_key = StringHelper.to_snake_case(key) if hasattr(key, 'upper') else key
        snake_data[snake_key] = value
    for key, value in snake_data.items():
        if hasattr(row, key):
            setattr(row, key, value)
        else:
            # H6：未知字段不再静默跳过——显式记录 warning，避免 schema/模型字段漂移
            # 导致"以为保存成功实际未落库"（如旧 VillageIncome.total_income 幽灵字段）
            logger.warning(
                "_save_section_data: 字段 '%s' 在 %s 模型上不存在，已跳过"
                "（village_id=%s, year=%s）",
                key, getattr(model, "__name__", model), village_id, year,
            )
    if members_data is not None and model is VillageCommitteeInfo:
        # 新建行需先 flush 拿到主键，成员才能正确外键关联
        if row.id is None:
            db.flush()
        # 清除旧成员，写入新成员
        db.query(VillageCommitteeMember).filter(
            VillageCommitteeMember.committee_info_id == row.id
        ).delete()
        for m in members_data:
            if isinstance(m, dict):
                # H2c：CamelToSnakeMiddleware 会递归转换数组内键名
                # （isVeteran→is_veteran），原代码硬编码读 camelCase 的 isVeteran
                # 恒取不到 → 退役军人标记静默落库 False。与顶层字段一致，对成员
                # 子表键先做 to_snake_case 归一化，再读 snake_case（保留 camelCase 兜底
                # 以兼容未经中间件的直接调用）。
                nm = {}
                for k, v in m.items():
                    nk = StringHelper.to_snake_case(k) if hasattr(k, "upper") else k
                    nm[nk] = v
                member = VillageCommitteeMember(
                    committee_info_id=row.id,
                    supported_village_id=village_id,
                    name=nm.get("name", ""),
                    position=nm.get("position", ""),
                    phone=nm.get("phone", ""),
                    is_veteran=bool(nm.get("is_veteran", nm.get("isVeteran", False))),
                    remark=nm.get("remark", ""),
                )
                db.add(member)
    return row


def _village_to_diff_dict(village: SupportedVillage) -> Dict[str, Any]:
    """帮扶村字段级 Diff 快照（排除审计元数据列）"""
    skip = frozenset({"id", "organization_id", "created_by", "created_at", "updated_at", "is_active"})
    result = {}
    for col in SupportedVillage.__table__.columns:
        if col.name in skip:
            continue
        result[col.name] = getattr(village, col.name, None)
    return dict_keys_to_camel(result)


def _record_village_change(
    db: Session,
    action: Any,
    current_user: User,
    village: SupportedVillage,
    old_data: Optional[Dict[str, Any]] = None,
    new_data: Optional[Dict[str, Any]] = None,
    detail: Optional[str] = None,
):
    """记录帮扶村字段级变更历史（与项目/经费一致的审计留痕）"""
    from app.services.audit_enhancement_service import AuditEnhancementService

    AuditEnhancementService.log_entity_changes(
        db,
        action,
        current_user,
        "supported_village",
        str(village.id),
        old_data,
        new_data,
        detail=detail,
    )


def _get_village_or_404(db: Session, village_id: int, current_user: User = None) -> SupportedVillage:
    """根据 ID 获取帮扶村，不存在时抛 404；存在但跨组织时抛 403（数据隔离）。"""
    from sqlalchemy.orm import selectinload

    village = (
        db.query(SupportedVillage)
        .filter(SupportedVillage.id == village_id)
        .options(selectinload(SupportedVillage.organization))
        .first()
    )
    if not village:
        raise HTTPException(status_code=404, detail="帮扶村不存在")
    # 数据权限校验：非本组织/非本人创建且非管理员 → 403（区分"不存在"与"越权"）
    if current_user is not None and not check_record_access(
        village, current_user, owner_field="created_by", dept_field="organization_id"
    ):
        raise HTTPException(status_code=403, detail="无权访问该帮扶村")
    return village


async def _invalidate_village_cache():
    """清除帮扶村列表缓存，确保写操作后立即可见"""
    import os
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    try:
        from app.core.cache import get_cache_service
        _cache = await get_cache_service()
        await _cache.delete_by_prefix("villages:list:")
    except Exception as e:
        logger.debug("清理帮扶村列表缓存失败: %s", e)


def _find_village_header_row(ws) -> tuple:
    """探测表头行，返回 (header_row_idx, col_map: {field_name: col_index})。

    官方模板：第 1-5 行为装饰标题区，第 6 行表头（带 * 前缀），第 7 行示例行。
    用户自制平铺文件：第 1 行表头。按表头标签驱动列映射，避免位置错位。
    探测失败回退：假定第 1 行表头、按 _IMPORT_COLUMNS 位置映射（旧行为）。
    """
    for idx, row in enumerate(ws.iter_rows(min_row=1, max_row=10, values_only=True), start=1):
        col_map: Dict[str, int] = {}
        for col_idx, cell in enumerate(row):
            if cell is None:
                continue
            label = str(cell).lstrip("*").strip()
            field = _IMPORT_LABEL_MAP.get(label)
            if field and field not in col_map:
                col_map[field] = col_idx
        if "village_name" in col_map:
            return idx, col_map
    # 回退：旧平铺格式（无表头识别时按位置映射）
    return 1, {name: i for i, name in enumerate(_FIELD_NAMES)}


def _process_import_row(
    row: tuple, col_map: Dict[str, int], db: Session, row_idx: int, current_user=None
):
    """处理单行导入数据（表头驱动列映射）。返回 (success, error_msg)"""
    values: Dict[str, Any] = {}
    for field_name, col_idx in col_map.items():
        val = row[col_idx] if col_idx < len(row) else None
        if val is not None and isinstance(val, str):
            val = val.strip()
        if field_name in _BOOL_IMPORT_FIELDS:
            # 空单元格保持 None（不写 False），有值才解析布尔
            if val is None or (isinstance(val, str) and not val):
                val = None
            else:
                val = str(val).strip() in ("是", "1", "True", "true", "yes", "Y")
        values[field_name] = val
    if not values.get("village_name"):
        return False, f"第{row_idx}行: 帮扶村名称不能为空"
    # 字段长度校验（与手工创建 schema 对齐，防止超长数据绕过校验入库）
    _import_max_lengths = {
        "village_name": 200, "sequence_no": 50, "department": 100,
        "support_unit": 200, "province": 50, "city": 50, "county": 50,
        "township": 50, "support_contact": 50, "support_contact_phone": 20,
    }
    for _f, _max in _import_max_lengths.items():
        _v = values.get(_f)
        if isinstance(_v, str) and len(_v) > _max:
            return False, f"第{row_idx}行: 字段 '{_f}' 长度超过 {_max} 字符限制（实际 {len(_v)} 字符）"
    existing = db.query(SupportedVillage).filter(
        SupportedVillage.village_name == values["village_name"],
        SupportedVillage.county == values.get("county"),
        SupportedVillage.is_active == True,  # noqa: E712
    ).first()
    if existing:
        return False, f"第{row_idx}行: 帮扶村 '{values['village_name']}' 已存在，跳过"
    village = SupportedVillage(**{k: v for k, v in values.items() if v is not None})
    # 归属字段：与手工创建一致，保证导入者在数据权限范围内可见/可编辑
    if current_user is not None:
        village.organization_id = getattr(current_user, "organization_id", None)
        village.created_by = getattr(current_user, "id", None)
    db.add(village)
    return True, None


# ═══════════════════════════════════════════════════════════════
#  列表 & 筛选选项（无路径参数，必须在 /{village_id} 之前注册）
# ═══════════════════════════════════════════════════════════════


@router.get("")
async def list_villages(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    keyword: Optional[str] = None,
    department: Optional[str] = None,
    county: Optional[str] = None,
    is_revitalization_tier: Optional[bool] = None,
    is_three_regions: Optional[bool] = None,
    is_ethnic_area: Optional[bool] = None,
    is_key_county: Optional[bool] = None,
    year_start: Optional[int] = None,
    sort_by: Optional[str] = None,
    sort_order: Optional[str] = None,
    with_summary: bool = Query(False),
    isRevitalizationTier: Optional[bool] = None,  # 兼容旧参数名
    include_deleted: bool = Depends(enforce_admin_include_deleted),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """获取帮扶村列表（分页、筛选）"""
    # 缓存：帮扶村日级更新，TTL 120s
    # 跳过测试环境——模块级缓存单例会在测试间泄漏状态
    import hashlib
    import json
    import os
    # 兼容旧 camelCase 参数名（新代码统一 snake_case）——缓存 key 与过滤共用
    tier = is_revitalization_tier if is_revitalization_tier is not None else isRevitalizationTier
    _ckey = None
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        from app.core.cache import get_cache_service
        _cache = await get_cache_service()
        try:
            _key_data = json.dumps(
                [keyword, department, county, tier, is_three_regions, is_ethnic_area,
                 is_key_county, include_deleted, year_start, with_summary,
                 sort_by, sort_order],
                default=str,
            ).encode()
            # 缓存键必须按「数据权限主体」隔离：同一组织内 admin 的数据域是
            # 「本组织及子树」，user/viewer 是「仅本人」（见 core.data_permission
            # .apply_scope_filter → OWN）。历史键只含 organization_id，同组织内
            # 跨角色会命中同一键：管理员先查后，普通用户/访客即可读到管理员的
            # 整组织列表（R29 探测实测数据泄漏）。对齐 policy.py 的
            # policies:list:{user_id} 既有正确做法，按用户隔离。
            _cache_scope = getattr(current_user, "id", None) or 0
            _hash = hashlib.md5(_key_data, usedforsecurity=False).hexdigest()
            _ckey = f"villages:list:{_cache_scope}:{page}:{page_size}:{_hash}"
            _cached = await _cache.get(_ckey)
            if _cached is not None:
                return _cached
        except (TypeError, ValueError):
            _ckey = None

    # include_deleted 已由 enforce_admin_include_deleted 依赖收敛：非管理员自动降级为 False
    from sqlalchemy.orm import selectinload

    # organization 关系为 lazy="noload", 列表序列化需读取组织名, 必须显式预加载
    query = db.query(SupportedVillage).options(selectinload(SupportedVillage.organization))
    # 数据权限过滤（统一使用 data_scope_adapter，支持 org_children 含下级组织）
    query = apply_scope_filter(query, current_user, SupportedVillage, db=db)

    # 默认过滤软删记录（is_active=False），include_deleted=True 时显示全部
    if not include_deleted:
        query = query.filter(SupportedVillage.is_active == True)  # noqa: E712

    if keyword:
        like = f"%{keyword}%"
        query = query.filter(
            SupportedVillage.village_name.ilike(like)
            | SupportedVillage.support_unit.ilike(like)
        )
    if department:
        query = query.filter(SupportedVillage.department == department)
    if county:
        query = query.filter(SupportedVillage.county == county)
    if year_start is not None:
        # created_at 是 UTC 墙钟；年度筛选是本地日历语义。先取本地与 UTC 的
        # 固定偏移，再把本地年界平移到 UTC，避免 UTC+8 元旦 00:00-08:00 归错年。
        local_offset = timedelta(
            seconds=round((datetime.now() - utcnow_naive()).total_seconds())
        )
        year_begin = datetime(year_start, 1, 1) - local_offset
        year_end = datetime(year_start + 1, 1, 1) - local_offset
        query = query.filter(
            SupportedVillage.created_at >= year_begin,
            SupportedVillage.created_at < year_end,
        )
    # 兼容旧 camelCase 参数名（新代码统一 snake_case）
    if tier is not None:
        query = query.filter(SupportedVillage.is_revitalization_tier == bool(tier))
    if is_three_regions is not None:
        query = query.filter(SupportedVillage.is_three_regions == bool(is_three_regions))
    if is_ethnic_area is not None:
        query = query.filter(SupportedVillage.is_ethnic_area == bool(is_ethnic_area))
    if is_key_county is not None:
        query = query.filter(SupportedVillage.is_key_county == bool(is_key_county))

    summary = None
    if with_summary:
        # H1：KPI「总投入」口径改为 SupportedVillage.transition_fund_military_total +
        # transition_fund_local_total 求和——这是录入表单 save_transition_funding 的唯一
        # 写入目标；此前误读从未被任何生产路径写入的 SupportFunding 子表，导致
        # summary["total_investment"] 恒为 0。复用已应用 apply_scope_filter(数据隔离) +
        # is_active==True 过滤的 query，一并消除原 fund_agg 全局无隔离求和的越权隐患。
        fund_agg = (
            query.with_entities(
                func.coalesce(func.sum(SupportedVillage.transition_fund_military_total), 0),
                func.coalesce(func.sum(SupportedVillage.transition_fund_local_total), 0),
            ).first()
        )
        agg = (
            query.with_entities(
                func.count(SupportedVillage.id),
                func.count(func.distinct(SupportedVillage.county)),
                func.count(func.distinct(SupportedVillage.department)),
            ).first()
        )
        summary = {
            "total": int(agg[0] or 0),
            "total_investment": round(float(fund_agg[0] or 0) + float(fund_agg[1] or 0), 4),
            "county_count": int(agg[1] or 0),
            "department_count": int(agg[2] or 0),
        }

    total = query.count()
    # Model-level lazy="selectin" on SupportedVillage relationships prevents
    # N+1 queries when accessing yearly-data backrefs during iteration/serialization.
    items = (
        query
        .order_by(_resolve_village_sort(sort_by, sort_order))
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    # 返回统一 envelope：{code:200, data:{items,total,page,page_size}, message}
    result = ok_list(
        items=[
            v.to_dict() if hasattr(v, "to_dict") else {"id": v.id, "village_name": v.village_name}
            for v in items
        ],
        total=total,
        page=page,
        page_size=page_size,
        extra={"summary": summary} if summary is not None else None,
    )
    if _ckey is not None:
        await _cache.set(_ckey, result, ttl=120)
    return result


@router.get("/filter-options")
async def get_filter_options(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """获取筛选选项（部门、县市列表）

    数据隔离：仅返回当前用户数据范围内的部门/县市，避免跨组织泄露。
    """
    # 基础查询应用数据范围过滤，再投影到 department/county 列
    base_query = db.query(SupportedVillage)
    base_query = apply_scope_filter(base_query, current_user, SupportedVillage, db=db)
    base_query = base_query.filter(SupportedVillage.is_active == True)  # noqa: E712

    departments = (
        base_query.with_entities(SupportedVillage.department)
        .filter(SupportedVillage.department.isnot(None))
        .distinct()
        .all()
    )
    counties = (
        base_query.with_entities(SupportedVillage.county)
        .filter(SupportedVillage.county.isnot(None))
        .distinct()
        .all()
    )
    return success_response(
        data={
            "departments": [d[0] for d in departments if d[0]],
            "counties": [c[0] for c in counties if c[0]],
            "years": sorted(
                {
                    int(row[0])
                    for row in base_query.with_entities(
                        func.substr(SupportedVillage.created_at, 1, 4)
                    )
                    .distinct()
                    .all()
                    if row and row[0] and str(row[0]).isdigit()
                },
                reverse=True,
            ),
        }
    )


@router.get("/options/dropdown")
async def get_village_dropdown(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """获取帮扶村下拉选项（id + name + county，供前端 Select 使用）

    数据隔离：仅返回当前用户数据范围内的帮扶村，避免跨组织泄露。
    """
    query = db.query(
        SupportedVillage.id,
        SupportedVillage.village_name,
        SupportedVillage.county,
    )
    query = apply_scope_filter(query, current_user, SupportedVillage, db=db)
    villages = (
        query.filter(SupportedVillage.is_active == True)  # noqa: E712
        .order_by(SupportedVillage.id)
        .all()
    )
    items = [
        {"id": v[0], "name": v[1], "county": v[2] or ""}
        for v in villages
    ]
    return ok_list(items, len(items))


@router.get("/import-template")
async def download_import_template():
    """下载导入模板（委托 ExcelTemplateService）"""
    from fastapi.responses import Response
    from app.services.excel_template_service import ExcelTemplateService
    content = ExcelTemplateService().generate_village_template()
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename*=UTF-8''supported_village_import_template.xlsx"},
    )


@router.post("/import")
async def import_villages(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """从 Excel 导入帮扶村"""
    from app.core.office_formats import is_spreadsheet_upload, spreadsheet_upload_hint

    if not is_spreadsheet_upload(file.filename):
        raise HTTPException(status_code=400, detail=spreadsheet_upload_hint())
    # R2 第二层：分块读取 + 滚动计数（原一次性读完，超高压缩比 xlsx 可致 OOM）。
    # 放在 try 之外：超限 413 必须在解析兜底之前抛出。
    contents = await read_upload_with_limit(
        file, settings.MAX_FILE_SIZE, limit_label="Excel 导入文件"
    )
    try:
        from app.services.office_reader import load_workbook_any

        # .xlsx / .xls / WPS .et 统一按容器魔数解析
        wb = await run_in_thread(load_workbook_any, contents, getattr(file, "filename", None))
        ws = wb.active
    except Exception:
        raise HTTPException(status_code=400, detail="无法解析 Excel 文件，请检查文件格式")
    header_row, col_map = _find_village_header_row(ws)
    rows = list(ws.iter_rows(min_row=header_row + 1, values_only=True))
    if not rows:
        raise HTTPException(status_code=400, detail="Excel 文件中没有数据行，请至少添加一行数据")
    imported = 0
    errors = []
    for row_idx, row in enumerate(rows, start=header_row + 1):
        if not any(row):
            continue
        # 跳过模板示例行（行尾标注"← 示例行（导入时自动跳过）"）与说明/页脚行
        if any(
            isinstance(c, str) and ("示例行" in c or "填写说明" in c or "帮扶管理信息系统 v" in c)
            for c in row
        ):
            continue
        try:
            # M6：每行包裹 SAVEPOINT（app.core.transaction.savepoint）——某行 db.add 后
            # 抛异常时仅回滚该行的脏对象，不随最终 safe_commit 落库产生半条数据。
            with savepoint(db):
                success, error_msg = _process_import_row(row, col_map, db, row_idx, current_user)
                if not success:
                    # 业务性跳过（重名/名称为空/超长）：主动抛出行内异常触发 SAVEPOINT 回滚
                    raise _ImportRowRejected(error_msg or f"第{row_idx}行: 校验失败")
            imported += 1
        except Exception as e:
            logger.warning('import_villages 兜底失败（已降级）: %s', e, exc_info=True)
            # savepoint 已将原始异常包装为 DatabaseError(raise ... from e)；
            # 取 __cause__ 还原可读的行内错误信息，避免消息嵌套重复
            cause = getattr(e, "__cause__", None) or e
            msg = str(cause)
            errors.append(msg if msg.startswith("第") else f"第{row_idx}行: {msg}")
    safe_commit(db)
    await _invalidate_village_cache()
    # W27：批量导入是数据装载操作（逐行写库已生效），**不再**创建审批任务 ——
    # entity_id=0 的任务无实体可回写，属伪任务（W26 检测 C2）。
    # 导入结果由响应体的 imported/failed/errors 与 work_log 留痕。
    return success_response(
        data={"imported": imported, "failed": len(errors), "errors": errors},
        message=f"成功导入 {imported} 条记录" + (f"，{len(errors)} 条跳过" if errors else ""),
    )


@router.post("/batch-delete")
async def batch_delete_villages(
    data: BatchDeleteRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """批量软删帮扶村（**仅管理员**；二次密码确认防误删）

    W27：批量删除是**绕过单条审批门**的高危路径，故收紧为管理员专属。
    非管理员请走单条 ``DELETE /supported-villages/{id}``（会进入审批门，通过后生效）。
    """
    from app.core.permission_utils import require_admin

    require_admin(current_user)
    if not data.ids:
        raise HTTPException(status_code=400, detail="请提供要删除的ID列表")
    # 二次确认：校验当前用户密码（单机共用电脑防误删，与组织删除对齐）
    from app.core.security import verify_password
    if not data.confirm_password or not verify_password(
        data.confirm_password, getattr(current_user, "hashed_password", "") or ""
    ):
        raise HTTPException(status_code=400, detail="二次确认失败：密码不正确")
    query = db.query(SupportedVillage).filter(SupportedVillage.id.in_(data.ids))
    # 数据权限过滤：仅允许操作本组织/本人创建的记录，防止跨组织批量删除
    query = apply_scope_filter(query, current_user, SupportedVillage, db=db)
    deleted_count = query.update(
        {"is_active": False, "deleted_at": datetime.now(timezone.utc)},
        synchronize_session=False,
    )
    safe_commit(db)
    await _invalidate_village_cache()
    # W27：管理员直通不建伪审批任务（entity_id=0 的任务本无意义）；
    # 审计由下方即时备份 + work_log 承担。
    # 单机防丢失：批量删除后触发一次即时备份
    if deleted_count:
        from app.services.immediate_backup import trigger_immediate_backup

        trigger_immediate_backup(description=f"批量删除帮扶村{deleted_count}条后备份", delay=1.0)
    return success_response(
        data={"deleted": deleted_count},
        message=f"已删除 {deleted_count} 条记录",
    )


# ═══════════════════════════════════════════════════════════════
#  单个帮扶村 CRUD（/{village_id} 必须在所有显式路径之后注册）
# ═══════════════════════════════════════════════════════════════


@router.get("/{village_id}")
async def get_village(
    village_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """获取帮扶村详情（含已软删记录，管理员可见时附带 viewableBecause 元数据）"""
    village = _get_village_or_404(db, village_id, current_user)
    data = village.to_dict() if hasattr(village, "to_dict") else {"id": village.id}
    # 管理员查看已软删记录时附带可见性元数据，便于前端审计展示
    data["viewableBecause"] = build_viewable_because(current_user, village)
    return success_response(data=data)


@router.post("", dependencies=[Depends(require_action("villages:write", module="villages"))])
async def create_village(
    data: SupportedVillageCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """创建帮扶村"""
    village = SupportedVillage(**data.model_dump())
    # 强制写入数据归属字段，确保新记录纳入组织隔离体系
    village.organization_id = getattr(current_user, "organization_id", None)
    village.created_by = current_user.id
    db.add(village)
    safe_commit(db)
    db.refresh(village)
    await _invalidate_village_cache()
    _record_village_change(
        db, AuditAction.CREATE, current_user, village, new_data=_village_to_diff_dict(village),
        detail=f"创建帮扶村: {village.village_name}",
    )
    # W27：创建是增量操作，即时生效；**不再**创建审批任务。
    # 真门禁只覆盖 update/delete（非管理员）—— 门控"创建"需要占位实体机制
    # （实体尚无 id，审批任务无法引用），故创建保持直通并移除伪任务。
    return success_response(data={"id": village.id}, message="创建成功")


@router.put("/{village_id}", dependencies=[Depends(require_action("villages:write", module="villages"))])
async def update_village(
    village_id: int,
    data: SupportedVillageUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """更新帮扶村（过渡状态变更需管理员权限 + 写入审计日志）

    W27 真门禁：非管理员的变更**不落库**，登记待审批任务，审批通过后由
    ``_apply_village_approval_result`` 写入；管理员直通（单机运维闭环）。
    """
    village = _get_village_or_404(db, village_id, current_user)
    # R2：回收站中的（已软删）帮扶村不可经 PUT 修改 —— 否则删除态记录可被
    # 静默改写甚至"复活"（is_active 可被回传为 True），与回收站/审计语义冲突。
    if not village.is_active:
        raise HTTPException(status_code=409, detail="该帮扶村已在回收站中，不能修改")
    update_dict = data.model_dump(exclude_unset=True)
    old_snapshot = _village_to_diff_dict(village)

    # ── 过渡状态变更强制审批检查 ──
    if "transition_status" in update_dict:
        from app.api.v1.deps import require_manager_role
        require_manager_role(current_user)
        old_status = village.transition_status or "none"
        new_status = update_dict["transition_status"]

        # 记录审计日志
        from app.utils.audit_logger import AuditLogger
        AuditLogger.log(
            action=AuditLogAction.VILLAGE_TRANSITION_CHANGE,
            user_id=current_user.id,
            username=current_user.username,
            resource_type="supported_village",
            resource_id=village_id,
            details={
                "old_transition_status": old_status,
                "new_transition_status": new_status,
                "village_name": village.village_name,
            },
        )

    # ── W27 真门禁：非管理员不落库，只登记待审批变更 ──
    if requires_approval(current_user):
        pending_task_id = open_change_approval(
            db,
            current_user=current_user,
            entity_type="supported_village",
            entity_id=cast(int, village.id),
            title=f"帮扶村变更：{village.village_name}",
            change_data=update_dict,
            original_data=old_snapshot,
        )
        return success_response(
            data={"id": village.id, "approval_task_id": pending_task_id,
                  "pending_approval": True},
            message="变更已提交审批，审批通过后生效",
        )

    for key, value in update_dict.items():
        if key == "id":
            continue
        if hasattr(village, key):
            setattr(village, key, value)
        else:
            # H6：未知字段不再静默跳过——显式记录 warning，防止字段漂移导致数据未落库
            logger.warning(
                "update_village: 字段 '%s' 在 SupportedVillage 模型上不存在，已跳过"
                "（village_id=%s）",
                key, village_id,
            )
    safe_commit(db)
    await _invalidate_village_cache()
    _record_village_change(
        db, AuditAction.UPDATE, current_user, village,
        old_data=old_snapshot, new_data=_village_to_diff_dict(village),
        detail=f"更新帮扶村: {village.village_name}",
    )
    # W27：管理员直通路径**不再**创建审批任务 —— 变更已生效，再建任务会产生
    # "已通过但无事可做"的伪任务（W26 检测 C2）。审计留痕由 _record_village_change 承担。
    return success_response(data={"id": village.id}, message="更新成功")


@router.delete("/{village_id}", dependencies=[Depends(require_action("villages:write", module="villages"))])
async def delete_village(
    village_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """软删帮扶村（置 is_active=False，保留关联数据以便恢复/审计）"""
    village = _get_village_or_404(db, village_id, current_user)

    # R2-F1（真实 HTTP 探测 2026-09-13）：对已软删记录重复 DELETE 原实现会
    # 再次创建「帮扶村删除」审批任务并刷新 deleted_at —— 审批队列被垃圾任务
    # 污染、审计时间失真。已在回收站中的记录必须拒绝重复删除。
    if not village.is_active:
        raise HTTPException(status_code=409, detail="该帮扶村已在回收站中，请勿重复删除")

    # ── W27 真门禁：非管理员不落库，只登记删除待审批 ──
    if requires_approval(current_user):
        pending_task_id = open_change_approval(
            db,
            current_user=current_user,
            entity_type="supported_village",
            entity_id=cast(int, village.id),
            title=f"帮扶村删除：{village.village_name}",
            change_data={DELETED_KEY: True, "village_name": village.village_name},
            original_data=_village_to_diff_dict(village),
        )
        return success_response(
            data={"id": village.id, "approval_task_id": pending_task_id,
                  "pending_approval": True},
            message="删除已提交审批，审批通过后生效",
        )

    village.is_active = False
    village.deleted_at = datetime.now(timezone.utc)
    safe_commit(db)
    await _invalidate_village_cache()
    # W27：管理员直通不建伪任务；审计由 work_log / 变更历史承担。
    return success_response(data={"id": village.id}, message="删除成功")


# ── 回收站：恢复 / 彻底删除（仅管理员） ──


def _require_village_in_recycle_bin(village: SupportedVillage) -> None:
    if village.is_active:
        raise HTTPException(status_code=400, detail="该记录不在回收站中")


@router.get("/{village_id}/purge/preview")
async def preview_purge_village(
    village_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """彻底删除预览：返回将级联删除的关联数据统计（仅管理员）"""
    from app.core.permission_utils import require_admin

    require_admin(current_user)
    village = _get_village_or_404(db, village_id, current_user)
    _require_village_in_recycle_bin(village)
    from app.services.village_cascade_delete_service import VillageCascadeDeleteService

    refs = VillageCascadeDeleteService(db).check_village_references(village_id)
    return success_response(
        data={
            "id": village.id,
            "village_name": village.village_name,
            **refs,
        },
    )


@router.post("/{village_id}/restore")
async def restore_village(
    village_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """从回收站恢复软删帮扶村（is_active 置回 True，仅管理员）"""
    from app.core.permission_utils import require_admin

    require_admin(current_user)
    village = _get_village_or_404(db, village_id, current_user)
    _require_village_in_recycle_bin(village)
    old_snapshot = _village_to_diff_dict(village)
    village.is_active = True
    village.deleted_at = None
    safe_commit(db)
    await _invalidate_village_cache()
    _record_village_change(
        db, AuditAction.UPDATE, current_user, village,
        old_data=old_snapshot, new_data=_village_to_diff_dict(village),
        detail=f"从回收站恢复帮扶村: {village.village_name}",
    )
    # W27：恢复端点本身已 require_admin，管理员直通即生效，不再创建审批任务
    # （否则产生"已通过但无事可做"的伪任务，污染审批队列）。
    return success_response(data={"id": village.id}, message="恢复成功")


@router.post("/{village_id}/purge")
async def purge_village(
    village_id: int,
    data: PurgeRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """彻底删除回收站中的帮扶村：物理删除并级联清除全部子表数据（仅管理员 + 密码确认）"""
    from app.core.permission_utils import require_admin

    require_admin(current_user)
    # 二次密码确认（与批量软删一致，防误删）
    from app.core.security import verify_password

    if not data.confirm_password or not verify_password(
        data.confirm_password, getattr(current_user, "hashed_password", "") or ""
    ):
        raise HTTPException(status_code=400, detail="二次确认失败：密码不正确")
    village = _get_village_or_404(db, village_id, current_user)
    _require_village_in_recycle_bin(village)
    village_name = village.village_name
    from app.services.village_cascade_delete_service import VillageCascadeDeleteService

    stats = VillageCascadeDeleteService(db).delete_village_cascade(village_id)
    if not stats.get("success"):
        raise HTTPException(status_code=404, detail=stats.get("message", "彻底删除失败"))
    await _invalidate_village_cache()
    # 审计留痕（村庄本体已物理删除，仅写操作日志）
    from app.utils.audit_logger import AuditLogger

    AuditLogger.log(
        action=AuditLogAction.VILLAGE_PURGE,
        user_id=current_user.id,
        username=current_user.username,
        resource_type="supported_village",
        resource_id=village_id,
        details={
            "village_name": village_name,
            "deleted_records": stats.get("deleted_records"),
            "cascade_details": stats.get("details"),
        },
    )
    # 单机防丢失：彻底删除后触发一次即时备份
    from app.services.immediate_backup import trigger_immediate_backup

    trigger_immediate_backup(
        description=f"彻底删除帮扶村[{village_name}]及{stats.get('deleted_records', 0)}条关联数据后备份",
        delay=1.0,
    )
    return success_response(
        data={
            "id": village_id,
            "deleted_records": stats.get("deleted_records", 0),
            "details": stats.get("details", {}),
        },
        message=f"已彻底删除 [{village_name}] 及 {stats.get('deleted_records', 0)} 条关联数据",
    )


# ═══════════════════════════════════════════════════════════════
#  年度数据
# ═══════════════════════════════════════════════════════════════


@router.get("/{village_id}/yearly/{year}")
async def get_yearly_data(
    village_id: int,
    year: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """获取帮扶村某年度全部数据（所有section）"""
    _get_village_or_404(db, village_id, current_user)
    # 统一 camelCase 键名（内层已由 _get_section_data→dict_keys_to_camel 处理）
    # camelCase 为主键名，snake_case 保留向后兼容（计划 2027-01-01 移除）
    result: Dict[str, Any] = {"villageId": village_id, "village_id": village_id, "year": year}
    for section, model in _SECTION_MODEL.items():
        data = _get_section_data(db, model, village_id, year)
        result[section] = data if data else None
    return success_response(data=result, message="ok")


@router.get("/{village_id}/yearly/{year}/prefill")
async def get_yearly_prefill(
    village_id: int,
    year: int,
    from_year: Optional[int] = Query(None, description="来源年份，缺省为上一年（year-1）"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """获取「从上年复制」预填数据与逐字段差异元信息。

    - 数据域：与其它年度接口同口径（_get_village_or_404：村庄不存在 404、跨组织 403）；
    - 返回每个板块的字段级差异元信息：status=copy（可沿用）/keep（本年度已有值保留）/
      blank（上年空缺需重填），并给出 previousValue/currentValue/hasPreviousValue/
      hasCurrentValue，前端据此高亮「沿用 / 保留 / 需重填」；
    - from_year 缺省取 year-1；from_year == year 无意义，直接 400；
    - 无上年数据时返回 HTTP 200 且 hasPreviousData=false + 友好 message，不报错。
    """
    _get_village_or_404(db, village_id, current_user)
    source_year = year - 1 if from_year is None else from_year
    if source_year == year:
        raise HTTPException(status_code=400, detail="来源年份和目标年份不能相同")
    prefill = build_prefill(db, village_id=village_id, year=year, from_year=source_year)
    return success_response(data=prefill, message=prefill["message"])


@router.post("/{village_id}/yearly/{year}/rollforward")
async def rollforward_yearly_data(
    village_id: int,
    year: int,
    data: YearlyRollforwardRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """批量沿用上年年度数据到指定年度（一次提交多个板块，事务原子）。

    写入语义二选一（由 overwrite 显式选择，前端写入前二次确认并提示影响面）：
    - 默认 overwrite=false（fill_empty）：只写本年度为空的字段（None/空白串/数值 0
      视为未填报），本年度已有非空值一律保留，绝不覆盖；
    - overwrite=true：所选板块中上年有值的字段覆盖本年度值。

    约束：
    - 只接受 section_keys 白名单（_SECTION_MODEL 的 key），未知板块 400；
    - 只写板块模型业务列白名单，元数据列（id/supported_village_id/year/
      created_at/updated_at）永不参与沿用；
    - 所有板块在同一个事务内提交，任一板块失败整体回滚，不留半套数据；
    - 数据域：与其它年度接口同口径（_get_village_or_404 校验村庄可见性），
      且所有查询强制 supported_village_id，跨村不串数据；
    - 无上年数据时返回 HTTP 200 + 友好提示（hasPreviousData=false、appliedFields=0），
      不抛 500，也不写库。
    """
    _get_village_or_404(db, village_id, current_user)
    source_year = data.from_year if data.from_year is not None else year - 1
    try:
        result = apply_rollforward(
            db,
            village_id=village_id,
            year=year,
            from_year=source_year,
            section_keys=data.section_keys,
            overwrite=data.overwrite,
        )
        safe_commit(db)
    except RollforwardError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        # 任一板块写入失败：整体回滚，保证"一次提交多板块"的事务原子性
        db.rollback()
        raise
    await _invalidate_village_cache()
    if result["appliedFields"]:
        message = (
            f"已从 {source_year} 年沿用 {result['appliedFields']} 项字段到 {year} 年"
            f"（{len(result['appliedSections'])} 个板块）"
        )
    elif result["hasPreviousData"]:
        message = f"{source_year} 年数据在本年度均已填写，按「不覆盖已有值」语义未做修改"
    else:
        message = f"{source_year} 年没有可沿用的年度数据，未做任何修改，请手工填写"
    return success_response(data=result, message=message)


@router.post("/{village_id}/yearly/copy")
async def copy_year_data(
    village_id: int,
    data: YearCopyRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """将某年的全部年度数据复制到另一年"""
    _get_village_or_404(db, village_id, current_user)
    if data.fromYear == data.toYear:
        raise HTTPException(status_code=400, detail="来源年份和目标年份不能相同")
    copied = 0
    for model in _SECTION_MODEL.values():
        if _copy_section_data(db, model, village_id, data.fromYear, data.toYear):
            copied += 1
    safe_commit(db)
    await _invalidate_village_cache()
    return success_response(message=f"年度数据复制成功，已复制 {copied} 个数据组")


@router.post("/{village_id}/yearly/{year}/validate")
async def validate_yearly_data(
    village_id: int,
    year: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """校验帮扶村年度数据完整性。

    检查项:
    - 8 大板块必填字段
    - 数值合理性（人均收入≥0）
    - 同比变动超 ±50% 预警
        返回错误列表 + 修正建议。

    注意：本端点必须注册在动态段 POST /{village_id}/yearly/{year}/{section} 之前，
    否则 '/validate' 会被当作 section 参数被保存端点吞掉（2026-09-05 路由顺序修复）。
    """
    _get_village_or_404(db, village_id, current_user)
    errors = []
    warnings = []

    # 首次遍历：读取所有板块当年数据并缓存（避免同比比较时重复查询）
    current_year_data = {}
    for section, model in _SECTION_MODEL.items():
        record = db.query(model).filter(
            model.supported_village_id == village_id,
            model.year == year,
        ).first()
        current_year_data[section] = record

        if not record:
            errors.append({
                "section": section,
                "field": None,
                "message": f"板块 [{section}] 未录入数据",
                "suggestion": "请先填写该板块数据",
            })
            continue

        # 通用数值合理性检查
        for col in model.__table__.columns:
            val = getattr(record, col.name, None)
            if isinstance(val, (int, float)) and val < 0:
                errors.append({
                    "section": section,
                    "field": col.name,
                    "message": f"字段 {col.name} 值为 {val}，不能为负数",
                    "suggestion": "请检查原始数据并修正",
                })

    # 同比变动预警（与前一年对比，复用 current_year_data 缓存）
    if year > 0:
        prev_year_data = {}
        for section, model in _SECTION_MODEL.items():
            prev = db.query(model).filter(
                model.supported_village_id == village_id,
                model.year == year - 1,
            ).first()
            if prev:
                for col in model.__table__.columns:
                    prev_year_data[f"{section}.{col.name}"] = getattr(prev, col.name, None)

        if prev_year_data:
            for section, model in _SECTION_MODEL.items():
                record = current_year_data.get(section)
                if not record:
                    continue
                for col in model.__table__.columns:
                    cur = getattr(record, col.name, None)
                    prev_val = prev_year_data.get(f"{section}.{col.name}")
                    if isinstance(cur, (int, float)) and isinstance(prev_val, (int, float)) and prev_val != 0:
                        change_pct = (cur - prev_val) / abs(prev_val) * 100
                        if abs(change_pct) > 50:
                            warnings.append({
                                "section": section,
                                "field": col.name,
                                "message": f"同比变动 {change_pct:+.1f}%（{prev_val} → {cur}），超过 ±50% 阈值",
                                "suggestion": "请核实数据是否准确，如无误可忽略此预警",
                            })

    return success_response(
        data={
            "valid": len(errors) == 0,
            "errors": errors,
            "warnings": warnings,
        }
    )


@router.post("/{village_id}/yearly/{year}/{section}")
async def save_yearly_section(
    village_id: int,
    year: int,
    section: str,
    data: YearlySectionData,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """保存帮扶村某年度某个section的数据"""
    if section not in _SECTION_MODEL:
        raise HTTPException(status_code=400, detail=f"未知的数据分类: {section}")
    village = _get_village_or_404(db, village_id, current_user)
    model = _SECTION_MODEL[section]
    old_data = _get_section_data(db, model, village_id, year)
    _save_section_data(db, model, village_id, year, data.model_dump())
    safe_commit(db)
    _record_village_change(
        db, AuditAction.UPDATE, current_user, village,
        old_data=old_data, new_data=_get_section_data(db, model, village_id, year),
        detail=f"年度数据保存: {section} {year}年",
    )
    await _invalidate_village_cache()
    return success_response(message=f"保存成功: {section}")


@router.delete("/{village_id}/yearly/{year}/{section}")
async def delete_yearly_section(
    village_id: int,
    year: int,
    section: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """删除某板块某年度数据（物理删除 + 审计留痕；T028）"""
    if section not in _SECTION_MODEL:
        raise HTTPException(status_code=400, detail=f"未知年度数据板块: {section}")
    village = _get_village_or_404(db, village_id, current_user)
    model = _SECTION_MODEL[section]
    old_data = _get_section_data(db, model, village_id, year)
    if not old_data:
        raise HTTPException(status_code=404, detail=f"{section} {year} 年度数据不存在")
    row = (
        db.query(model)
        .filter(model.supported_village_id == village_id, model.year == year)
        .first()
    )
    if row:
        db.delete(row)
        safe_commit(db)
    _record_village_change(
        db, AuditAction.DELETE, current_user, village,
        old_data=old_data, new_data=None,
        detail=f"年度数据删除: {section} {year}年",
    )
    await _invalidate_village_cache()
    return success_response(message=f"已删除: {section} {year}年")


@router.get("/{village_id}/change-history")
async def get_village_change_history(
    village_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """获取帮扶村字段级变更历史（时间倒序）"""
    _get_village_or_404(db, village_id, current_user)
    from app.services.audit_enhancement_service import AuditEnhancementService

    history = AuditEnhancementService.get_change_history(db, "supported_village", str(village_id), limit=100)
    return ok_list(history, len(history))


# ── 区块附件管理 ──


@router.get("/{village_id}/sections/{section}/attachments")
async def get_section_attachments(
    village_id: int,
    section: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """获取帮扶村某区块的附件列表"""
    _get_village_or_404(db, village_id, current_user)
    from app.models.supported_village import VillageAttachment
    attachments = (
        db.query(VillageAttachment)
        .filter(
            VillageAttachment.supported_village_id == village_id,
            VillageAttachment.description.like(f"section:{section}:%"),
        )
        .order_by(VillageAttachment.created_at.desc())
        .all()
    )
    return {
        "code": 200,
        "success": True,
        "data": [
            {
                "id": a.id,
                "fileName": a.file_name,
                "fileSize": a.file_size,
                "fileType": a.mime_type,
                "fileUrl": f"/api/v1/supported-villages/{village_id}/sections/{section}/attachments/{a.id}",
                "createdAt": a.created_at.isoformat() if a.created_at else None,
            }
            for a in attachments
        ],
    }


@router.post("/{village_id}/sections/{section}/attachments")
async def upload_section_attachment(
    village_id: int,
    section: str,
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """上传帮扶村某区块的附件"""
    _get_village_or_404(db, village_id, current_user)
    from app.models.supported_village import VillageAttachment
    import os as _os
    from app.utils.paths import get_runtime_uploads_path

    # R2 第二层：分块读取 + 滚动计数（附件上限沿用全局 MAX_FILE_SIZE）
    content = await read_upload_with_limit(
        file, settings.MAX_FILE_SIZE, limit_label="附件"
    )
    safe_name = sanitize_filename(file.filename or "attachment")
    ext = _os.path.splitext(safe_name)[1].lower()
    if ext in _BLOCKED_ATTACHMENT_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"不允许上传该类型附件: {ext}")
    upload_dir = str(get_runtime_uploads_path("sections"))
    _os.makedirs(upload_dir, exist_ok=True)
    # 文件名与区块名都必须净化：原实现直接拼接 file.filename，既可 ../ 穿越，
    # 也可写入 .html/.svg 形成静态目录下的存储型 XSS
    file_path = _os.path.join(upload_dir, f"{village_id}_{sanitize_filename(section)}_{safe_name}")
    with open(file_path, "wb") as f:
        f.write(content)

    attachment = VillageAttachment(
        supported_village_id=village_id,
        # R2-F2（真实 HTTP 探测 2026-09-13）：落盘名已净化，但 DB/响应此前回显
        # 原始未净化文件名（如 ..\..\evil.txt）——统一存净化名，杜绝下游再拼接
        file_name=safe_name,
        file_path=file_path,
        file_size=len(content),
        mime_type=file.content_type or "application/octet-stream",
        description=f"section:{section}:attachment",
    )
    db.add(attachment)
    safe_commit(db)
    db.refresh(attachment)
    return {
        "code": 200,
        "success": True,
        "data": {"id": attachment.id, "filename": attachment.file_name},
        "message": "上传成功",
    }


@router.get("/{village_id}/sections/{section}/attachments/{attachment_id}")
async def download_section_attachment(
    village_id: int,
    section: str,
    attachment_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """下载帮扶村某区块的附件"""
    _get_village_or_404(db, village_id, current_user)
    from app.models.supported_village import VillageAttachment
    import os as _os
    attachment = (
        db.query(VillageAttachment)
        .filter(VillageAttachment.id == attachment_id, VillageAttachment.supported_village_id == village_id)
        .first()
    )
    if not attachment:
        raise HTTPException(status_code=404, detail="附件不存在")
    attachment_path = cast(str, attachment.file_path)
    if not _os.path.exists(attachment_path):
        raise HTTPException(status_code=404, detail="文件不存在")
    return FileResponse(
        attachment_path,
        filename=attachment.file_name,
        media_type=attachment.mime_type or "application/octet-stream",
    )


@router.delete("/{village_id}/sections/{section}/attachments/{attachment_id}")
async def delete_section_attachment(
    village_id: int,
    section: str,
    attachment_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """删除帮扶村某区块的附件"""
    _get_village_or_404(db, village_id, current_user)
    from app.models.supported_village import VillageAttachment
    attachment = (
        db.query(VillageAttachment)
        .filter(VillageAttachment.id == attachment_id, VillageAttachment.supported_village_id == village_id)
        .first()
    )
    if not attachment:
        raise HTTPException(status_code=404, detail="附件不存在")
    import os as _os

    file_path = attachment.file_path or ""
    db.delete(attachment)
    safe_commit(db)
    # 同步清理磁盘文件：原实现只删库记录，附件在 /uploads 下永久残留（孤儿文件）
    with contextlib.suppress(OSError):
        _os.remove(file_path)
    return {"code": 200, "success": True, "message": "删除成功"}


# ── 村委数据 ──


@router.post("/{village_id}/committee")
async def save_committee_data(
    village_id: int,
    data: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """保存帮扶村委数据（旧前端路径兼容入口）。

    根因修复：旧实现查询不带 year（跨年互相覆盖），且对 members 关系属性
    直接 setattr dict 列表导致 flush 时 UnmappedInstanceError → 500。
    现统一委托 _save_section_data：按年隔离 + 成员子表删除重写。
    """
    _get_village_or_404(db, village_id, current_user)
    payload = dict(data)
    year = payload.pop("year", None) or datetime.now().year
    _save_section_data(db, VillageCommitteeInfo, village_id, int(year), payload)
    safe_commit(db)
    await _invalidate_village_cache()
    return {"code": 200, "success": True, "message": "保存成功"}


# ── 区块数据导入 ──

_SECTION_SKIP_ATTRS = frozenset(
    {"id", "supported_village_id", "year", "created_at", "updated_at", "sync_version"}
)


def _section_label_map(model: Any) -> Dict[str, str]:
    """从模型列注释构建 中文标签 → 属性名 映射（如 "总户数" → "total_households"）。"""
    mapping: Dict[str, str] = {}
    for col in model.__table__.columns:
        if col.name in _SECTION_SKIP_ATTRS:
            continue
        if col.comment:
            # 与模板生成和前端表单共用同一标签口径（去掉括号单位说明）。
            label = field_label(col.comment, col.name)
            mapping.setdefault(label, col.name)
            mapping.setdefault(col.comment.strip(), col.name)
        # 英文属性名本身也可作为表头（兼容机器生成文件）
        mapping.setdefault(col.name, col.name)
    return mapping


def _coerce_section_value(model: Any, attr: str, value: Any) -> Any:
    """按模型列类型把 Excel 单元格值转为合适 Python 类型。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    col = model.__table__.columns.get(attr)
    if col is None:
        return value
    from sqlalchemy import Boolean, Float, Integer, Numeric
    try:
        if isinstance(col.type, Boolean):
            return str(value).strip() in ("是", "1", "True", "true", "yes", "Y")
        if isinstance(col.type, Integer):
            return int(float(str(value).strip()))
        if isinstance(col.type, (Float, Numeric)):
            return float(str(value).strip())
    except (ValueError, TypeError):
        return None
    return value.strip() if isinstance(value, str) else value


def _normalise_section_key(section_key: Optional[str]) -> Optional[str]:
    """接受前端的 force_investment/party_building 及连字符形式。"""
    if not section_key:
        return None
    raw = str(section_key).strip()
    if raw in _SECTION_MODEL:
        return raw
    candidate = raw.replace("_", "-")
    return candidate if candidate in _SECTION_MODEL else None


def _duplicate_row_policy() -> str:
    """重复行策略（S6b）：``warn``（默认，只告警不阻断）/ ``reject``（同表第 2 条及以后整行拒绝）。

    环境变量 ``SECTION_IMPORT_DUPLICATE_POLICY``；未配置或取值不认识时回落到 ``warn``。
    """
    raw = (os.environ.get("SECTION_IMPORT_DUPLICATE_POLICY") or "warn").strip().lower()
    return "reject" if raw == "reject" else "warn"


def _import_section_sheet(  # noqa: C901 - 表格解析/类型校验/按行错误分流，分支多属正常
    ws,
    model: Any,
    village_id: int,
    year: int,
    db: Session,
    section_key: Optional[str] = None,
    include_errors: bool = False,
) -> Dict[str, Any]:
    """解析单个工作表并按年写库（upsert）。

    表格解析采用 strict 类型转换并校验业务规则：任一行失败就整行不写入，原因
    随响应返回（``include_errors=True``，API 调用始终开启）。不传 section_key
    的旧直接调用保持 ``{imported, failed}`` 契约。
    """
    label_map = _section_label_map(model)
    model_name = getattr(model, "__name__", str(model))
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return {"imported": 0, "failed": 0}
    errors: List[Dict[str, Any]] = []
    skipped_empty_rows = 0
    skipped_example_rows = 0
    imported_rows: List[int] = []
    duplicate_policy = _duplicate_row_policy()

    def record_error(row: Optional[int], message: str) -> None:
        if len(errors) < 100:
            errors.append({"row": row, "message": message})

    def result(imported: int, failed: int) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"imported": imported, "failed": failed}
        if include_errors:
            if errors:
                payload["errors"] = errors
            # S6（管理员支持能力 §5）：空行/示例行计数与重复行告警（只增字段，不改 imported/failed 语义；
            # 计数为 0 时不出现，保持既有响应形状与旧断言兼容）
            if skipped_empty_rows:
                payload["skipped_empty_rows"] = skipped_empty_rows
            if skipped_example_rows:
                payload["skipped_example_rows"] = skipped_example_rows
            if len(imported_rows) > 1:
                payload["warnings"] = [
                    {
                        "code": "DUPLICATE_ROW",
                        "row": imported_rows[-1],
                        "message": "第 %d 行与第 %d 行重复（同一村同一年），只应保留一行"
                        % (imported_rows[-1], imported_rows[0]),
                    }
                ]
        return payload

    # 表头行：第一个能命中 ≥2 个标签的行（跳过可能的标题/装饰行）
    header_idx = None
    attr_by_col: Dict[int, str] = {}
    for idx, row in enumerate(rows[:10]):
        hits = {}
        for col_idx, cell in enumerate(row):
            if cell is None:
                continue
            label = str(cell).lstrip("*").strip()
            attr = label_map.get(label)
            if attr:
                hits[col_idx] = attr
        if len(hits) >= 2:
            header_idx = idx
            attr_by_col = hits
            break
    if header_idx is None:
        logger.warning(
            "分段导入未识别到表头：village_id=%s model=%s 前 %d 行均未命中 ≥2 个字段标签，"
            "整表按失败计数（请核对模板列名）",
            village_id,
            model_name,
            min(len(rows), 10),
        )
        record_error(
            None,
            four_part(
                "导入没有成功：文件里找不到可识别的表头。",
                "① 确认用的是本系统下载的模板 ② 确认表头行没被删改 ③ 重新下载模板再填。",
                HELP_TECH,
                "无需回退，没有写入任何数据",
            ),
        )
        return result(0, max(0, len(rows) - 1))

    imported = 0
    failed = 0
    # offset 取 Excel 的 1-based 行号（header_idx 为 0-based，数据从 header_idx+1 开始）
    for offset, row in enumerate(rows[header_idx + 1:], start=header_idx + 2):
        if not row or not any(c is not None and str(c).strip() for c in row):
            skipped_empty_rows += 1
            continue
        if any(isinstance(c, str) and "示例行" in c for c in row):
            skipped_example_rows += 1
            continue
        data: Dict[str, Any] = {}
        row_errors: List[str] = []
        for col_idx, attr in attr_by_col.items():
            val = row[col_idx] if col_idx < len(row) else None
            if val is None or (isinstance(val, str) and not val.strip()):
                continue
            coerced, error = coerce_cell(model, attr, val)
            if error:
                row_errors.append(error)
            else:
                data[attr] = coerced
        if row_errors:
            failed += 1
            message = "；".join(row_errors)
            record_error(offset, message)
            logger.warning(
                "分段导入第 %d 行字段校验失败：village_id=%s model=%s：%s",
                offset, village_id, model_name, message,
            )
            continue
        if not data:
            failed += 1
            record_error(offset, "未填写可写入的字段")
            logger.warning(
                "分段导入第 %d 行无可写入字段，已跳过：village_id=%s model=%s year=%s"
                "（该行有内容但全部列转换失败，请核对数值/日期格式）",
                offset,
                village_id,
                model_name,
                year,
            )
            continue

        # 只读取必要的新旧值：必填为空时判断是否为已有记录的部分更新；
        # 人口板块只填了总人数/常住人口之一时，需要旧值才能判断二者关系。
        existing = None
        needs_existing = section_key is not None and bool(section_key) and (
            any(attr not in data for attr in SECTION_REQUIRED.get(section_key, ()))
            or (
                section_key == "population"
                and any(attr not in data for attr in ("total_population", "resident_population"))
            )
        )
        if needs_existing:
            existing = db.query(model).filter(
                model.supported_village_id == village_id, model.year == year
            ).first()
        validation_errors = validate_record(model, data, existing=existing, section_key=section_key)
        if validation_errors:
            failed += 1
            record_error(offset, "；".join(validation_errors))
            continue
        # S6b：reject 策略下同一工作表只接受第一条可写数据（第一条保留，后续整行拒绝）
        if duplicate_policy == "reject" and imported_rows:
            failed += 1
            record_error(
                offset,
                "第 %d 行与第 %d 行重复（同一村同一年），只应保留一行"
                % (offset, imported_rows[0]),
            )
            continue
        try:
            _save_section_data(db, model, village_id, int(year), data)
            imported += 1
            imported_rows.append(offset)
        except Exception as exc:
            failed += 1
            record_error(offset, "写入失败，请核对单元格数据或联系管理员")
            logger.warning(
                "分段导入第 %d 行写库失败：village_id=%s model=%s year=%s",
                offset,
                village_id,
                model_name,
                year,
                exc_info=exc,
            )
    return result(imported, failed)


def _assert_template_matches(
    wb: Any, target_year: int, expected_section_key: Optional[str] = None
) -> bool:
    """新模板携带隐藏元数据：拒绝把 2024 年度模板静默写入 2025 年。

    返回 True 表示模板带元数据（已校验）；False 表示无元数据的旧模板
    （兼容放行，调用方据此返回 ``template_meta_missing`` 告警，见 §5.4 C2）。
    """
    metadata = read_metadata(wb)
    if not metadata:
        return False  # 兼容没有元数据的历史模板/用户自制表头文件
    meta_year = metadata.get("year")
    if meta_year and str(target_year) != meta_year:
        raise HTTPException(
            status_code=400,
            detail=four_part(
                f"模板年份（{meta_year}）与本次导入年度（{target_year}）不一致，请重新下载对应年度模板",
                f"下载 {target_year} 年模板重新填写后再导入。",
                HELP_ADMIN,
                "无需回退，未写入任何数据",
            ),
        )
    meta_section = metadata.get("section", "all")
    if expected_section_key and meta_section not in ("all", expected_section_key):
        raise HTTPException(
            status_code=400,
            detail=(
                f"上传文件为「{SECTION_TITLES.get(meta_section, meta_section)}」模板，"
                f"与所选「{SECTION_TITLES.get(expected_section_key, expected_section_key)}」板块不一致"
            ),
        )
    return True


def _attach_template_meta_warning(data: Dict[str, Any], result: Dict[str, Any], has_meta: bool) -> None:
    """合并业务告警；无元数据旧模板另加模板提示（C2：兼容放行但告警不阻断）。

    重复行等业务告警无论模板是否带元数据都要保留在顶层 ``warnings``，
    避免整包导入（import-all）在正常模板下吞掉告警。
    """
    warnings: List[Dict[str, Any]] = list(result.get("warnings") or [])
    if not has_meta:
        data["template_meta_missing"] = True
        warnings.insert(
            0,
            {
                "code": "TEMPLATE_META_MISSING",
                "row": None,
                "message": "这份文件没有年度标记，无法确认是否本年度模板，请核对列是否齐全",
            },
        )
    if warnings:
        data["warnings"] = warnings


def _select_section_sheet(wb: Any, section_key: str):
    """优先按板块找 sheet，不让多 sheet 工作簿的 active 页决定写错板块。"""
    matched = None
    recognised = False
    for name in wb.sheetnames:
        resolved = resolve_sheet_section(name, _SECTION_MODEL)
        if resolved is None:
            continue
        recognised = True
        if resolved == section_key:
            matched = wb[name]
            break
    if matched is not None:
        return matched
    if recognised:
        raise HTTPException(
            status_code=400,
            detail=(
                f"上传文件含有的板块与所选「{SECTION_TITLES.get(section_key, section_key)}」不一致，"
                "请下载对应板块模板或使用“导入全部板块”"
            ),
        )
    return wb.active


@router.post("/{village_id}/sections/import")
async def import_section_data(
    village_id: int,
    year: Optional[int] = Query(None, ge=2000, le=9999, description="年度"),
    section_key: Optional[str] = Query(None, description="板块标识"),
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """导入帮扶村单个区块数据（Excel 表头驱动解析，真实写库）"""
    _get_village_or_404(db, village_id, current_user)
    resolved_key = _normalise_section_key(section_key)
    model = _SECTION_MODEL.get(resolved_key or "")
    if model is None:
        raise HTTPException(status_code=400, detail=f"未知板块标识: {section_key}")
    # R2 第二层：限长读取放在 try 之外——超限 413 必须原样抛出，
    # 不能被下方的解析兜底 except 降级成 400「文件解析失败」
    _section_bytes = await read_upload_with_limit(
        file, settings.MAX_FILE_SIZE, limit_label="Excel 导入文件"
    )
    try:
        from app.services.office_reader import load_workbook_any

        wb = await run_in_thread(load_workbook_any, _section_bytes, getattr(file, "filename", None))
    except Exception:
        raise HTTPException(status_code=400, detail="文件解析失败，请稍后重试或联系管理员")
    target_year = year or datetime.now().year
    has_template_meta = _assert_template_matches(wb, target_year, resolved_key)
    ws = _select_section_sheet(wb, cast(str, resolved_key))
    result = _import_section_sheet(
        ws, model, village_id, target_year, db,
        section_key=resolved_key, include_errors=True,
    )
    safe_commit(db)
    await _invalidate_village_cache()
    data: Dict[str, Any] = {**result, "section_key": resolved_key, "year": target_year}
    _attach_template_meta_warning(data, result, has_template_meta)
    return success_response(
        data=data,
        message=(
            four_part(
                "部分导入完成：成功 %s 行，失败 %s 行（失败行未写入）。"
                % (result["imported"], result["failed"]),
                "展开失败明细，按提示修改后只重传这几行。",
                HELP_TECH,
                "可以——失败的行没有写入；如需整体重来，请先备份再使用“全量覆盖导入”",
            )
            if result["failed"]
            else f"导入成功 {result['imported']} 行"
        ),
    )


@router.post("/{village_id}/sections/import-all")
async def import_all_sections_data(
    village_id: int,
    year: Optional[int] = Query(None, ge=2000, le=9999, description="年度"),
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """导入帮扶村所有区块数据（按工作表名匹配板块，真实写库）"""
    _get_village_or_404(db, village_id, current_user)
    # R2 第二层：限长读取置于 try 之外（413 不被解析兜底降级为 400）
    _all_bytes = await read_upload_with_limit(
        file, settings.MAX_FILE_SIZE, limit_label="Excel 导入文件"
    )
    try:
        from app.services.office_reader import load_workbook_any

        wb = await run_in_thread(load_workbook_any, _all_bytes, getattr(file, "filename", None))
    except Exception:
        raise HTTPException(status_code=400, detail="文件解析失败，请稍后重试或联系管理员")
    target_year = year or datetime.now().year
    has_template_meta = _assert_template_matches(wb, target_year)
    sections = []
    errors: List[Dict[str, Any]] = []
    agg_warnings: List[Dict[str, Any]] = []
    total_imported = 0
    total_failed = 0
    total_skipped_empty_rows = 0
    for name in wb.sheetnames:
        resolved_key = resolve_sheet_section(name, _SECTION_MODEL)
        if resolved_key is None:
            continue  # 未识别的工作表跳过，不误报
        result = _import_section_sheet(
            wb[name], _SECTION_MODEL[resolved_key], village_id, target_year, db,
            section_key=resolved_key, include_errors=True,
        )
        sections.append({"name": name, "section_key": resolved_key, **result})
        for error in result.get("errors", []):
            if len(errors) < 200:
                errors.append({"section_key": resolved_key, **error})
        for warning in result.get("warnings", []):
            if len(agg_warnings) < 20:
                agg_warnings.append({"section_key": resolved_key, **warning})
        total_imported += result["imported"]
        total_failed += result["failed"]
        total_skipped_empty_rows += result.get("skipped_empty_rows", 0)
    if not sections:
        raise HTTPException(status_code=400, detail="未识别到任何年度数据板块工作表，请重新下载模板")
    safe_commit(db)
    await _invalidate_village_cache()
    data: Dict[str, Any] = {
        "sheets": len(sections),
        "sections": sections,
        "imported": total_imported,
        "failed": total_failed,
        "year": target_year,
    }
    if total_skipped_empty_rows:
        data["total_skipped_empty_rows"] = total_skipped_empty_rows
    if errors:
        data["errors"] = errors
    _attach_template_meta_warning(data, {"warnings": agg_warnings}, has_template_meta)
    return success_response(
        data=data,
        message=(
            four_part(
                "部分导入完成：成功 %s 行，失败 %s 行（失败行未写入）。" % (total_imported, total_failed),
                "展开失败明细，按提示修改后只重传这几行。",
                HELP_TECH,
                "可以——失败的行没有写入；如需整体重来，请先备份再使用“全量覆盖导入”",
            )
            if total_failed
            else f"导入成功 {total_imported} 行"
        ),
    )


# ── 转移支付资金 ──


class TransitionFundingItem(BaseModel):
    """转移支付资金年度明细项。

    H2b（关键根因修复）：字段名为 camelCase，但 CamelToSnakeMiddleware 会把请求体
    键名 `militaryInvestment` 转为 `military_investment`，导致原字段名无法命中、
    静默回落为 0——这正是"经费保存成功但总额重置为 0"的真正根因。通过
    validation_alias=AliasChoices(camelCase, snake_case) + populate_by_name，同时兼容
    中间件转换后的 snake_case 与未经中间件的 camelCase 两种输入；序列化输出仍以
    字段名(camelCase)为准，保持与 GET /transition-funding 及前端的向后兼容。
    """

    model_config = {"populate_by_name": True}

    year: int
    militaryInvestment: float = Field(
        0, validation_alias=AliasChoices("militaryInvestment", "military_investment")
    )
    localInvestment: float = Field(
        0, validation_alias=AliasChoices("localInvestment", "local_investment")
    )
    totalInvestment: float = Field(
        0, validation_alias=AliasChoices("totalInvestment", "total_investment")
    )
    remarks: Optional[str] = None


class TransitionFundingRequest(BaseModel):
    items: List[TransitionFundingItem]


@router.get("/{village_id}/transition-funding")
async def get_transition_funding(
    village_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """获取转移支付资金按年度明细"""
    village = _get_village_or_404(db, village_id, current_user)
    items = []
    if village.transition_fund_items:
        try:
            items = json.loads(village.transition_fund_items)
        except (json.JSONDecodeError, TypeError):
            items = []
    return success_response(data=items)


@router.post("/{village_id}/transition-funding")
async def save_transition_funding(
    village_id: int,
    data: TransitionFundingRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """保存转移支付资金数据

    H2（后端兜底，与前端任务#5 语义对齐）：
    - 空 items 代表"用户主动清空经费"的合法意图（前端已通过 fundingLoadFailed
      标志拦截"加载失败导致的异常空提交"），因此允许覆盖为 0，尊重用户意图；
    - 但当检测到"原有非零经费总额被空 items 覆盖为 0"时，调用 write_work_log()
      记录审计日志用于追溯（满足军事合规"写操作留痕"），作为异常/直接 API
      调用场景的兜底防线。
    """
    village = _get_village_or_404(db, village_id, current_user)
    # 记录覆盖前原有总额，用于"非零→零"清空审计判定
    prev_military = float(village.transition_fund_military_total or 0)
    prev_local = float(village.transition_fund_local_total or 0)
    # Sum up military and local totals from the submitted items
    military = sum(item.militaryInvestment for item in data.items)
    local = sum(item.localInvestment for item in data.items)

    # H2：空 items 将把原有非零经费清零——尊重用户主动清空意图，但写审计日志留痕追溯
    if not data.items and (prev_military != 0 or prev_local != 0):
        from app.services.work_log_service import write_work_log

        logger.warning(
            "save_transition_funding: village_id=%s 原有经费(专项=%s, 地方=%s)被空 items 清零，"
            "已按用户主动清空处理并写审计日志",
            village_id, prev_military, prev_local,
        )
        write_work_log(
            db,
            log_type="supported_village",
            action="update",
            entity_id=village_id,
            entity_name=village.village_name,
            user_id=getattr(current_user, "id", None),
            username=getattr(current_user, "username", ""),
            detail=(
                "转移支付资金清空：原专项投入 %.4f 万元、原地方投入 %.4f 万元 → 0"
                % (prev_military, prev_local)
            ),
            commit=False,  # 与下方经费清零写入同事务提交（R2：避免审计先提交、业务后失败）
        )

    village.transition_fund_military_total = cast(Any, military)
    village.transition_fund_local_total = cast(Any, local)
    # Store per-year breakdown as JSON for retrieval
    items_json = [{
        "year": item.year,
        "militaryInvestment": item.militaryInvestment,
        "localInvestment": item.localInvestment,
        "totalInvestment": item.totalInvestment,
    } for item in data.items]
    village.transition_fund_items = json.dumps(items_json, ensure_ascii=False)
    safe_commit(db)
    await _invalidate_village_cache()
    return ok_list(items_json, len(items_json), message="转移支付资金已保存")


# ── 模板下载 ──

_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _template_download_response(payload: bytes, filename: str):
    from fastapi.responses import Response

    return Response(
        content=payload,
        media_type=_XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/templates/all")
async def download_all_templates(
    year: Optional[int] = Query(None, ge=2000, le=9999, description="年度"),
    current_user: User = Depends(get_current_user),
):
    """下载全部 11 个年度数据板块的真实导入模板（含年度元数据）。"""
    target_year = year or datetime.now().year
    payload = await run_in_thread(
        workbook_bytes, list(_SECTION_MODEL.keys()), _SECTION_MODEL, target_year
    )
    return _template_download_response(payload, f"annual_templates_{target_year}.xlsx")


@router.get(
    "/templates/section/{section_key}",
    dependencies=[Depends(require_action("villages:read", module="villages"))],
)
async def download_section_template(
    section_key: str,
    year: Optional[int] = Query(None, ge=2000, le=9999, description="年度"),
    current_user: User = Depends(get_current_user),
):
    """下载与「模板」按钮同板块的真实年度录表模板。旧实现误下帮扶村导入模板。"""
    resolved_key = _normalise_section_key(section_key)
    if resolved_key is None:
        raise HTTPException(status_code=400, detail=f"未知板块标识: {section_key}")
    target_year = year or datetime.now().year
    payload = await run_in_thread(
        workbook_bytes, [resolved_key], _SECTION_MODEL, target_year
    )
    return _template_download_response(
        payload, f"annual_template_{resolved_key}_{target_year}.xlsx"
    )


# ═══════════════════════════════════════════════════════════════
#  w17-007 一村一档 PDF（档案 + 年度数据 + 项目经费 + 照片清单）
# ═══════════════════════════════════════════════════════════════


@router.get("/{village_id}/dossier.pdf")
async def export_village_dossier(
    village_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """导出一村一档 PDF（迎检 / 汇报成册用）。

    - 数据域：记录不存在或越权可见性统一 404（不区分两类，避免探测存在性）；
    - 生成成功写导出审计（导出留痕，军事合规）；
    - 生成失败统一 500 泛化文案，异常细节只进服务端日志。
    """
    from urllib.parse import quote

    from app.core.data_permission import check_record_access
    from app.services.dossier_service import DossierService, record_dossier_audit

    village = db.query(SupportedVillage).filter(SupportedVillage.id == village_id).first()
    if village is None or not check_record_access(
        village, current_user, owner_field="created_by", dept_field="organization_id"
    ):
        raise HTTPException(status_code=404, detail="帮扶村不存在")
    try:
        pdf_bytes = DossierService(db, current_user).render_village_pdf(village)
    except Exception:
        logger.error("一村一档 PDF 生成失败: village_id=%s", village_id, exc_info=True)
        raise HTTPException(status_code=500, detail="档案册生成失败，请稍后重试")
    record_dossier_audit(current_user, "supported_village", village.id, cast(str, village.village_name))
    filename = quote(f"{village.village_name}_档案册.pdf")
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )
