"""汇总中心端（B4）：单位注册与查询（含 P1 单位签名密钥查看/吊销）。

- 仅 ``principal_type == center_admin`` 可访问（旧账号/超管不因角色放行）；
- 新边界只读写 ``units`` 表，不读写旧 ``organizations``；
- 新主体访问 legacy 路由由 ``compat_boundary`` 在鉴权链统一 403；
- 密钥（P1）：中心只能**查看公钥/指纹**与**吊销**；生成/轮换在基层本机（``/unit/me/keys``）
  由 ``unit_admin`` 执行，私钥不出本机 —— 中心不代持基层私钥。
"""

from pathlib import Path
from typing import List, Optional, cast

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.v1.deps import require_action
from app.core.compat_boundary import require_center_principal
from app.core.database import get_db
from app.core.response import ok_list, success_response
from app.core.security import get_current_user
from app.core.transaction import safe_commit
from app.models.unit import Unit, UnitGrant
from app.services import report_package_service, unit_key_service
from app.services.report_package_service import ReportPackageError
from app.services.unit_key_service import CODE_CONFLICT, CODE_NOT_FOUND, UnitKeyError
from app.utils.audit_logger import AuditAction, log_audit
from app.utils.upload_helper import read_upload_with_limit

router = APIRouter(prefix="/center", tags=["汇总中心"])


class UnitCreateRequest(BaseModel):
    """新建单位请求体（unit_code 创建后不可变）。"""

    unit_code: str = Field(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    name: str = Field(..., min_length=1, max_length=200)
    unit_type: str = Field(..., pattern=r"^(center|grassroots)$")
    parent_id: Optional[int] = None
    legacy_organization_id: Optional[int] = None


class UnitUpdateRequest(BaseModel):
    """更新单位可编辑字段（仅提交出现的字段生效；unit_code 不可变）。"""

    name: Optional[str] = Field(None, min_length=1, max_length=200)
    status: Optional[str] = Field(None, pattern=r"^(active|inactive)$")
    parent_id: Optional[int] = None
    legacy_organization_id: Optional[int] = None


class UnitGrantItem(BaseModel):
    """单条单位表单授权（三态，无继承）。"""

    form_code: str = Field(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    grant_level: str = Field(..., pattern=r"^(view|edit|none)$")


class UnitGrantsUpdateRequest(BaseModel):
    """单位授权批量写入请求体（按 form_code 合并 upsert；未列出的表单不变）。"""

    grants: List[UnitGrantItem] = Field(default_factory=list, max_length=200)


class CenterKeyValidDaysRequest(BaseModel):
    """生成/轮换汇总中心回执签名密钥请求体（valid_days 省略 = 不过期）。"""

    valid_days: Optional[int] = Field(None, ge=1, le=3650)


def _resolve_center_unit(db: Session, current_user) -> Unit:
    """确定当前中心管理员所属的汇总中心单位。

    优先账号绑定的 ``unit_id``；未绑定且全库仅有一个汇总中心时回退到它；
    多个中心却未绑定时拒绝，避免任意挑一个中心密钥签名。
    """
    unit_id = getattr(current_user, "unit_id", None)
    if unit_id is not None:
        unit = (
            db.query(Unit)
            .filter(Unit.id == unit_id, Unit.unit_type == "center")
            .first()
        )
        if unit is None:
            raise HTTPException(status_code=404, detail="账号绑定的汇总中心单位不存在")
        return unit
    centers = db.query(Unit).filter(Unit.unit_type == "center").all()
    if not centers:
        raise HTTPException(status_code=404, detail="尚未登记汇总中心单位")
    if len(centers) > 1:
        raise HTTPException(status_code=400, detail="存在多个汇总中心单位，请为账号绑定所属单位")
    return centers[0]


def _key_http_error(exc: UnitKeyError) -> HTTPException:
    """把密钥服务错误码映射为 HTTP 状态（not_found→404, conflict→409, 其余→400）。"""
    status = {CODE_NOT_FOUND: 404, CODE_CONFLICT: 409}.get(exc.code, 400)
    return HTTPException(status_code=status, detail=str(exc))


def _report_package_http_error(exc: ReportPackageError) -> HTTPException:
    """把上报包服务错误码映射为 HTTP 状态（非法→400, 越权→403, 冲突→409）。"""
    status = {
        report_package_service.CODE_NOT_FOUND: 404,
        report_package_service.CODE_CONFLICT: 409,
        report_package_service.CODE_TAMPER: 409,
        report_package_service.CODE_STATE: 409,
        report_package_service.CODE_FORBIDDEN: 403,
        report_package_service.CODE_KEY: 409,
        report_package_service.CODE_KEY_UNTRUSTED: 409,
    }.get(exc.code, 400)
    return HTTPException(status_code=status, detail=str(exc))


def _audit_report_package_rejected(current_user, package_id: str, exc: ReportPackageError) -> None:
    """记录上报包拒绝/篡改审计。"""
    action = (
        AuditAction.PACKAGE_TAMPER
        if exc.code == report_package_service.CODE_TAMPER
        else AuditAction.REPORT_PACKAGE_REJECTED
    )
    log_audit(
        action,
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="report_package",
        resource_id=package_id,
        details={"code": exc.code, "reason": str(exc)},
        principal_type="center_admin",
    )


def _get_unit_or_404(db: Session, unit_id: int) -> Unit:
    unit = db.query(Unit).filter(Unit.id == unit_id).first()
    if unit is None:
        raise HTTPException(status_code=404, detail="单位不存在")
    return unit


def _unit_grants(db: Session, unit_id: int) -> List[UnitGrant]:
    return (
        db.query(UnitGrant)
        .filter(UnitGrant.unit_id == unit_id)
        .order_by(UnitGrant.form_code.asc())
        .all()
    )


@router.get("/units", dependencies=[Depends(require_action("units:read", module="units"))])
async def list_units(
    unit_type: Optional[str] = None,
    status: Optional[str] = None,
    keyword: Optional[str] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """分页查询单位主档（按 unit_code / name 关键字过滤）。"""
    require_center_principal(current_user)

    query = db.query(Unit)
    if unit_type:
        query = query.filter(Unit.unit_type == unit_type)
    if status:
        query = query.filter(Unit.status == status)
    if keyword:
        like = f"%{keyword}%"
        query = query.filter((Unit.unit_code.like(like)) | (Unit.name.like(like)))
    total = query.count()
    rows = query.order_by(Unit.id.asc()).offset((page - 1) * page_size).limit(page_size).all()
    return ok_list([row.to_dict() for row in rows], total, page, page_size)


@router.post("/units", dependencies=[Depends(require_action("units:write", module="units"))])
async def create_unit(
    payload: UnitCreateRequest,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """登记新单位（单位编码唯一；汇总中心不可挂上级；基层可挂到汇总中心）。"""
    require_center_principal(current_user)

    if db.query(Unit).filter(Unit.unit_code == payload.unit_code).first():
        raise HTTPException(status_code=409, detail="单位编码已存在")
    if payload.legacy_organization_id is not None and (
        db.query(Unit)
        .filter(Unit.legacy_organization_id == payload.legacy_organization_id)
        .first()
    ):
        raise HTTPException(status_code=409, detail="该旧组织已映射到其他单位")
    if payload.parent_id is not None:
        parent = db.query(Unit).filter(Unit.id == payload.parent_id).first()
        if parent is None:
            raise HTTPException(status_code=404, detail="上级单位不存在")
        if parent.unit_type != "center":
            raise HTTPException(status_code=400, detail="上级单位必须为汇总中心")
        if payload.unit_type != "grassroots":
            raise HTTPException(status_code=400, detail="汇总中心不能指定上级单位")

    unit = Unit(
        unit_code=payload.unit_code,
        name=payload.name,
        unit_type=payload.unit_type,
        parent_id=payload.parent_id,
        legacy_organization_id=payload.legacy_organization_id,
    )
    db.add(unit)
    try:
        safe_commit(db)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="单位编码已存在")
    db.refresh(unit)

    log_audit(
        cast(AuditAction, "unit_create"),
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="unit",
        resource_id=str(unit.id),
        details={"unit_code": unit.unit_code, "unit_type": unit.unit_type},
        principal_type="center_admin",
        unit_code=unit.unit_code,
    )
    return success_response(unit.to_dict(), message="单位创建成功")


@router.patch(
    "/units/{unit_id}",
    dependencies=[Depends(require_action("units:write", module="units"))],
)
async def update_unit(
    unit_id: int,
    payload: UnitUpdateRequest,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """更新单位名称/状态/上级/旧组织映射（unit_code 不可变）。"""
    require_center_principal(current_user)
    unit = _get_unit_or_404(db, unit_id)
    fields = payload.model_fields_set
    changed: List[str] = []
    if "name" in fields and payload.name is not None:
        unit.name = payload.name
        changed.append("name")
    if "status" in fields and payload.status is not None:
        unit.status = payload.status
        changed.append("status")
    if "parent_id" in fields:
        if payload.parent_id is not None:
            if payload.parent_id == unit.id:
                raise HTTPException(status_code=400, detail="上级单位不能是自身")
            parent = db.query(Unit).filter(Unit.id == payload.parent_id).first()
            if parent is None:
                raise HTTPException(status_code=404, detail="上级单位不存在")
            if parent.unit_type != "center":
                raise HTTPException(status_code=400, detail="上级单位必须为汇总中心")
            if unit.unit_type != "grassroots":
                raise HTTPException(status_code=400, detail="汇总中心不能指定上级单位")
        unit.parent_id = payload.parent_id
        changed.append("parent_id")
    if "legacy_organization_id" in fields:
        if payload.legacy_organization_id is not None:
            occupied = (
                db.query(Unit)
                .filter(
                    Unit.legacy_organization_id == payload.legacy_organization_id,
                    Unit.id != unit.id,
                )
                .first()
            )
            if occupied:
                raise HTTPException(status_code=409, detail="该旧组织已映射到其他单位")
        unit.legacy_organization_id = payload.legacy_organization_id
        changed.append("legacy_organization_id")
    safe_commit(db)
    db.refresh(unit)

    log_audit(
        cast(AuditAction, "unit_update"),
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="unit",
        resource_id=str(unit.id),
        details={"unit_code": unit.unit_code, "changed": changed},
        principal_type="center_admin",
        unit_code=unit.unit_code,
    )
    return success_response(unit.to_dict(), message="单位已更新")


@router.get("/units/{unit_id}", dependencies=[Depends(require_action("units:read", module="units"))])
async def get_unit_detail(
    unit_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """查看单位详情。"""
    require_center_principal(current_user)

    unit = db.query(Unit).filter(Unit.id == unit_id).first()
    if unit is None:
        raise HTTPException(status_code=404, detail="单位不存在")
    return success_response(unit.to_dict(), message="成功")


@router.get(
    "/units/{unit_id}/grants",
    dependencies=[Depends(require_action("units:read", module="units"))],
)
async def list_unit_grants(
    unit_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """查看某单位的表单授权（按 form_code 升序）。"""
    require_center_principal(current_user)
    _get_unit_or_404(db, unit_id)
    grants = _unit_grants(db, unit_id)
    return success_response(
        {"items": [g.to_dict() for g in grants], "total": len(grants)},
        message="成功",
    )


@router.put(
    "/units/{unit_id}/grants",
    dependencies=[Depends(require_action("units:write", module="units"))],
)
async def set_unit_grants(
    unit_id: int,
    payload: UnitGrantsUpdateRequest,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """批量设置单位表单授权（按 form_code upsert；重复 form_code 拒绝；写审计）。"""
    require_center_principal(current_user)
    _get_unit_or_404(db, unit_id)

    seen = set()
    for item in payload.grants:
        if item.form_code in seen:
            raise HTTPException(status_code=400, detail="授权列表中表单编码重复")
        seen.add(item.form_code)

    existing = {g.form_code: g for g in _unit_grants(db, unit_id)}
    operator_id = getattr(current_user, "id", None)
    for item in payload.grants:
        grant = existing.get(item.form_code)
        if grant is None:
            db.add(
                UnitGrant(
                    unit_id=unit_id,
                    form_code=item.form_code,
                    grant_level=item.grant_level,
                    updated_by=operator_id,
                )
            )
        else:
            grant.grant_level = item.grant_level
            grant.updated_by = operator_id
    safe_commit(db)

    log_audit(
        cast(AuditAction, "unit_grants_set"),
        user_id=operator_id,
        username=getattr(current_user, "username", None),
        resource_type="unit_grant",
        resource_id=str(unit_id),
        details={"unit_id": unit_id, "forms": sorted(seen)},
        principal_type="center_admin",
    )
    grants = _unit_grants(db, unit_id)
    return success_response(
        {"items": [g.to_dict() for g in grants], "total": len(grants)},
        message="单位授权已保存",
    )


@router.get(
    "/units/{unit_id}/keys",
    dependencies=[Depends(require_action("units:read", module="units"))],
)
async def list_unit_keys(
    unit_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """查看某单位的签名密钥（公钥 + 生命周期；不含私钥）。"""
    require_center_principal(current_user)
    _get_unit_or_404(db, unit_id)
    keys = unit_key_service.list_keys(db, unit_id)
    return success_response(
        {"items": [key.to_dict() for key in keys], "total": len(keys)},
        message="成功",
    )


@router.post(
    "/units/{unit_id}/keys/{key_id}/revoke",
    dependencies=[Depends(require_action("units:write", module="units"))],
)
async def revoke_unit_key(
    unit_id: int,
    key_id: str,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """吊销指定密钥（只影响吊销时刻及之后签发的包；历史包仍可验签）。"""
    require_center_principal(current_user)
    _get_unit_or_404(db, unit_id)
    try:
        key = unit_key_service.revoke_key(db, key_id, unit_id=unit_id)
    except UnitKeyError as exc:
        raise _key_http_error(exc) from exc

    log_audit(
        cast(AuditAction, "unit_key_revoke"),
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="unit_package_key",
        resource_id=key.key_id,
        details={"unit_id": unit_id, "key_id": key.key_id, "fingerprint": key.fingerprint},
        principal_type="center_admin",
    )
    return success_response(key.to_dict(), message="密钥已吊销")


# ── P1：上报包接收、校验、提交、撤回（.mrpack v2） ──────────────────────────


@router.get("/packages", dependencies=[Depends(require_action("units:read", module="units"))])
async def list_center_report_packages(
    status: Optional[str] = None,
    unit_code: Optional[str] = None,
    period: Optional[str] = None,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """按状态/单位/周期筛选已接收的单位上报包。"""
    require_center_principal(current_user)
    items = report_package_service.list_packages(
        db, status=status, unit_code=unit_code, period=period
    )
    return success_response(
        {"items": [item.to_dict() for item in items], "total": len(items)}, message="成功"
    )


@router.get(
    "/packages/{package_id}/download",
    dependencies=[Depends(require_action("units:read", module="units"))],
)
async def download_center_report_package(
    package_id: str,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """下载已接收的 .mrpack 原文件（供中心留档/核对）。"""
    require_center_principal(current_user)
    try:
        path, filename = report_package_service.get_package_file_for_download(db, package_id)
    except ReportPackageError as exc:
        raise _report_package_http_error(exc) from exc
    return FileResponse(
        path=str(path), filename=filename, media_type="application/zip"
    )


@router.post("/packages/import", dependencies=[Depends(require_action("units:write", module="units"))])
async def import_report_package(
    file: UploadFile = File(...),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """接收基层 .mrpack：先验签/摘要/授权，再保存为 received（相同包幂等）。"""
    require_center_principal(current_user)
    raw = await read_upload_with_limit(
        file,
        report_package_service.MAX_PACKAGE_BYTES,
        limit_label="上报包",
        error_detail="上报包过大",
    )
    try:
        pkg, already = report_package_service.import_package(
            db, raw, actor_id=getattr(current_user, "id", None)
        )
    except ReportPackageError as exc:
        _audit_report_package_rejected(current_user, "unknown", exc)
        raise _report_package_http_error(exc) from exc
    log_audit(
        AuditAction.REPORT_PACKAGE_IMPORT,
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="report_package",
        resource_id=pkg.package_id,
        details={
            "unit_code": pkg.unit_code,
            "period": pkg.period,
            "seq": pkg.seq,
            "already_imported": already,
        },
        principal_type="center_admin",
        unit_code=pkg.unit_code,
    )
    return success_response(
        {"package": pkg.to_dict(), "already_imported": already},
        message="已存在相同上报包（幂等）" if already else "上报包已接收",
    )


@router.post(
    "/packages/{package_id}/validate",
    dependencies=[Depends(require_action("units:write", module="units"))],
)
async def validate_center_report_package(
    package_id: str,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """再次校验 received 包；通过后状态 validated，失败标记 rejected。"""
    require_center_principal(current_user)
    try:
        pkg = report_package_service.validate_package(
            db, package_id, actor_id=getattr(current_user, "id", None)
        )
    except ReportPackageError as exc:
        if exc.code != report_package_service.CODE_NOT_FOUND:
            _audit_report_package_rejected(current_user, package_id, exc)
        raise _report_package_http_error(exc) from exc
    log_audit(
        AuditAction.REPORT_PACKAGE_VALIDATE,
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="report_package",
        resource_id=pkg.package_id,
        details={"unit_code": pkg.unit_code, "status": pkg.status},
        principal_type="center_admin",
        unit_code=pkg.unit_code,
    )
    return success_response(pkg.to_dict(), message="上报包校验通过")


@router.post(
    "/packages/{package_id}/commit",
    dependencies=[Depends(require_action("units:write", module="units"))],
)
async def commit_center_report_package(
    package_id: str,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """提交 validated 包：新版本替代旧版，迟到旧 seq 只归档，生成幂等回执。"""
    require_center_principal(current_user)
    try:
        pkg = report_package_service.commit_package(
            db, package_id, actor_id=getattr(current_user, "id", None)
        )
    except ReportPackageError as exc:
        raise _report_package_http_error(exc) from exc
    log_audit(
        AuditAction.REPORT_PACKAGE_COMMIT,
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="report_package",
        resource_id=pkg.package_id,
        details={"unit_code": pkg.unit_code, "status": pkg.status, "seq": pkg.seq},
        principal_type="center_admin",
        unit_code=pkg.unit_code,
    )
    message = "上报包已提交" if pkg.status == "committed" else "迟到旧序号上报包已归档"
    return success_response(pkg.to_dict(), message=message)


@router.post(
    "/packages/{package_id}/revoke",
    dependencies=[Depends(require_action("units:write", module="units"))],
)
async def revoke_center_report_package(
    package_id: str,
    confirm: bool = Query(False),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """撤回已提交包；必须 confirm=true，服务会自动恢复上一提交版本。"""
    require_center_principal(current_user)
    if not confirm:
        raise HTTPException(status_code=400, detail="撤回已提交上报包需二次确认（confirm=true）")
    try:
        pkg = report_package_service.revoke_package(
            db, package_id, actor_id=getattr(current_user, "id", None)
        )
    except ReportPackageError as exc:
        raise _report_package_http_error(exc) from exc
    log_audit(
        AuditAction.REPORT_PACKAGE_REVOKE,
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="report_package",
        resource_id=pkg.package_id,
        details={"unit_code": pkg.unit_code, "status": pkg.status, "seq": pkg.seq},
        principal_type="center_admin",
        unit_code=pkg.unit_code,
    )
    return success_response(pkg.to_dict(), message="上报包已撤回并恢复上一版本")


# ── P1：中心回执签名密钥与 .rcpt 回执包（中心签名导出，基层验签导入） ─────────


@router.get("/keys", dependencies=[Depends(require_action("units:read", module="units"))])
async def list_center_keys(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """查看本汇总中心的回执签名密钥（公钥 + 生命周期，不含私钥）。"""
    require_center_principal(current_user)
    center = _resolve_center_unit(db, current_user)
    keys = unit_key_service.list_keys(db, cast(int, center.id))
    return success_response(
        {"items": [key.to_dict() for key in keys], "total": len(keys)}, message="成功"
    )


@router.post("/keys", dependencies=[Depends(require_action("units:write", module="units"))])
async def create_center_key(
    payload: CenterKeyValidDaysRequest,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """生成本汇总中心的回执签名密钥（私钥只落本机密钥文件）。"""
    require_center_principal(current_user)
    center = _resolve_center_unit(db, current_user)
    try:
        key = unit_key_service.generate_key(db, cast(int, center.id), valid_days=payload.valid_days)
    except UnitKeyError as exc:
        raise _key_http_error(exc) from exc
    log_audit(
        cast(AuditAction, "unit_key_generate"),
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="unit_package_key",
        resource_id=str(center.id),
        details={"unit_id": center.id, "key_id": key.key_id, "fingerprint": key.fingerprint},
        principal_type="center_admin",
    )
    return success_response(key.to_dict(), message="中心签名密钥已生成")


@router.post(
    "/keys/rotate", dependencies=[Depends(require_action("units:write", module="units"))]
)
async def rotate_center_key(
    payload: CenterKeyValidDaysRequest,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """轮换本汇总中心签名密钥：旧密钥 retired（仍可验历史回执），生成新启用密钥。"""
    require_center_principal(current_user)
    center = _resolve_center_unit(db, current_user)
    try:
        key = unit_key_service.rotate_key(db, cast(int, center.id), valid_days=payload.valid_days)
    except UnitKeyError as exc:
        raise _key_http_error(exc) from exc
    log_audit(
        cast(AuditAction, "unit_key_rotate"),
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="unit_package_key",
        resource_id=str(center.id),
        details={"unit_id": center.id, "key_id": key.key_id, "fingerprint": key.fingerprint},
        principal_type="center_admin",
    )
    return success_response(key.to_dict(), message="中心签名密钥已轮换")


@router.post(
    "/packages/{package_id}/receipt",
    dependencies=[Depends(require_action("units:write", module="units"))],
)
async def export_center_report_receipt(
    package_id: str,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """为已提交/归档/撤回的报告包签发 .rcpt 回执包（幂等；已有文件复用）。"""
    require_center_principal(current_user)
    center = _resolve_center_unit(db, current_user)
    try:
        receipt = report_package_service.export_receipt_package(
            db, package_id, center_unit_id=cast(int, center.id)
        )
    except ReportPackageError as exc:
        if exc.code != report_package_service.CODE_NOT_FOUND:
            _audit_report_package_rejected(current_user, package_id, exc)
        raise _report_package_http_error(exc) from exc
    log_audit(
        AuditAction.REPORT_RECEIPT_EXPORT,
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="report_receipt",
        resource_id=receipt.package_id,
        details={
            "unit_code": receipt.unit_code,
            "result": receipt.result,
            "receipt_id": receipt.receipt_id,
            "sha256": receipt.receipt_sha256,
            "center_code": receipt.center_code,
            "signer_key_id": receipt.receipt_signer_key_id,
        },
        principal_type="center_admin",
        unit_code=receipt.unit_code,
    )
    return success_response(
        {
            "receipt": receipt.to_dict(),
            "file_name": Path(cast(str, receipt.receipt_file_path)).name,
            "download_url": f"/api/v1/center/packages/{receipt.package_id}/receipt/download",
        },
        message="回执包已签发",
    )


@router.get(
    "/packages/{package_id}/receipt/download",
    dependencies=[Depends(require_action("units:read", module="units"))],
)
async def download_center_report_receipt(
    package_id: str,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """下载中心签发的 .rcpt 回执包原文件。"""
    require_center_principal(current_user)
    try:
        path, filename = report_package_service.get_receipt_file_for_download(db, package_id)
    except ReportPackageError as exc:
        raise _report_package_http_error(exc) from exc
    return FileResponse(
        path=str(path), filename=filename, media_type="application/octet-stream"
    )
