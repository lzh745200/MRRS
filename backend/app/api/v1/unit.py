"""基层单位端（B4）：仅限本单位视图。

- 只认 ``unit_admin`` / ``filler`` 且必须已绑定 ``unit_id``；
- 只能读取自己绑定的单位（不接受外部传入 unit_id，避免越权探测）；
- 汇总中心不能调用本端接口（``require_unit_principal`` 403）；
- 签名密钥（P1）：**生成/轮换只在本机由 ``unit_admin`` 执行** —— 私钥不出本机，
  汇总中心不代持基层私钥（否则中心可伪造基层上报包）；``filler`` 只读。
"""

from typing import Optional, cast

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.v1.deps import require_action
from app.core.compat_boundary import require_unit_principal
from app.core.database import get_db
from app.core.response import success_response
from app.core.security import get_current_user
from app.models.unit import Unit, UnitGrant
from app.services import unit_key_service
from app.services.unit_key_service import CODE_CONFLICT, CODE_NOT_FOUND, UnitKeyError
from app.utils.audit_logger import AuditAction, log_audit

router = APIRouter(prefix="/unit", tags=["基层单位"])


class UnitKeyValidDaysRequest(BaseModel):
    """生成/轮换本单位签名密钥请求体（valid_days 省略 = 不过期）。"""

    valid_days: Optional[int] = Field(None, ge=1, le=3650)


def _key_http_error(exc: UnitKeyError) -> HTTPException:
    """把密钥服务错误码映射为 HTTP 状态（not_found→404, conflict→409, 其余→400）。"""
    status = {CODE_NOT_FOUND: 404, CODE_CONFLICT: 409}.get(exc.code, 400)
    return HTTPException(status_code=status, detail=str(exc))


def _require_unit_admin(current_user) -> int:
    """只有 ``unit_admin`` 能生成/轮换本单位密钥（``filler`` 只读）；返回 unit_id。"""
    principal_type = require_unit_principal(current_user)
    if principal_type != "unit_admin":
        raise HTTPException(status_code=403, detail="仅单位管理员可管理本单位签名密钥")
    return current_user.unit_id


@router.get("/me", dependencies=[Depends(require_action("units:read", module="units"))])
async def get_my_unit(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """返回当前基层账号绑定的单位信息与本单位表单授权。"""
    principal_type = require_unit_principal(current_user)

    unit = db.query(Unit).filter(Unit.id == current_user.unit_id).first()
    if unit is None:
        raise HTTPException(status_code=404, detail="所属单位不存在")
    grants = db.query(UnitGrant).filter(UnitGrant.unit_id == unit.id).all()
    return success_response(
        {
            "unit": unit.to_dict(),
            "principal_type": principal_type,
            "grants": [grant.to_dict() for grant in grants],
        },
        message="成功",
    )


@router.get("/me/keys", dependencies=[Depends(require_action("units:read", module="units"))])
async def list_my_unit_keys(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """查看本单位签名密钥（只读；公钥 + 生命周期，不含私钥）。"""
    require_unit_principal(current_user)
    keys = unit_key_service.list_keys(db, current_user.unit_id)
    return success_response(
        {"items": [key.to_dict() for key in keys], "total": len(keys)},
        message="成功",
    )


@router.post("/me/keys", dependencies=[Depends(require_action("units:write", module="units"))])
async def create_my_unit_key(
    payload: UnitKeyValidDaysRequest,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """生成本单位签名密钥（私钥只落本机密钥文件；已有启用密钥须走轮换）。"""
    unit_id = _require_unit_admin(current_user)
    try:
        key = unit_key_service.generate_key(db, unit_id, valid_days=payload.valid_days)
    except UnitKeyError as exc:
        raise _key_http_error(exc) from exc

    log_audit(
        cast(AuditAction, "unit_key_generate"),
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="unit_package_key",
        resource_id=str(unit_id),
        details={"unit_id": unit_id, "key_id": key.key_id, "fingerprint": key.fingerprint},
        principal_type="unit_admin",
    )
    return success_response(key.to_dict(), message="密钥已生成")


@router.post(
    "/me/keys/rotate", dependencies=[Depends(require_action("units:write", module="units"))]
)
async def rotate_my_unit_key(
    payload: UnitKeyValidDaysRequest,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """轮换本单位签名密钥：旧启用密钥置 retired（仍可验历史包），生成新启用密钥。"""
    unit_id = _require_unit_admin(current_user)
    try:
        key = unit_key_service.rotate_key(db, unit_id, valid_days=payload.valid_days)
    except UnitKeyError as exc:
        raise _key_http_error(exc) from exc

    log_audit(
        cast(AuditAction, "unit_key_rotate"),
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="unit_package_key",
        resource_id=str(unit_id),
        details={"unit_id": unit_id, "key_id": key.key_id, "fingerprint": key.fingerprint},
        principal_type="unit_admin",
    )
    return success_response(key.to_dict(), message="密钥已轮换")
