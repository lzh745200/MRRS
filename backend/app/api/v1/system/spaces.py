"""数据空间控制面路由（v1.19.12）：恢复为新空间 / 预授权 / 复核 / enter。

所有写路由均委托 space_restore_service，由该服务在同一业务事务中调用
write_control_audit，并通过 AuditLogger 写入常规审计；路由层不重复记审计。
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional, Union

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from pydantic import BaseModel

from app.api.v1.deps import require_action, verify_confirm_password_value
from app.core.response import ok_list, success_response
from app.core.security import get_current_user
from app.core.space_context import get_current_space_id
from app.services import space_restore_service as restore_service
from app.services.space_restore_service import SpaceRestoreError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/spaces", tags=["数据空间"])

READ_PERMISSION = "system:read"
WRITE_PERMISSION = "system:write"
SYSTEM_MODULE = "system"
UPLOAD_CHUNK_SIZE = 1024 * 1024
MAX_RESTORE_UPLOAD_BYTES = 10 * 1024 * 1024 * 1024  # 10GB，沿用旧备份上传上限
UPLOAD_TOO_LARGE_DETAIL = "备份包超过大小限制（10GB）"


class RestoreRequest(BaseModel):
    """从当前空间既有备份创建恢复作业的请求体。"""

    display_name: Optional[str] = None
    backup_filename: str
    grant_id: Optional[Union[str, int]] = None
    password: Optional[str] = None
    note: Optional[str] = None


class RestorePrecheckRequest(BaseModel):
    """恢复前只读预检请求：只带备份文件名与可选预授权号，**不接收口令/密钥**。"""

    backup_filename: str
    grant_id: Optional[Union[str, int]] = None


class RestoreAuthorizationCreateRequest(BaseModel):
    grantee_user_id: Optional[int] = None
    grantee_username: Optional[str] = None
    expires_at: datetime
    note: Optional[str] = None


class ReviewDecisionRequest(BaseModel):
    decision: str
    note: Optional[str] = None


def _http_error(exc: SpaceRestoreError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.message)


def _client_ip(request: Request) -> Optional[str]:
    client = getattr(request, "client", None)
    host = getattr(client, "host", None)
    return str(host) if host else None


def _confirm_password(request: Request, current_user: Any) -> None:
    value = request.headers.get("X-Confirm-Password", "") or ""
    verify_confirm_password_value(request, value, current_user)


def _job_payload(job: dict[str, Any]) -> dict[str, Any]:
    payload = dict(job)
    payload.setdefault("job_id", job.get("id"))
    return payload


def _temp_upload_dir() -> Path:
    from app.core.config import settings

    return Path(settings.SPACES_DIR).expanduser().resolve() / ".staging" / "uploads"


def _remove_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:  # pragma: no cover - 清理失败只记录
        logger.warning("清理恢复上传临时文件失败", exc_info=True)


async def _stream_upload_to_temp(
    upload: UploadFile, dest: Path, max_bytes: int
) -> int:
    """分块流式写盘并累计校验大小（不先把整个备份读进内存）。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    try:
        with dest.open("wb") as handle:
            while True:
                chunk = await upload.read(UPLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=restore_service.ERROR_MESSAGES["BACKUP_TOO_LARGE"]
                        if max_bytes == restore_service.MAX_UPLOAD_BYTES
                        else UPLOAD_TOO_LARGE_DETAIL,
                    )
                handle.write(chunk)
    except Exception:
        _remove_quietly(dest)
        raise
    if total == 0:
        _remove_quietly(dest)
        raise HTTPException(
            status_code=400,
            detail=restore_service.ERROR_MESSAGES["BACKUP_ZIP_INVALID"],
        )
    return total


# ---------------------------------------------------------------------------
# 恢复为新空间：受理（静态路径必须早于 /{space_id} 动态段）
# ---------------------------------------------------------------------------


@router.post("/restore", status_code=202)
async def restore_from_backup(
    payload: RestoreRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
    _perm=Depends(require_action(WRITE_PERMISSION, module=SYSTEM_MODULE)),
):
    """从默认空间备份目录里的既有备份创建恢复作业（异步执行）。"""
    space_id = get_current_space_id()
    try:
        restore_service.precheck_restore_request(
            current_user, grant_id=payload.grant_id, actor_space_id=space_id
        )
    except SpaceRestoreError as exc:
        raise _http_error(exc) from None
    _confirm_password(request, current_user)
    try:
        job = restore_service.create_restore_job(
            current_user,
            display_name=payload.display_name,
            backup_filename=payload.backup_filename,
            grant_id=payload.grant_id,
            ip_address=_client_ip(request),
            actor_space_id=space_id,
            password=payload.password,
        )
    except SpaceRestoreError as exc:
        raise _http_error(exc) from None
    background_tasks.add_task(
        restore_service.run_restore_job, job["id"], password=payload.password
    )
    return success_response(_job_payload(job), message="恢复任务已受理")


@router.post("/restore/precheck")
async def precheck_restore_endpoint(
    payload: RestorePrecheckRequest,
    request: Request,
    current_user=Depends(get_current_user),
    _perm=Depends(require_action(READ_PERMISSION, module=SYSTEM_MODULE)),
):
    """恢复前只读预检：只回布尔提示，不接收/不记录口令与密钥，不改任何状态。"""
    try:
        result = restore_service.precheck_backup_file(
            current_user,
            payload.backup_filename,
            grant_id=payload.grant_id,
            actor_space_id=get_current_space_id(),
        )
    except SpaceRestoreError as exc:
        raise _http_error(exc) from None
    return success_response(result, message="预检完成")


@router.post("/restore/upload", status_code=202)
async def restore_from_upload(
    request: Request,
    background_tasks: BackgroundTasks,
    backup_file: UploadFile = File(...),
    display_name: Optional[str] = Form(None),
    grant_id: Optional[str] = Form(None),
    password: Optional[str] = Form(None),
    note: Optional[str] = Form(None),
    current_user=Depends(get_current_user),
    _perm=Depends(require_action(WRITE_PERMISSION, module=SYSTEM_MODULE)),
):
    """上传备份 ZIP 并创建恢复为新空间的异步作业。"""
    space_id = get_current_space_id()
    try:
        restore_service.precheck_restore_request(
            current_user, grant_id=grant_id, actor_space_id=space_id
        )
    except SpaceRestoreError as exc:
        raise _http_error(exc) from None
    _confirm_password(request, current_user)
    try:
        filename = restore_service.validate_backup_filename(backup_file.filename or "")
    except SpaceRestoreError as exc:
        raise _http_error(exc) from None

    temp_path = _temp_upload_dir() / f"{uuid.uuid4().hex}.zip"
    try:
        await _stream_upload_to_temp(
            backup_file, temp_path, MAX_RESTORE_UPLOAD_BYTES
        )
        job = restore_service.register_uploaded_job(
            current_user,
            display_name=display_name,
            backup_filename=filename,
            grant_id=grant_id,
            ip_address=_client_ip(request),
            actor_space_id=space_id,
            password=password,
            upload_path=str(temp_path),
        )
    except SpaceRestoreError as exc:
        _remove_quietly(temp_path)
        raise _http_error(exc) from None
    except HTTPException:
        _remove_quietly(temp_path)
        raise
    except Exception:
        _remove_quietly(temp_path)
        logger.exception("上传备份创建恢复作业失败")
        raise HTTPException(status_code=500, detail="恢复任务受理失败，请稍后重试") from None

    background_tasks.add_task(
        restore_service.run_restore_job,
        job["id"],
        password=password,
        upload_path=str(temp_path),
    )
    background_tasks.add_task(_remove_quietly, temp_path)
    return success_response(_job_payload(job), message="恢复任务已受理")


@router.get("/restore-jobs")
async def list_restore_jobs_endpoint(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    current_user=Depends(get_current_user),
    _perm=Depends(require_action(READ_PERMISSION, module=SYSTEM_MODULE)),
):
    try:
        items, total = restore_service.list_restore_jobs(
            current_user,
            page=page,
            page_size=page_size,
            actor_space_id=get_current_space_id(),
        )
    except SpaceRestoreError as exc:
        raise _http_error(exc) from None
    return ok_list(
        [_job_payload(item) for item in items], total, page=page, page_size=page_size
    )


@router.get("/restore-jobs/{job_id}")
async def get_restore_job_endpoint(
    job_id: str,
    request: Request,
    current_user=Depends(get_current_user),
    _perm=Depends(require_action(READ_PERMISSION, module=SYSTEM_MODULE)),
):
    try:
        job = restore_service.get_restore_job(
            current_user, job_id, actor_space_id=get_current_space_id()
        )
    except SpaceRestoreError as exc:
        raise _http_error(exc) from None
    return success_response(_job_payload(job))


# ---------------------------------------------------------------------------
# 预授权
# ---------------------------------------------------------------------------


@router.get("/restore-authorizations")
async def list_restore_authorizations_endpoint(
    request: Request,
    current_user=Depends(get_current_user),
    _perm=Depends(require_action(READ_PERMISSION, module=SYSTEM_MODULE)),
):
    try:
        rows = restore_service.list_restore_authorizations(current_user)
    except SpaceRestoreError as exc:
        raise _http_error(exc) from None
    return ok_list(rows, len(rows), page=1, page_size=max(len(rows), 1))


@router.post("/restore-authorizations")
async def create_restore_authorization_endpoint(
    payload: RestoreAuthorizationCreateRequest,
    request: Request,
    current_user=Depends(get_current_user),
    _perm=Depends(require_action(WRITE_PERMISSION, module=SYSTEM_MODULE)),
):
    try:
        auth = restore_service.create_restore_authorization(
            current_user,
            grantee_user_id=payload.grantee_user_id,
            grantee_username=payload.grantee_username,
            expires_at=payload.expires_at,
            ip_address=_client_ip(request),
        )
    except SpaceRestoreError as exc:
        raise _http_error(exc) from None
    return success_response(auth, message="恢复预授权已创建")


@router.delete("/restore-authorizations/{auth_id}")
async def revoke_restore_authorization_endpoint(
    auth_id: str,
    request: Request,
    current_user=Depends(get_current_user),
    _perm=Depends(require_action(WRITE_PERMISSION, module=SYSTEM_MODULE)),
):
    try:
        auth = restore_service.revoke_restore_authorization(
            current_user, auth_id, ip_address=_client_ip(request)
        )
    except SpaceRestoreError as exc:
        raise _http_error(exc) from None
    return success_response(auth, message="恢复预授权已撤销")


# ---------------------------------------------------------------------------
# 空间列表 / enter / 恢复超管复核
# ---------------------------------------------------------------------------


@router.get("")
async def list_spaces_endpoint(
    request: Request,
    current_user=Depends(get_current_user),
    _perm=Depends(require_action(READ_PERMISSION, module=SYSTEM_MODULE)),
):
    try:
        rows = restore_service.list_spaces_view(current_user)
    except SpaceRestoreError as exc:
        raise _http_error(exc) from None
    return success_response(rows)


@router.post("/leave")
async def leave_space_endpoint(
    request: Request,
    response: Response,
    current_user=Depends(get_current_user),
    _perm=Depends(require_action(READ_PERMISSION, module=SYSTEM_MODULE)),
):
    """从影子/目标空间返回默认空间：重签默认令牌并清除空间 cookie。"""
    try:
        result = restore_service.leave_space(
            current_user,
            actor_space_id=get_current_space_id(),
            ip_address=_client_ip(request),
        )
    except SpaceRestoreError as exc:
        raise _http_error(exc) from None
    from app.core.space_cookie import clear_space_cookie

    clear_space_cookie(response)
    return success_response(result, message="已返回默认数据空间")


@router.post("/{space_id}/enter")
async def enter_space_endpoint(
    space_id: str,
    request: Request,
    response: Response,
    current_user=Depends(get_current_user),
    _perm=Depends(require_action(READ_PERMISSION, module=SYSTEM_MODULE)),
):
    try:
        result = restore_service.enter_space(
            current_user, space_id, ip_address=_client_ip(request)
        )
    except SpaceRestoreError as exc:
        raise _http_error(exc) from None
    from app.core.space_cookie import set_space_cookie

    set_space_cookie(response, space_id)
    return success_response(result, message="已进入数据空间")


@router.get("/{space_id}/reviews")
async def list_space_reviews_endpoint(
    space_id: str,
    request: Request,
    current_user=Depends(get_current_user),
    _perm=Depends(require_action(READ_PERMISSION, module=SYSTEM_MODULE)),
):
    try:
        rows = restore_service.list_space_reviews(current_user, space_id)
    except SpaceRestoreError as exc:
        raise _http_error(exc) from None
    return ok_list(rows, len(rows), page=1, page_size=max(len(rows), 1))


@router.post("/{space_id}/reviews/{user_id}")
async def review_restored_space_user(
    space_id: str,
    user_id: int,
    payload: ReviewDecisionRequest,
    request: Request,
    current_user=Depends(get_current_user),
    _perm=Depends(require_action(WRITE_PERMISSION, module=SYSTEM_MODULE)),
):
    try:
        review = restore_service.review_restored_superadmin(
            current_user,
            space_id,
            user_id,
            payload.decision,
            note=payload.note,
            ip_address=_client_ip(request),
        )
    except SpaceRestoreError as exc:
        raise _http_error(exc) from None
    return success_response(review, message="复核决定已保存")
