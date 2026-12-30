"""
数据导入API端点

Task 2.6: 实现导入API端点
- POST /api / v1 / import / template - 下载模板
- POST /api / v1 / import / villages - 导入帮扶村数据
- GET /api / v1 / import / history - 导入历史
- POST /api / v1 / import / validate - 验证导入数据（不执行导入）

Requirements: 1.1, 1.4, 1.8, 20.1
"""

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.async_utils import run_in_thread, sync
from app.core.database import get_db
from app.core.permission_utils import is_admin, is_superuser
from app.core.response import ok_list
from app.core.security import get_current_user
from app.core.space_registry import new_space_session
from app.models.user import User
from app.services.data_validator_service import DataValidatorService
from app.services.entity_import_validator import EntityImportValidator
from app.services.excel_importer_service import ExcelImporterService, ImportMode
from app.services.excel_template_service import ExcelTemplateService
from app.services.fill_template_service import ENTITY_LABELS as FILL_ENTITY_LABELS
from app.services.fill_template_service import MAX_EXPORT_ROWS as FILL_MAX_EXPORT_ROWS
from app.services.fill_template_service import FillTemplateService
from app.utils.upload_helper import read_upload_with_limit

_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

logger = logging.getLogger(__name__)

# 支持的实体类型
VALID_ENTITY_TYPES = frozenset({"supported_village", "project", "fund", "school", "household"})

# R2 第二层：导入文件内存上限（与 DataValidatorService / EntityImportValidator
# 的 MAX_FILE_SIZE=10MB 业务口径一致）。此处用模块常量而非读校验器实例属性：
# mock 环境下实例属性为 MagicMock，比较会抛 TypeError。
_IMPORT_MAX_FILE_SIZE = 10 * 1024 * 1024
# 与 ExcelImporterService.MAX_ROWS 保持同一口径；用模块常量避免测试替换
# ExcelImporterService 为 MagicMock 时 MAX_ROWS 变成 Mock 导致比较 TypeError。
_IMPORT_MAX_ROWS = 1000
_IMPORT_MAX_FILE_SIZE_MSG = f"文件大小超过限制，最大允许 {_IMPORT_MAX_FILE_SIZE / (1024 * 1024)}MB"

router = APIRouter(prefix="/import", tags=["数据导入"])


# ==================== Response Schemas ====================


class ImportErrorResponse(BaseModel):
    """导入错误响应"""

    row_number: int = Field(..., description="错误行号")
    field_name: str = Field(..., description="错误字段")
    error_code: str = Field(..., description="错误代码")
    message: str = Field(..., description="错误信息")
    value: Optional[str] = Field(None, description="错误值")


class ImportResultResponse(BaseModel):
    """导入结果响应"""

    success: bool = Field(..., description="是否成功")
    total_rows: int = Field(..., description="总行数")
    success_rows: int = Field(..., description="成功行数")
    failed_rows: int = Field(..., description="失败行数")
    skipped_rows: int = Field(..., description="跳过行数")
    error_count: int = Field(..., description="错误数量")
    errors: List[ImportErrorResponse] = Field(default_factory=list, description="错误列表")
    created_ids: List[int] = Field(default_factory=list, description="创建的记录ID")
    import_history_id: Optional[int] = Field(None, description="导入历史ID")


class ValidationSummaryResponse(BaseModel):
    """验证摘要响应"""

    is_valid: bool = Field(..., description="是否有效")
    total_rows: int = Field(..., description="总行数")
    valid_rows: int = Field(..., description="有效行数")
    invalid_rows: int = Field(..., description="无效行数")
    error_count: int = Field(..., description="错误数量")
    warning_count: int = Field(..., description="警告数量")
    errors_by_type: Dict[str, int] = Field(default_factory=dict, description="按类型分组的错误数量")
    errors_by_field: Dict[str, int] = Field(default_factory=dict, description="按字段分组的错误数量")
    warnings: List[str] = Field(default_factory=list, description="警告列表")
    first_errors: List[Dict[str, Any]] = Field(default_factory=list, description="前10个错误详情")


class ImportHistoryResponse(BaseModel):
    """导入历史响应"""

    id: int
    user_id: int
    file_name: str
    file_size: int
    import_mode: str
    entity_type: str
    status: str
    total_rows: Optional[int]
    success_rows: Optional[int]
    failed_rows: Optional[int]
    started_at: Optional[datetime]
    completed_at: Optional[datetime]
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ImportHistoryListResponse(BaseModel):
    """导入历史列表响应"""

    items: List[ImportHistoryResponse]
    total: int
    page: int
    page_size: int


# ==================== API Endpoints ====================


@router.get("/template")
async def download_import_template(
    entity_type: str = Query(
        "supported_village",
        description="实体类型: supported_village, project, fund, school, policy",
    ),
    current_user: User = Depends(get_current_user),
):
    """
    下载导入模板

    Requirements: 1.1, 1.9

    - entity_type: 实体类型，支持 supported_village、project、fund、school、policy
    - 返回 Excel 模板文件，包含所有字段说明和示例数据
    - 统一样式：绿色主题 (ExcelTemplateService)
    """
    template_service = ExcelTemplateService()
    entity_labels = {
        "supported_village": "帮扶村",
        "project": "项目",
        "fund": "资金",
        "school": "学校",
        "policy": "政策",
        "household": "一户一档",
    }
    method_map = {
        "supported_village": "generate_village_template",
        "project": "generate_project_template",
        "fund": "generate_fund_template",
        "school": "generate_school_template",
        "policy": "generate_policy_template",
        "household": "generate_household_template",
    }

    method_name = method_map.get(entity_type)
    if not method_name:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的实体类型: {entity_type}，支持 {', '.join(method_map.keys())}",
        )

    content = getattr(template_service, method_name)()

    label = entity_labels.get(entity_type, entity_type)
    filename = f"{label}导入模板_{datetime.now().strftime('%Y%m%d')}.xlsx"

    return Response(
        content=content,
        media_type=_XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


@router.get("/export-fill")
async def export_fill_template(
    entity_type: str = Query(
        "supported_village",
        description="实体类型: supported_village, project, fund, school, household",
    ),
    ids: Optional[str] = Query(None, description="要导出的记录 ID，逗号分隔；缺省导出全部可见记录"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """导出「已填数据」的导入模板（含 ID 列），用于单条/批量回导更新。

    - 表头与官方导入模板一致，回导时按 `ID` 更新既有记录；
    - 未传 `ids` 时导出当前账号数据权限内的全部记录（上限 5000 条）。
    """
    if entity_type not in VALID_ENTITY_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的实体类型: {entity_type}，支持 {', '.join(sorted(VALID_ENTITY_TYPES))}",
        )

    parsed_ids: Optional[List[int]] = None
    if ids:
        try:
            parsed_ids = [int(item) for item in ids.split(",") if item.strip()]
        except ValueError:
            raise HTTPException(status_code=400, detail="ids 必须是逗号分隔的整数")

    service = FillTemplateService(db, current_user=current_user)
    try:
        content = service.export(entity_type, parsed_ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    label = FILL_ENTITY_LABELS.get(entity_type, entity_type)
    filename = f"{label}填报_{datetime.now().strftime('%Y%m%d')}.xlsx"
    headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"}
    if service.total_records > FILL_MAX_EXPORT_ROWS:
        headers.update({
            "X-Export-Truncated": "true",
            "X-Export-Total": str(service.total_records),
            "X-Export-Returned": str(FILL_MAX_EXPORT_ROWS),
            "X-Export-Limit": str(FILL_MAX_EXPORT_ROWS),
        })
    return Response(content=content, media_type=_XLSX_MEDIA_TYPE, headers=headers)


@router.post("/villages", response_model=ImportResultResponse)
async def import_villages(
    file: UploadFile = File(..., description="Excel文件 (.xlsx/.xls)"),
    mode: str = Query("incremental", description="导入模式: incremental(增量) / full(全量覆盖)"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    导入帮扶村数据（向后兼容，等价于 entity_type=supported_village）
    """
    return await _import_entities(
        file=file,
        mode=mode,
        entity_type="supported_village",
        current_user=current_user,
        db=db,
    )


@router.post("/entities", response_model=ImportResultResponse)
async def import_entities(
    file: UploadFile = File(..., description="Excel文件 (.xlsx/.xls)"),
    mode: str = Query("incremental", description="导入模式: incremental(增量) / full(全量覆盖)"),
    entity_type: str = Query(
        "supported_village",
        description="实体类型: supported_village, project, fund, school, household",
    ),
    dry_run: bool = Query(False, description="仅校验不实际导入，返回错误行号+修正建议"),
    validate_county: bool = Query(True, description="是否校验县/市范围"),
    validate_tiered_level: bool = Query(True, description="是否校验梯次等级"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    通用实体导入

    - file: Excel文件，支持 .xlsx 和 .xls 格式
    - mode: 导入模式（incremental / full）
    - entity_type: 实体类型（supported_village, project, fund, school, household）
    - dry_run: 仅校验不导入，返回错误行号 + 修正建议
    """
    return await _import_entities(
        file=file,
        mode=mode,
        entity_type=entity_type,
        dry_run=dry_run,
        validate_county=validate_county,
        validate_tiered_level=validate_tiered_level,
        current_user=current_user,
        db=db,
    )


async def _import_entities(
    file: UploadFile,
    mode: str,
    entity_type: str,
    current_user: User,
    db: Session,
    dry_run: bool = False,
    validate_county: bool = True,
    validate_tiered_level: bool = True,
) -> ImportResultResponse:
    """通用实体导入内部处理。dry_run=True 仅校验不写入数据库。"""
    try:
        import_mode = ImportMode(mode)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"无效的导入模式: {mode}，支持 incremental 或 full")

    # W25 收口：导入是**写操作**，必须限管理员（原实现全部导入端点只有
    # get_current_user）。普通用户上传一个 Excel 即可触发 full 模式：
    # 先经 _soft_delete_scoped 软删本组织全部帮扶村/项目/经费/学校，
    # 再按 Excel 内的 organization_code 把数据写进任意组织（见 excel_importer）。
    if not is_admin(current_user):
        raise HTTPException(status_code=403, detail="仅管理员可执行数据导入")

    # full（全量覆盖）会先软删本组织数据 → 仅超管可执行，避免部门级 admin
    # 误操作/恶意清空本单位台账。
    if import_mode is ImportMode.FULL and not is_superuser(current_user):
        raise HTTPException(
            status_code=403,
            detail="全量覆盖导入（mode=full）仅超级管理员可执行：该模式会先软删本组织全部数据",
        )

    if not file.filename:
        raise HTTPException(status_code=400, detail="文件名不能为空")

    from app.core.office_formats import is_spreadsheet_upload, spreadsheet_upload_hint

    if not is_spreadsheet_upload(file.filename):
        raise HTTPException(status_code=400, detail=spreadsheet_upload_hint())

    if entity_type not in VALID_ENTITY_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的实体类型: {entity_type}，支持 {', '.join(VALID_ENTITY_TYPES)}",
        )

    # R2 第二层：分块读取 + 滚动计数，超限即停（原 `await file.read()`
    # 先整包入内存；单机离线部署下单请求即可 OOM）。下游导入服务仍会
    # 按行数/字段做业务校验。
    #
    # W15 深审 #53：上游闸门必须与下游业务口径一致。此前 /entities 读全局
    # settings.MAX_FILE_SIZE（50MB），而校验器 validate_file_size 与 /validate、
    # /preview 都是 10MB —— 10~50MB 的文件在这里被放行、到导入器才被拒，
    # 各端点行为/状态码不一致（且白白把 50MB 读进内存）。统一到模块常量。
    file_bytes = await read_upload_with_limit(
        file, _IMPORT_MAX_FILE_SIZE,
        status_code=400,
        error_detail=_IMPORT_MAX_FILE_SIZE_MSG,
    )

    if dry_run:
        # 仅校验模式：独立 DB 会话 + 屏蔽提交，执行完毕统一回滚。
        # 历史缺陷：导入服务内部 safe_commit 会真实落库，导致"仅校验"
        # 实际写入了数据（会话关闭无法撤销已提交事务）。
        # 校验模式必须打开请求所在数据空间的库；直接 SessionLocal 会在恢复空间
        # 中连到默认库，校验结果与实际导入对象不一致。
        dry_db = new_space_session()
        setattr(dry_db, "commit", lambda: None)  # 屏蔽会话内一切提交（含 safe_commit）
        try:
            dry_importer = ExcelImporterService(dry_db, current_user=current_user)
            # import_data 是同步实现（只接受 file_content/file_name/file_size），
            # 不能把 async 包装的 filename/content_type 直接传进去；用 sync() 在
            # 工作线程内驱动 import_data_async，保留原有校验语义（文件类型/大小）。
            result = await run_in_thread(
                sync(dry_importer.import_data_async),
                file_bytes=file_bytes,
                filename=file.filename or "",
                content_type=file.content_type or "",
                user_id=current_user.id,
                mode=import_mode,
                entity_type=entity_type,
                validate_county=validate_county,
                validate_tiered_level=validate_tiered_level,
            )
        finally:
            try:
                dry_db.rollback()
            except Exception as exc:  # pragma: no cover - 防御性回滚：dry-run 会话仅在未预期异常时需要回滚  # noqa: BLE001 - 兜底但必须留痕
                logger.warning('_import_entities 兜底失败（已降级）: %s', exc, exc_info=True)
                pass
            dry_db.close()
    else:
        importer = ExcelImporterService(db, current_user=current_user)
        result = await run_in_thread(
            sync(importer.import_data_async),
            file_bytes=file_bytes,
            filename=file.filename or "",
            content_type=file.content_type or "",
            user_id=current_user.id,
            mode=import_mode,
            entity_type=entity_type,
            validate_county=validate_county,
            validate_tiered_level=validate_tiered_level,
        )
        # 单机防丢失：数据导入成功后触发一次即时备份（后台线程，不阻塞响应）
        from app.services.immediate_backup import trigger_immediate_backup

        trigger_immediate_backup(description=f"导入{entity_type}后备份", delay=1.0)

    # R61：0 行不再返回「成功」——官方模板的示例行会被跳过，用户在示例行上直接
    # 改写时此前会静默得到 0 条入库。明确报错并给出可执行指引，避免"假成功"。
    # 仅对「解析成功但无数据行」返回 400；文件损坏/格式不支持仍按既有契约返回
    # 200 + errors 明细（W25 角色门禁用例依赖该契约）。
    if getattr(result, "no_data_rows", False) is True:
        raise HTTPException(
            status_code=400,
            detail=(
                "未解析到任何数据行：模板中的示例行不会导入，请在示例行下方新增数据行"
                "（或删除示例行后填写）；若已填写，请确认没有整行沿用示例内容。"
            ),
        )

    return ImportResultResponse(**result.to_dict())


def _resolve_validator(entity_type: str):
    """根据实体类型选择验证器和解析配置"""
    validator: Any
    if entity_type == "supported_village":
        validator = DataValidatorService()
        header_parser = validator.parse_excel_headers
        example_markers = ["某某部门", "示例部门"]
    else:
        validator = EntityImportValidator(entity_type)
        header_parser = validator.parse_excel_headers
        example_markers = ["某某村", "示例名称", "某某希望小学", "某某帮扶单位"]
    return validator, header_parser, example_markers


def _parse_excel_rows(file_content: bytes, header_parser, example_markers):
    """解析Excel文件，返回行数据列表（.xlsx/.xls/WPS .et 均可）"""
    from app.services.office_reader import load_workbook_any

    wb = load_workbook_any(file_content)
    ws = wb.active
    rows = []
    header_mapping = {}

    for row_idx, row in enumerate(ws.iter_rows(values_only=True), 1):
        if row_idx == 1:
            headers = [str(cell).strip() if cell else "" for cell in row]
            header_mapping = header_parser(headers)
            continue
        if row_idx == 2:
            first_value = row[0] if len(row) > 0 else None
            if first_value and str(first_value).strip() in example_markers:
                continue
        if all(cell is None or (isinstance(cell, str) and not cell.strip()) for cell in row):
            continue
        row_data = {}
        for col_idx, cell_value in enumerate(row):
            if col_idx in header_mapping:
                row_data[header_mapping[col_idx]] = cell_value
        if row_data:
            rows.append(row_data)

    wb.close()
    return rows


def _build_entity_validation_summary(result, validator):
    """为实体类型构建完整验证摘要，含错误分组统计"""
    summary = {
        "is_valid": result.is_valid,
        "total_rows": result.total_rows,
        "valid_rows": result.valid_rows,
        "invalid_rows": result.total_rows - result.valid_rows,
        "error_count": len(result.errors),
        "warning_count": len(result.warnings),
        "errors_by_type": {},
        "errors_by_field": {},
        "warnings": result.warnings,
        "first_errors": [e.to_dict() for e in result.errors[:10]],
    }
    error_by_type = {}
    error_by_field = {}
    for error in result.errors:
        code = error.error_code.value if hasattr(error.error_code, "value") else str(error.error_code)
        error_by_type[code] = error_by_type.get(code, 0) + 1
        if error.field_name:
            label = validator._get_field_label(error.field_name)
            error_by_field[label] = error_by_field.get(label, 0) + 1
    summary["errors_by_type"] = error_by_type
    summary["errors_by_field"] = error_by_field
    return summary


@router.post("/validate", response_model=ValidationSummaryResponse)
async def validate_import_data(
    file: UploadFile = File(..., description="Excel文件 (.xlsx/.xls)"),
    entity_type: str = Query(
        "supported_village",
        description="实体类型: supported_village, project, fund, school, household",
    ),
    validate_county: bool = Query(True, description="是否验证县 / 市字段"),
    validate_tiered_level: bool = Query(True, description="是否验证梯次等级字段"),
    current_user: User = Depends(get_current_user),
):
    """
    验证导入数据（不执行实际导入）

    Requirements: 20.1 - 数据导入功能验证
    """
    if not file.filename:
        raise HTTPException(status_code=400, detail="文件名不能为空")

    if entity_type not in VALID_ENTITY_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的实体类型: {entity_type}，支持 {', '.join(VALID_ENTITY_TYPES)}",
        )

    validator, header_parser, example_markers = _resolve_validator(entity_type)

    is_valid, error_msg = validator.validate_file_format(file.filename)
    if not is_valid:
        raise HTTPException(status_code=400, detail=error_msg)

    # R2 第二层：分块读取 + 滚动计数，超限即停（原 `await file.read()`
    # 先物化全量再校验，校验只能拒绝请求、挡不住内存峰值）。
    # 上限取校验器业务口径，超限文案与 validate_file_size 保持一致。
    file_content = await read_upload_with_limit(
        file, _IMPORT_MAX_FILE_SIZE,
        status_code=400,
        error_detail=_IMPORT_MAX_FILE_SIZE_MSG,
    )

    try:
        # 与 /import 共用 ExcelImporterService.parse_excel：表头探测、示例行跳过、
        # 英文表头/ID 回导映射必须完全一致，否则会出现“校验通过、导入失败”。
        parser = ExcelImporterService(None)
        rows, _headers = await run_in_thread(parser.parse_excel, file_content, entity_type)
        if len(rows) > _IMPORT_MAX_ROWS:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"数据行数超过限制，单次最多导入 {_IMPORT_MAX_ROWS} 条记录，"
                    f"当前 {len(rows)} 条"
                ),
            )
    except HTTPException:
        raise
    except Exception:
        # R28 §3：面向用户的文案保持泛化（W1 不变量 #6：异常原文不出站），
        # 但真实原因必须进日志——原实现把解析异常静默吞掉，模板/编码类问题
        # 无从定位。
        logger.error("Excel 校验解析失败（validate）", exc_info=True)
        raise HTTPException(status_code=400, detail="Excel文件解析失败，请稍后重试或联系管理员")

    if entity_type == "supported_village":
        result = validator.validate_import_data(
            rows=rows,
            validate_county=validate_county,
            validate_tiered_level=validate_tiered_level,
        )
        summary = validator.get_validation_summary(result)
    else:
        result = validator.validate_batch(rows)
        summary = _build_entity_validation_summary(result, validator)

    return ValidationSummaryResponse(**summary)


class PreviewRowResponse(BaseModel):
    """预览行数据"""

    row_number: int
    data: Dict[str, Any]
    has_error: bool = False
    errors: List[ImportErrorResponse] = Field(default_factory=list)
    is_duplicate_in_db: bool = False


class ImportPreviewResponse(BaseModel):
    """导入预览响应"""

    total_rows: int
    valid_rows: int
    invalid_rows: int
    duplicate_in_db_rows: int = Field(0, description="与数据库已有记录重复的行数")
    rows: List[PreviewRowResponse] = Field(default_factory=list, description="前50行预览数据")
    warnings: List[str] = Field(default_factory=list)


def _setup_preview_entity(entity_type: str, db: Session, rows=None):
    """设置预览所需的验证器和重复检测字段

    入口按白名单校验实体类型：仅 supported_village/project/fund/school 会被
    分发到对应验证器与模型。其余类型（含 EntityImportValidator 会接受但不在
    分发链上的未知类型）在此直接以 400 拒绝，避免走到下方 getattr 时
    EntityModel 未绑定抛出 NameError（进而 500）。

    R28-M14：重复检测此前对 project/fund/school 做**全表**名称扫描
    （`db.query(列).all()` 把整表载入内存，无分页/无数据域）。改为只查导入
    行中实际出现的名称（IN 查询，名称集合上限 = 预览行数），
    `rows` 缺省时退化为原全表口径（向后兼容既有调用方）。
    """
    if entity_type not in VALID_ENTITY_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的实体类型: {entity_type}，支持 {', '.join(VALID_ENTITY_TYPES)}",
        )
    validator: Any
    if entity_type == "supported_village":
        validator = DataValidatorService()
        duplicate_field = "village_name"
    else:
        validator = EntityImportValidator(entity_type)
        duplicate_field = validator.config.get("duplicate_key", "name")
    column = _preview_duplicate_column(entity_type, duplicate_field)
    return validator, duplicate_field, _existing_names(db, column, duplicate_field, rows)


def _preview_duplicate_column(entity_type: str, duplicate_field: str):
    """解析实体类型 → 重复检测所用的 ORM 列（分发链唯一出口）。

    R28-M14：分发链末端由「隐式回退 school → 未绑定 EntityModel 抛 NameError（500）」
    改为**显式 fail-closed 400**。白名单已在 `_setup_preview_entity` 入口拦截未知类型，
    本分支只在白名单被改动/绕过时才可达。
    """
    if entity_type == "supported_village":
        from app.models.supported_village import SupportedVillage

        return SupportedVillage.village_name
    if entity_type == "project":
        from app.models.project import Project

        return getattr(Project, duplicate_field)
    if entity_type == "fund":
        from app.models.fund import Fund

        return getattr(Fund, duplicate_field)
    if entity_type == "school":
        from app.models.school import School

        return getattr(School, duplicate_field)
    if entity_type == "household":
        from app.models.household import Household

        return getattr(Household, duplicate_field)
    raise HTTPException(
        status_code=400,
        detail=f"不支持的实体类型: {entity_type}，支持 {', '.join(VALID_ENTITY_TYPES)}",
    )


def _existing_names(db: Session, column, duplicate_field: str, rows=None) -> set:
    """已存在的重复键值集合（R28-M14）。

    传入 rows 时只查这些行实际出现的名称（IN 查询）；否则退回全表扫描。
    注意 SQL 参数上限：按名称去重后仍可能很多，故分块查询（每块 500）。
    """
    if rows is None:
        return set(
            name[0].strip().lower() for name in db.query(column).all() if name[0]
        )

    wanted = set()
    for row in rows:
        value = (row.get(duplicate_field) or "").strip()
        if value:
            wanted.add(value)
    if not wanted:
        return set()

    found = set()
    wanted_list = sorted(wanted)
    for start in range(0, len(wanted_list), 500):
        chunk = wanted_list[start:start + 500]
        for name in db.query(column).filter(column.in_(chunk)).all():
            if name[0]:
                found.add(name[0].strip().lower())
    return found


def _build_preview_row_response(row, idx, validator, existing_names, duplicate_field, file_dup_errors=None):
    """处理单行预览数据，返回错误列表和重复标记。

    帮扶村预览必须走与 /validate、/import 相同的增强校验（县/市、梯次等级），
    不能只用 validate_row，否则预览会漏掉导入阶段才拒绝的字段。
    """
    # 测试会把这个类替换为 MagicMock；用类名判断，避免 isinstance 的第二个参数
    # 在 mock 场景下不是 type 而抛 TypeError。
    if type(validator).__name__ == "DataValidatorService":
        row_errors = validator.validate_import_data(
            [row], validate_county=True, validate_tiered_level=True
        ).errors
    else:
        row_errors = validator.validate_row(row, idx)
    if file_dup_errors:
        row_errors = list(row_errors) + list(file_dup_errors)
    is_dup = False
    dup_value = (row.get(duplicate_field) or "").strip()
    if dup_value and dup_value.lower() in existing_names:
        is_dup = True
    return row_errors, is_dup


def _to_import_error_response(e):
    """将导入错误转换为响应对象"""
    return ImportErrorResponse(
        row_number=e.row_number,
        field_name=e.field_name,
        error_code=(e.error_code.value if hasattr(e.error_code, "value") else str(e.error_code)),
        message=e.message,
        value=str(e.value) if e.value is not None else None,
    )


@router.post("/preview", response_model=ImportPreviewResponse)
async def preview_import_data(  # noqa: C901 - 预览含解析/校验/查重多分支
    file: UploadFile = File(..., description="Excel文件 (.xlsx/.xls)"),
    entity_type: str = Query(
        "supported_village",
        description="实体类型: supported_village, project, fund, school, household",
    ),
    mode: str = Query("incremental", pattern="^(incremental|full)$", description="导入模式"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    导入预览（解析 Excel 后返回数据但不入库）

    功能：
    - 解析 Excel 文件并返回前 50 行解析结果
    - 对每行执行格式校验、必填字段校验
    - 检测与数据库已有记录的重复
    - 用户确认后再调用 /import/entities 执行实际导入
    """
    if not file.filename:
        raise HTTPException(status_code=400, detail="文件名不能为空")

    if entity_type not in VALID_ENTITY_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的实体类型: {entity_type}，支持 {', '.join(VALID_ENTITY_TYPES)}",
        )

    # R28-M14：重复检测所需的"已存在名称"必须等解析出 rows 之后再查，
    # 以便只查导入行实际出现的名称（IN 查询）而不是全表扫描。
    validator, duplicate_field, _ = _setup_preview_entity(entity_type, db, rows=[])

    # 先做格式校验（保持既有错误优先级），再做分块限长读取（R2 第二层）
    is_valid, error_msg = validator.validate_file_format(file.filename)
    if not is_valid:
        raise HTTPException(status_code=400, detail=error_msg)

    # 上限取校验器业务口径，超限文案与其 validate_file_size 保持一致
    file_content = await read_upload_with_limit(
        file, _IMPORT_MAX_FILE_SIZE,
        status_code=400,
        error_detail=_IMPORT_MAX_FILE_SIZE_MSG,
    )

    try:
        importer = ExcelImporterService(db, current_user=current_user)
        rows, _headers = await run_in_thread(
            importer.parse_excel, file_content, entity_type=entity_type
        )
    except Exception:
        # R28 §3：同 validate 路径——用户看到泛化文案，真实原因进日志（exc_info）。
        logger.error("Excel 预览解析失败（preview）", exc_info=True)
        raise HTTPException(status_code=400, detail="Excel文件解析失败，请稍后重试或联系管理员")

    if len(rows) > _IMPORT_MAX_ROWS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"数据行数超过限制，单次最多导入 {_IMPORT_MAX_ROWS} 条记录，"
                f"当前 {len(rows)} 条"
            ),
        )

    # R28-M14：按导入行名称 IN 查询（替代原全表扫描）
    existing_names = _existing_names(
        db, _preview_duplicate_column(entity_type, duplicate_field), duplicate_field, rows
    )

    # 文件内重复与导入器 check_duplicates 同口径：预览必须提前暴露，
    # 否则用户看到“全部有效”，点导入却被整批拒绝。
    file_dup_map: Dict[int, list] = {}
    try:
        for dup_error in validator.check_duplicates(rows):
            file_dup_map.setdefault(dup_error.row_number, []).append(dup_error)
    except (TypeError, ValueError, KeyError, AttributeError):
        # 校验器契约异常时降级为仅数据库查重，避免预览整体 500。
        logger.warning("预览文件内查重失败（降级为仅数据库查重）", exc_info=True)

    preview_rows = []
    valid_count = 0
    invalid_count = 0
    db_dup_count = 0

    for idx, row in enumerate(rows, 1):
        row_errors, is_dup = _build_preview_row_response(
            row, idx, validator, existing_names, duplicate_field, file_dup_map.get(idx)
        )

        if is_dup:
            db_dup_count += 1
        if len(row_errors) > 0:
            invalid_count += 1
        else:
            valid_count += 1

        if idx <= 50:
            preview_rows.append(
                PreviewRowResponse(
                    row_number=idx,
                    data=row,
                    has_error=len(row_errors) > 0,
                    errors=[_to_import_error_response(e) for e in row_errors],
                    is_duplicate_in_db=is_dup,
                )
            )

    warnings = validator._generate_warnings(rows) if rows else []
    if db_dup_count > 0:
        if mode == "full":
            warnings.insert(0, f"发现 {db_dup_count} 条记录与数据库已有记录重复（全量模式将软删重建）")
        else:
            warnings.insert(0, f"发现 {db_dup_count} 条记录与数据库已有记录重复（增量导入时将被跳过）")
    if file_dup_map:
        warnings.insert(0, f"文件内存在 {sum(len(v) for v in file_dup_map.values())} 条重复，导入将被拒绝")

    return ImportPreviewResponse(
        total_rows=len(rows),
        valid_rows=valid_count,
        invalid_rows=invalid_count,
        duplicate_in_db_rows=db_dup_count,
        rows=preview_rows,
        warnings=warnings,
    )


@router.get("/history")
async def get_import_history(
    page: int = Query(1, ge=1, description="页码"),
    page_size: int = Query(20, ge=1, le=100, description="每页数量"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    获取导入历史

    Requirements: 1.8

    - 返回当前用户的导入历史记录
    - 支持分页查询
    """
    importer = ExcelImporterService(db, current_user=current_user)
    histories, total = importer.get_import_history(user_id=current_user.id, page=page, page_size=page_size)

    items_list = [ImportHistoryResponse.model_validate(h).model_dump(mode="json") for h in histories]
    return ok_list(items=items_list, total=total, page=page, page_size=page_size)


@router.get("/history/{history_id}", response_model=ImportHistoryResponse)
async def get_import_history_detail(
    history_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    获取导入历史详情

    Requirements: 1.8

    - 返回指定ID的导入历史记录详情
    """
    importer = ExcelImporterService(db, current_user=current_user)
    history = importer.get_import_history_by_id(history_id)

    if not history:
        raise HTTPException(status_code=404, detail="导入历史记录不存在")

    # 验证权限（只能查看自己的记录，管理员可查看所有）
    if history.user_id != current_user.id and not is_superuser(current_user):
        raise HTTPException(status_code=403, detail="无权查看此记录")

    return ImportHistoryResponse.model_validate(history)
