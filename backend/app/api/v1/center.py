"""汇总中心端（B4）：单位注册与查询（含 P1 单位签名密钥查看/吊销）。

- 仅 ``principal_type == center_admin`` 可访问（旧账号/超管不因角色放行）；
- 新边界只读写 ``units`` 表，不读写旧 ``organizations``；
- 新主体访问 legacy 路由由 ``compat_boundary`` 在鉴权链统一 403；
- 密钥（P1）：中心只能**查看公钥/指纹**与**吊销**；生成/轮换在基层本机（``/unit/me/keys``）
  由 ``unit_admin`` 执行，私钥不出本机 —— 中心不代持基层私钥。
"""

from typing import List, Optional, cast

from fastapi import APIRouter, Depends, HTTPException, Query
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
from app.services import unit_key_service
from app.services.unit_key_service import CODE_CONFLICT, CODE_NOT_FOUND, UnitKeyError
from app.utils.audit_logger import AuditAction, log_audit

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


def _key_http_error(exc: UnitKeyError) -> HTTPException:
    """把密钥服务错误码映射为 HTTP 状态（not_found→404, conflict→409, 其余→400）。"""
    status = {CODE_NOT_FOUND: 404, CODE_CONFLICT: 409}.get(exc.code, 400)
    return HTTPException(status_code=status, detail=str(exc))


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
