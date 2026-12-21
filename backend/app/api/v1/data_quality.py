"""
数据质量管理API
"""

# security-audit: exempt work_log — 数据质量校验/清洗/去重均在请求内存态变换并回传，不落库

from typing import Any, List, Optional, cast

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.v1.deps import get_current_active_user, get_db
from app.core.permission_utils import is_admin
from app.models.user import User
from app.services.data_cleaning_service import DataCleaningService
from app.services.validation_engine_service import ValidationEngine
from app.core.response import success_response

router = APIRouter(prefix="/data-quality", tags=["数据质量"])

# 规则校验单次最多加载的记录数：超过后截断并在响应中标记 truncated，
# 避免全表 .all() 一次性把大量记录加载进内存。
MAX_VALIDATE_RECORDS = 5000


class ValidateDataRequest(BaseModel):
    """验证数据请求"""

    entity_type: str
    data: dict
    field_name: Optional[str] = None


class CleanDataRequest(BaseModel):
    """清洗数据请求"""

    records: list
    cleaning_rules: dict


SUPPORTED_CLEANING_RULES = {
    "deduplicate",
    "standardize",
    "fill_missing",
    "trim_whitespace",
    "normalize_empty",
}


@router.post("/validate")
async def validate_data(
    request: ValidateDataRequest,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """
    验证数据（按实体类型从规则库加载校验规则）
    """
    engine = ValidationEngine(db)
    errors = engine.validate_with_db_rules(data=request.data, module=request.entity_type)

    issues = []
    for err in errors:
        # 错误消息格式兼容两种：{field}: {message} 或纯消息
        if isinstance(err, dict):
            issues.append(err)
        elif ":" in err:
            field, _, message = err.partition(":")
            issues.append({"field": field.strip(), "message": message.strip(), "severity": "error"})
        else:
            issues.append({"field": request.field_name or "", "message": err, "severity": "error"})

    return success_response(data={
        "valid": not errors,
        "issues": issues,
        "message": "校验通过" if not errors else f"发现 {len(errors)} 个问题",
    }, message="校验通过" if not errors else f"发现 {len(errors)} 个问题")


@router.post("/clean")
async def clean_data(request: CleanDataRequest, current_user: User = Depends(get_current_active_user)):
    """
    清洗数据
    需要管理员权限
    """
    # R28-M16：统一 is_admin 口径（原 is_superuser 会把 role=admin 误挡）
    if not is_admin(current_user):
        raise HTTPException(status_code=403, detail="需要管理员权限")

    unknown_rules = set(request.cleaning_rules) - SUPPORTED_CLEANING_RULES
    if unknown_rules:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的清洗规则: {sorted(unknown_rules)}，允许的规则: {sorted(SUPPORTED_CLEANING_RULES)}",
        )

    import copy

    originals = copy.deepcopy(request.records)
    cleaned_records = DataCleaningService.clean_dataset(records=request.records, cleaning_rules=request.cleaning_rules)
    changed_count = sum(
        1 for before, after in zip(originals, cleaned_records) if before != after
    )

    return success_response(data={
        "original_count": len(request.records),
        "cleaned_count": len(cleaned_records),
        "changed_count": changed_count,
        "cleaned_records": cleaned_records,
    })


@router.post("/deduplicate")
async def deduplicate_data(
    records: list,
    key_fields: list,
    similarity_threshold: float = Query(0.9, ge=0, le=1),
    current_user: User = Depends(get_current_active_user),
):
    """
    数据去重
    """
    unique_records = DataCleaningService.deduplicate(
        records=records,
        key_fields=key_fields,
        similarity_threshold=similarity_threshold,
    )

    return success_response(data={
        "original_count": len(records),
        "unique_count": len(unique_records),
        "duplicates_removed": len(records) - len(unique_records),
        "records": unique_records,
    })


# ==================== 自定义规则校验（下拉 + 与或非） ====================


class ValidateRuleItem(BaseModel):
    """单条校验规则"""
    field: str = Field(..., description="字段名")
    operator: str = Field(..., description="操作符: eq/ne/contains/gt/lt/not_empty/is_empty")
    value: Optional[Any] = Field(None, description="比较值")
    logic: Optional[str] = Field("and", description="与上一条规则的逻辑: and/or")


class ValidateRulesRequest(BaseModel):
    entity_type: str = Field(..., description="校验模块: village/fund/project/school/rural_work")
    rules: List[ValidateRuleItem] = Field(..., min_length=1, description="规则列表")


@router.post("/validate-rules", summary="自定义规则校验（下拉+与或非组合）")
async def validate_rules(  # noqa: C901 - 规则引擎分支多属正常
    request: ValidateRulesRequest,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """按用户组合的规则（字段/操作符/值/与或非）校验模块数据，返回不满足的记录

    安全基线（W1-T3）：需认证；查询经 scoped_filter 组织隔离，
    防止跨组织枚举业务记录。
    """
    from app.services.data_scope_query import scoped_filter  # B1 下沉：服务层统一入口
    from app.models.supported_village import SupportedVillage
    from app.models.fund import Fund
    from app.models.project import Project
    from app.models.school import School
    from app.models.rural_work import RuralWork

    model_map = {
        "village": (SupportedVillage, "village_name"),
        "fund": (Fund, "name"),
        "project": (Project, "name"),
        "school": (School, "name"),
        "rural_work": (RuralWork, "name"),
    }
    if request.entity_type not in model_map:
        raise HTTPException(status_code=400, detail=f"不支持的模块: {request.entity_type}")

    model, label_field = model_map[request.entity_type]
    is_active_col: Any = getattr(model, "is_active", True)
    query = db.query(model).filter(is_active_col == True)  # noqa: E712
    records = (
        scoped_filter(query, model, current_user)
        .limit(MAX_VALIDATE_RECORDS + 1)
        .all()
    )
    truncated = len(records) > MAX_VALIDATE_RECORDS
    if truncated:
        records = records[:MAX_VALIDATE_RECORDS]

    def _match(record, rule: ValidateRuleItem) -> bool:
        value: Any = getattr(record, rule.field, None)
        op = rule.operator
        if op == "eq":
            return str(value) == str(rule.value)
        if op == "ne":
            return str(value) != str(rule.value)
        if op == "contains":
            return rule.value is not None and str(rule.value) in str(value or "")
        if op == "gt":
            try:
                return float(value) > float(cast(Any, rule.value))
            except (TypeError, ValueError):
                return False
        if op == "lt":
            try:
                return float(value) < float(cast(Any, rule.value))
            except (TypeError, ValueError):
                return False
        if op == "not_empty":
            return value is not None and str(value).strip() != ""
        if op == "is_empty":
            return value is None or str(value).strip() == ""
        return False

    # 组合规则：整体通过 = 每条规则满足后按 logic 连接
    passed = []
    failed = []
    for rec in records:
        ok = True
        for i, rule in enumerate(request.rules):
            matched = _match(rec, rule)
            if i == 0:
                ok = matched
            elif rule.logic == "or":
                ok = ok or matched
            else:
                ok = ok and matched
        item = {
            "record_id": rec.id,
            "label": str(getattr(rec, label_field, rec.id)),
            "matched": ok,
        }
        if ok:
            passed.append(item)
        else:
            failed.append(item)

    suffix = f"（记录数超过上限，仅校验前 {MAX_VALIDATE_RECORDS} 条）" if truncated else ""
    return {
        "code": 200,
        "success": True,
        "data": {
            "total": len(records),
            "matched_count": len(passed),
            "failed_count": len(failed),
            "failed": failed[:200],
            "truncated": truncated,
        },
        "message": f"校验完成：匹配 {len(passed)} 条，不满足 {len(failed)} 条{suffix}",
    }
