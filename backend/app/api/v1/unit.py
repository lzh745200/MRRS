"""基层单位端（B4）：仅限本单位视图。

- 只认 ``unit_admin`` / ``filler`` 且必须已绑定 ``unit_id``；
- 只能读取自己绑定的单位（不接受外部传入 unit_id，避免越权探测）；
- 汇总中心不能调用本端接口（``require_unit_principal`` 403）；
- 签名密钥（P1）：**生成/轮换只在本机由 ``unit_admin`` 执行** —— 私钥不出本机，
  汇总中心不代持基层私钥（否则中心可伪造基层上报包）；``filler`` 只读。
"""

from pathlib import Path
from typing import Any, Dict, List, Optional, cast

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.v1.deps import require_action
from app.core.compat_boundary import require_unit_principal
from app.core.config import settings
from app.core.database import get_db
from app.core.response import success_response
from app.core.security import get_current_user
from app.models.unit import Unit, UnitGrant
from app.services import report_package_service, unit_key_service
from app.services.report_package_service import ReportPackageError
from app.services.unit_key_service import CODE_CONFLICT, CODE_NOT_FOUND, UnitKeyError
from app.utils.audit_logger import AuditAction, log_audit
from app.utils.upload_helper import read_upload_with_limit

router = APIRouter(prefix="/unit", tags=["基层单位"])


class UnitKeyValidDaysRequest(BaseModel):
    """生成/轮换本单位签名密钥请求体（valid_days 省略 = 不过期）。"""

    valid_days: Optional[int] = Field(None, ge=1, le=3650)


class UnitPackageExportRequest(BaseModel):
    """基层导出上报包请求体：周期、序号与各表单记录。"""

    period: str = Field(..., min_length=4, max_length=16)
    seq: int = Field(..., ge=1)
    form_data: Dict[str, List[Dict[str, Any]]]
    base_package_id: Optional[str] = Field(None, min_length=1, max_length=64)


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


def _require_unit_admin(
    current_user, *, detail: str = "仅单位管理员可管理本单位签名密钥"
) -> int:
    """只有 ``unit_admin`` 能执行本单位管理操作（``filler`` 只读）；返回 unit_id。"""
    principal_type = require_unit_principal(current_user)
    if principal_type != "unit_admin":
        raise HTTPException(status_code=403, detail=detail)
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


@router.get("/packages", dependencies=[Depends(require_action("units:read", module="units"))])
async def list_my_unit_packages(
    status: Optional[str] = None,
    period: Optional[str] = None,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """列出本单位上报包（仅本单位，支持按状态/周期过滤）。"""
    require_unit_principal(current_user)
    items = report_package_service.list_packages(
        db, unit_id=current_user.unit_id, status=status, period=period
    )
    return success_response(
        {"items": [item.to_dict() for item in items], "total": len(items)}, message="成功"
    )


@router.post("/packages/export", dependencies=[Depends(require_action("units:write", module="units"))])
async def export_my_unit_package(
    payload: UnitPackageExportRequest,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """导出本单位 .mrpack（仅 unit_admin；用本单位 active 私钥签名）。"""
    unit_id = _require_unit_admin(current_user, detail="仅单位管理员可导出本单位上报包")
    try:
        pkg = report_package_service.export_unit_package(
            db,
            unit_id=unit_id,
            period=payload.period,
            seq=payload.seq,
            form_data=payload.form_data,
            base_package_id=payload.base_package_id,
            app_version=settings.PROJECT_VERSION,
        )
    except ReportPackageError as exc:
        raise _report_package_http_error(exc) from exc
    log_audit(
        AuditAction.REPORT_PACKAGE_EXPORT,
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="report_package",
        resource_id=pkg.package_id,
        details={
            "unit_id": unit_id,
            "period": pkg.period,
            "seq": pkg.seq,
            "sha256": pkg.sha256,
        },
        principal_type="unit_admin",
        unit_code=pkg.unit_code,
    )
    return success_response(
        {
            "package": pkg.to_dict(),
            "file_name": Path(cast(str, pkg.file_path)).name,
            "download_url": f"/api/v1/unit/packages/{pkg.package_id}/download",
        },
        message="上报包已导出",
    )


@router.get(
    "/packages/{package_id}/download",
    dependencies=[Depends(require_action("units:read", module="units"))],
)
async def download_my_unit_package(
    package_id: str,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """下载本单位上报包 .mrpack 原文件（仅本单位；供拷贝介质下发到中心）。"""
    require_unit_principal(current_user)
    try:
        path, filename = report_package_service.get_package_file_for_download(
            db, package_id, unit_id=current_user.unit_id
        )
    except ReportPackageError as exc:
        raise _report_package_http_error(exc) from exc
    return FileResponse(
        path=str(path), filename=filename, media_type="application/zip"
    )


@router.get("/receipts", dependencies=[Depends(require_action("units:read", module="units"))])
async def list_my_unit_receipts(
    package_id: Optional[str] = None,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """列出本单位已收到的回执（支持按 package_id 过滤）。"""
    require_unit_principal(current_user)
    items = report_package_service.list_receipts(
        db, unit_id=current_user.unit_id, package_id=package_id
    )
    return success_response(
        {"items": [item.to_dict() for item in items], "total": len(items)}, message="成功"
    )


@router.post(
    "/packages/import-receipt",
    dependencies=[Depends(require_action("units:write", module="units"))],
)
async def import_my_unit_receipt(
    file: UploadFile = File(...),
    trust_center_key: bool = False,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """导入中心签发的 .rcpt 回执包：验签、核对本单位上报包并确认（幂等）。

    首次见到某中心签名公钥时必须显式传 ``trust_center_key=true``（先带外核对指纹）；
    未传则返回 409 与指纹信息，不会自动信任。
    """
    unit_id = _require_unit_admin(current_user, detail="仅单位管理员可导入本单位回执")
    raw = await read_upload_with_limit(
        file,
        report_package_service.MAX_RECEIPT_BYTES,
        limit_label="回执包",
        error_detail="回执包过大",
    )
    try:
        receipt, already, trusted_new = report_package_service.import_receipt_package(
            db,
            raw,
            unit_id=unit_id,
            actor_id=getattr(current_user, "id", None),
            trust_center_key=trust_center_key,
        )
    except ReportPackageError as exc:
        log_audit(
            AuditAction.REPORT_RECEIPT_REJECTED,
            user_id=getattr(current_user, "id", None),
            username=getattr(current_user, "username", None),
            resource_type="report_receipt",
            resource_id="unknown",
            details={"code": exc.code, "reason": str(exc)},
            principal_type="unit_admin",
            unit_code=getattr(current_user, "unit_code", None),
        )
        raise _report_package_http_error(exc) from exc
    if trusted_new:
        log_audit(
            AuditAction.CENTER_KEY_TRUSTED,
            user_id=getattr(current_user, "id", None),
            username=getattr(current_user, "username", None),
            resource_type="center_key",
            resource_id=receipt.receipt_signer_key_id,
            details={
                "center_code": receipt.center_code,
                "fingerprint": receipt.receipt_signer_fingerprint,
            },
            principal_type="unit_admin",
            unit_code=receipt.unit_code,
        )
    log_audit(
        AuditAction.REPORT_RECEIPT_ACK,
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="report_receipt",
        resource_id=receipt.package_id,
        details={
            "unit_id": unit_id,
            "result": receipt.result,
            "already_imported": already,
            "trusted_new_key": trusted_new,
        },
        principal_type="unit_admin",
        unit_code=receipt.unit_code,
    )
    return success_response(
        {
            "receipt": receipt.to_dict(),
            "already_imported": already,
            "trusted_new_key": trusted_new,
        },
        message="回执已导入并确认",
    )
