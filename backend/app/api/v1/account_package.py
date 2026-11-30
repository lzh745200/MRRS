"""账号开通包 API（P1-b）。

- 导出/下载/撤销：super_admin；
- 预览/确认：出厂首装允许本机匿名，已初始化机器要求管理员 + X-Confirm-Password；
- 所有响应统一 ``success_response``，错误映射为稳定 AP_* 码。
"""

from __future__ import annotations

import uuid
from typing import Any, Optional

from fastapi import APIRouter, Depends, File, Form, Header, Query, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.v1.permission_package import _client_is_loopback, _optional_current_user
from app.core import account_package_keys
from app.core.account_package import MAX_PACKAGE_BYTES, AccountPackageError
from app.core.account_package_authz import get_authorization_catalog
from app.core.config import settings
from app.core.database import get_db
from app.core.permission_utils import is_superuser, require_admin, require_superuser
from app.core.security import get_current_user
from app.core.response import success_response
from app.models.organization import Organization
from app.models.user import User
from app.services.account_package_service import (
    AccountPackageBusinessError,
    AccountPackageService,
)
from app.services.first_run_service import is_pristine_first_run
from app.services.machine_code_service import MachineCodeService
from app.utils.audit_logger import AuditAction, AuditLogger

router = APIRouter(prefix="/account-packages", tags=["账号开通包"])


def _require_admin(current_user: User = Depends(get_current_user)) -> User:
    require_admin(current_user)
    return current_user


def _require_superuser(current_user: User = Depends(get_current_user)) -> User:
    require_superuser(current_user)
    return current_user


class ExportAccountPackageRequest(BaseModel):
    organization_code: str = Field(..., min_length=6, max_length=6)
    organization_name: str = Field("", max_length=100)
    parent_code: str = Field("", max_length=6)
    admin_username: str = Field("", max_length=20)
    admin_full_name: str = Field("", max_length=50)
    accounts: list[dict[str, Any]] = Field(default_factory=list)
    target_machine_code: str = Field(..., min_length=8, max_length=64)
    package_password: str = Field(..., min_length=12, max_length=128)
    grants: dict[str, str] = Field(default_factory=dict)
    valid_days: int = Field(
        7,
        ge=0,
        le=30,
        description="有效期天数（1-30）；0 表示长期有效，不设过期时间",
    )


class RevokeAccountPackageRequest(BaseModel):
    reason: str = Field("", max_length=500)


class TrustSigningKeyRequest(BaseModel):
    public_key: str = Field(..., min_length=64, max_length=128)


def _fail(exc: Exception) -> AccountPackageBusinessError:
    if isinstance(exc, AccountPackageBusinessError):
        return exc
    if isinstance(exc, AccountPackageError):
        code = getattr(exc, "code", "AP_BAD_PACKAGE")
        status = 403 if "SIGNATURE" in code or "UNSIGNED" in code else 400
        return AccountPackageBusinessError(str(exc), code=code, status=status)
    return AccountPackageBusinessError("账号包处理失败", code="AP_ROLLBACK", status=500)


def _assert_import_principal(
    request: Request,
    current_user: Optional[User],
    db: Session,
    confirm_password: str,
    *,
    require_confirm: bool,
):
    if current_user is not None:
        require_admin(current_user)
        if require_confirm:
            from app.api.v1.deps import verify_confirm_password_value

            verify_confirm_password_value(request, confirm_password, current_user)
        return
    if not _client_is_loopback(request):
        _raise_http_error(
            AccountPackageBusinessError("仅允许本机导入账号包", code="AP_PREREQUISITE", status=403)
        )
    # 真·空库（一个用户都没有）直接放行；仅出厂种子账号未使用时复用共享判定。
    if db.query(User.id).first() is not None and not is_pristine_first_run(db):
        _raise_http_error(
            AccountPackageBusinessError(
                "系统已初始化，请登录管理员账号后导入", code="AP_PREREQUISITE", status=403
            )
        )


@router.post("/export")
def export_account_package(
    body: ExportAccountPackageRequest,
    current_user: User = Depends(_require_superuser),
    db: Session = Depends(get_db),
):
    service = AccountPackageService(db)
    package_id = str(uuid.uuid4())
    subject = service.attempt_subject("export", getattr(current_user, "id", None))
    try:
        service.check_attempt_allowed(subject)
    except AccountPackageBusinessError as exc:
        _raise_http_error(exc)
    try:
        result = service.export_package(
            package_id=package_id,
            organization_code=body.organization_code,
            organization_name=body.organization_name,
            parent_code=body.parent_code,
            admin_username=body.admin_username,
            admin_full_name=body.admin_full_name,
            target_machine_code=body.target_machine_code,
            grants=body.grants,
            password=body.package_password,
            issued_by=current_user,
            valid_days=body.valid_days,
            accounts=body.accounts or None,
        )
    except (AccountPackageBusinessError, AccountPackageError) as exc:  # 统一映射稳定错误码
        err = _fail(exc)
        service.record_attempt_failure(subject, err.code)
        _raise_http_error(err)
    service.record_attempt_success(subject)
    AuditLogger.log(
        action=AuditAction.ACCOUNT_PACKAGE_EXPORT,
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="account_package",
        resource_id=package_id,
        details={
            "target_org": body.organization_code,
            "target_machine_code": body.target_machine_code,
            "account_count": len(result.get("accounts") or []),
            "signer_fingerprint": result.get("signer_fingerprint", ""),
            **(result.get("authorization") or {}),
        },
    )
    return success_response(data=result)


@router.get("/{package_id}/download")
def download_account_package(
    package_id: str,
    _current_user: User = Depends(_require_superuser),
):
    try:
        path = AccountPackageService.package_path(package_id)
    except AccountPackageBusinessError as exc:
        _raise_http_error(exc)
    if not path.exists():
        _raise_http_error(AccountPackageBusinessError("账号包文件不存在", code="AP_NOT_FOUND", status=404))
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=f"account-package-{package_id}.apkg",
    )


@router.get("")
def list_account_packages(
    limit: int = Query(50, ge=1, le=200),
    current_user: User = Depends(_require_admin),
    db: Session = Depends(get_db),
):
    issuer_org = None
    if not is_superuser(current_user):
        org = db.query(Organization).filter(
            Organization.id == getattr(current_user, "organization_id", None)
        ).first()
        issuer_org = getattr(org, "code", None) or "__none__"
    rows = AccountPackageService(db).list_exports(issuer_org, limit=limit)
    return success_response(data={"items": [row.to_dict(camel_case=False) for row in rows], "total": len(rows)})


@router.get("/receipts")
def list_account_package_receipts(
    limit: int = Query(200, ge=1, le=500),
    offset: int = Query(0, ge=0),
    _current_user: User = Depends(_require_admin),
    db: Session = Depends(get_db),
):
    service = AccountPackageService(db)
    rows = service.list_receipts(limit=limit, offset=offset)
    return success_response(data={
        "items": [row.to_dict(camel_case=False) for row in rows],
        "total": service.count_receipts(),
        "limit": limit,
        "offset": offset,
    })


@router.get("/authorization-catalog")
def account_package_authorization_catalog(
    _current_user: User = Depends(_require_admin),
):
    """页面/模块授权目录；超管用它勾选，普通管理员只读查看。"""
    return success_response(data=get_authorization_catalog())


@router.get("/can-issue")
def account_package_can_issue(
    current_user: User = Depends(_require_admin),
):
    """当前账号能否签发：页面据此显示原因，而不是等提交后 403。"""
    enabled = bool(settings.ACCOUNT_PACKAGE_ENABLED)
    superuser = is_superuser(current_user)
    key_info = {
        "public_key": "",
        "fingerprint": "",
        "source": "none",
        "ready": False,
    }
    key_error = False
    if enabled and superuser:
        try:
            key_info = account_package_keys.signing_key_info(create=True)
        except account_package_keys.AccountPackageKeyError:
            key_error = True
    signing = bool(key_info.get("ready"))
    if not enabled:
        reason, code = "账号开通包功能未启用", "AP_DISABLED"
    elif not superuser:
        reason, code = "仅超级管理员可签发账号包", "AP_FORBIDDEN"
    elif not signing:
        reason, code = (
            "本机签发密钥不可用，请检查数据目录写入权限" if key_error else "本机签发密钥不可用",
            "AP_SIGNING_MISSING",
        )
    else:
        reason, code = "", None
    return success_response(
        data={
            "can_issue": enabled and signing and superuser,
            "enabled": enabled,
            "signing_key_configured": signing,
            "is_superuser": superuser,
            "reason": reason,
            "reason_code": code,
            "signing_public_key": key_info.get("public_key", ""),
            "signing_fingerprint": key_info.get("fingerprint", ""),
            "signing_key_source": key_info.get("source", "none"),
        }
    )


@router.get("/signing-keys")
def account_package_signing_keys(
    _current_user: User = Depends(_require_admin),
):
    """本机签发密钥与已信任的签发机公钥（供页面展示/复制/核对）。"""
    info = account_package_keys.signing_key_info(create=False)
    return success_response(
        data={
            **info,
            "trusted_keys": account_package_keys.trusted_key_info(),
        }
    )


@router.post("/signing-keys/trusted")
def trust_account_package_key(
    body: TrustSigningKeyRequest,
    current_user: User = Depends(_require_superuser),
):
    """手动信任一个签发机公钥（供有公钥、但尚未导入该机包的场景）。"""
    try:
        fingerprint = account_package_keys.add_trusted_public_key(body.public_key)
    except account_package_keys.AccountPackageKeyError as exc:
        _raise_http_error(AccountPackageBusinessError(str(exc), code="AP_INVALID_PUBLIC_KEY"))
    AuditLogger.log(
        action=AuditAction.ACCOUNT_PACKAGE_TRUST_KEY,
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="account_package",
        resource_id=fingerprint,
        details={"fingerprint": fingerprint},
    )
    return success_response(
        data={
            "fingerprint": fingerprint,
            "trusted_keys": account_package_keys.trusted_key_info(),
        }
    )


@router.delete("/signing-keys/trusted/{fingerprint}")
def untrust_account_package_key(
    fingerprint: str,
    current_user: User = Depends(_require_superuser),
):
    removed = account_package_keys.remove_trusted_public_key(fingerprint)
    if not removed:
        _raise_http_error(AccountPackageBusinessError("未找到该指纹的信任公钥", code="AP_NOT_FOUND", status=404))
    AuditLogger.log(
        action=AuditAction.ACCOUNT_PACKAGE_UNTRUST_KEY,
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="account_package",
        resource_id=fingerprint,
        details={"fingerprint": fingerprint},
    )
    return success_response(
        data={"removed": True, "trusted_keys": account_package_keys.trusted_key_info()}
    )


@router.post("/{package_id}/revoke")
def revoke_account_package(
    package_id: str,
    body: RevokeAccountPackageRequest,
    current_user: User = Depends(_require_superuser),
    db: Session = Depends(get_db),
):
    try:
        row = AccountPackageService(db).revoke(package_id, body.reason)
    except (AccountPackageBusinessError, AccountPackageError) as exc:
        _raise_http_error(_fail(exc))
    AuditLogger.log(
        action=AuditAction.ACCOUNT_PACKAGE_REVOKE,
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="account_package",
        resource_id=package_id,
        details={"reason": body.reason[:200]},
    )
    return success_response(data=row.to_dict())


@router.post("/preview")
async def preview_account_package(
    request: Request,
    file: UploadFile = File(...),
    password: str = Form(...),
    current_user: Optional[User] = Depends(_optional_current_user),
    db: Session = Depends(get_db),
):
    _assert_import_principal(request, current_user, db, "", require_confirm=False)
    raw = await file.read(MAX_PACKAGE_BYTES + 1)
    if len(raw) > MAX_PACKAGE_BYTES:
        _raise_http_error(AccountPackageBusinessError("账号包超过大小上限", code="AP_FILE_TOO_LARGE", status=413))
    service = AccountPackageService(db)
    machine_code = MachineCodeService().get_machine_code()
    subject = service.attempt_subject("import", machine_code)
    try:
        service.check_attempt_allowed(subject)
    except AccountPackageBusinessError as exc:
        _raise_http_error(exc)
    try:
        data = service.preview(raw, password=password, machine_code=machine_code)
    except (AccountPackageBusinessError, AccountPackageError) as exc:
        err = _fail(exc)
        service.record_attempt_failure(subject, err.code)
        _raise_http_error(err)
    service.record_attempt_success(subject)
    return success_response(data=data)


@router.post("/confirm")
async def confirm_account_package(
    request: Request,
    file: UploadFile = File(...),
    password: str = Form(...),
    confirmed_fingerprint: str = Form(""),
    current_user: Optional[User] = Depends(_optional_current_user),
    confirm_password: str = Header("", alias="X-Confirm-Password"),
    db: Session = Depends(get_db),
):
    _assert_import_principal(request, current_user, db, confirm_password, require_confirm=True)
    raw = await file.read(MAX_PACKAGE_BYTES + 1)
    if len(raw) > MAX_PACKAGE_BYTES:
        _raise_http_error(AccountPackageBusinessError("账号包超过大小上限", code="AP_FILE_TOO_LARGE", status=413))
    service = AccountPackageService(db)
    machine_code = MachineCodeService().get_machine_code()
    subject = service.attempt_subject("import", machine_code)
    try:
        service.check_attempt_allowed(subject)
    except AccountPackageBusinessError as exc:
        _raise_http_error(exc)
    try:
        # 导入只创建包内账号：不再改动本机超级管理员密码（2026-11-29 规则调整）。
        data = service.confirm(
            raw,
            password=password,
            machine_code=machine_code,
            confirmed_fingerprint=confirmed_fingerprint or None,
        )
    except (AccountPackageBusinessError, AccountPackageError) as exc:
        err = _fail(exc)
        service.record_attempt_failure(subject, err.code)
        AuditLogger.log_safely(
            action=AuditAction.ACCOUNT_PACKAGE_IMPORT_FAILED,
            user_id=getattr(current_user, "id", None),
            username=getattr(current_user, "username", None),
            resource_type="account_package",
            details={"error_code": err.code},
        )
        _raise_http_error(err)
    service.record_attempt_success(subject)
    AuditLogger.log(
        action=AuditAction.ACCOUNT_PACKAGE_CONFIRM,
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="account_package",
        resource_id=data["package_id"],
        details={
            "usernames": [u["username"] for u in data.get("users", [])],
            "account_count": len(data.get("users") or []),
            "target_machine_code": machine_code,
            "signer_fingerprint": data.get("signer_fingerprint", ""),
            "signer_trusted": bool(data.get("signer_trusted")),
            **(data.get("authorization") or {}),
        },
    )
    return success_response(data=data)


def _raise_http_error(exc: AccountPackageBusinessError) -> None:
    from fastapi import HTTPException

    raise HTTPException(status_code=exc.status, detail={"code": exc.code, "message": exc.public_message})
