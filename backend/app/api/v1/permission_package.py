"""
权限配置包 API 路由

提供权限配置包的导出/导入功能，用于离线多机协作场景下的权限同步。
"""

# security-audit: exempt data_scope — 按 username 解码导入者身份（管理员 / 离线本机导入），属身份解码而非组织数据枚举

import logging
import os
from pathlib import Path
from typing import Optional, cast

from fastapi import APIRouter, Form, Depends, File, Header, HTTPException, Request, UploadFile, Body
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy.orm import Session

from app.core.database import get_db, SessionLocal
from app.services.package_import_guard import (
    assert_not_duplicate,
    record_import,
)
from app.core.security import get_current_user
from app.core.permission_utils import is_admin, is_superuser
from app.models.user import User
from app.schemas.permission_package import (
    PermissionPackageConfirmRequest,
    PermissionPackageConfirmResult,
    PermissionPackageExportRequest,
    PermissionPackageExportResult,
    PermissionPackageImportResult,
)
from app.services.permission_package_service import PermissionPackageService
from app.services.work_log_service import write_work_log

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/permission-packages", tags=["权限配置包"])

_LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")

# M2：上传分块大小与防御性上限（对齐 AGENTS.md Backup Upload-Restore 约定）
_PACKAGE_CHUNK_SIZE = 8 * 1024 * 1024           # 8MB
_MAX_PACKAGE_UPLOAD_BYTES = 512 * 1024 * 1024   # 512MB


def _safe_unlink(path: str) -> None:
    """尽力删除文件，忽略不存在/权限错误（用于所有拒绝路径的零磁盘残留清理）。"""
    try:
        if path and os.path.exists(path):
            os.unlink(path)
    except OSError:
        pass


async def _stream_package_to_disk(file: UploadFile, file_path: str) -> None:
    """8MB 分块流式落盘权限包；任何异常都先清理残留再原样抛出。

    M2：旧写法 ``f.write(await file.read())`` 将整包一次读入内存，超大包会
    耗尽内存。超上限抛 413；落盘失败/超限均保证零磁盘残留。
    """
    total = 0
    try:
        with open(file_path, "wb") as f:
            while True:
                chunk = await file.read(_PACKAGE_CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_PACKAGE_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="权限包超过大小限制（512MB）")
                f.write(chunk)
    except BaseException:
        _safe_unlink(file_path)
        raise


def _resolve_local_machine_code() -> str:
    """取本机机器码用于权限包绑定校验；任何失败降级为空串（不阻断预览）。"""
    try:
        from app.services.machine_code_service import MachineCodeService

        session = SessionLocal()
        try:
            return MachineCodeService(session).get_machine_code() or ""
        finally:
            session.close()
    except Exception as exc:  # noqa: BLE001 - 兜底但必须留痕
        logger.warning('_resolve_local_machine_code 兜底失败（已降级）: %s', exc, exc_info=True)
        return ""


def _client_is_loopback(request: Optional[Request]) -> bool:
    """判断请求是否来自本机回环地址（基于 TCP 对端地址，不信任可伪造头）。"""
    client = getattr(request, "client", None)
    host = getattr(client, "host", None) if client else None
    return host in _LOOPBACK_HOSTS


def _resolve_package_upload_path(file_name: str) -> str:
    """净化权限包文件名并解析到上传目录内（路径遍历防护）。

    供 /import 与 /confirm 复用：basename 等价校验 + 反斜杠拒绝 +
    realpath 越界校验。与 download 端点的防护策略保持一致。
    """
    if (
        not file_name
        or "\\" in file_name
        or os.path.basename(file_name) != file_name
        or file_name in (".", "..")
    ):
        raise HTTPException(status_code=400, detail="非法文件名")
    from app.utils.paths import get_runtime_uploads_path

    upload_dir = str(get_runtime_uploads_path("permission_packages"))
    real_dir = os.path.realpath(upload_dir)
    file_path = os.path.realpath(os.path.join(real_dir, file_name))
    if not file_path.startswith(real_dir + os.sep):
        raise HTTPException(status_code=400, detail="非法文件路径")
    return file_path


def _audit_package_confirm(
    current_user: Optional[User],
    request: Optional[Request],
    *,
    success: bool,
    reason: str,
    file_name: str,
    mode: Optional[str],
) -> None:
    """记录权限包确认导入审计（仅记录文件名/模式/结果码，不记录路径或口令）。"""
    try:
        from app.utils.audit_logger import AuditAction, AuditLevel, AuditLogger

        ip_address = None
        client = getattr(request, "client", None) if request is not None else None
        host = getattr(client, "host", None) if client is not None else None
        if isinstance(host, str) and host:
            ip_address = host
        AuditLogger.log_safely(
            AuditAction.PACKAGE_IMPORT,
            user_id=getattr(current_user, "id", None),
            username=getattr(current_user, "username", None),
            resource_type="permission_package",
            resource_id=(file_name or "")[:100],
            details={
                "success": bool(success),
                "reason": reason,
                "mode": mode or "overwrite",
            },
            level=AuditLevel.INFO if success else AuditLevel.WARNING,
            ip_address=ip_address,
        )
    except Exception:  # pragma: no cover - 审计失败不影响响应
        logger.warning("记录权限包确认审计失败", exc_info=True)


def _materialize_confirm_package(
    file_path: str, password: Optional[str]
) -> tuple[str, Optional[Path]]:
    """确认导入前准备可读包路径：明文直接用；加密包需口令并解密到私有临时区。

    预览阶段上传路径只保留密文，因此 confirm 必须再次提供口令。临时目录
    （0700，文件 0600）由调用方在 finally 中清理。
    """
    from app.utils.package_crypto import decrypt_bytes, looks_encrypted

    try:
        with open(file_path, "rb") as f:
            raw = f.read()
    except OSError:
        raise HTTPException(status_code=404, detail="导入文件不存在，请重新上传") from None
    if not looks_encrypted(raw):
        return file_path, None
    if not password:
        raise HTTPException(
            status_code=400,
            detail="加密权限包确认导入需要提供包口令，请填写导出时设置的密码",
        )
    try:
        plaintext = decrypt_bytes(raw, password)
    except Exception:
        raise HTTPException(status_code=400, detail="密码错误或包已损坏") from None
    from app.core.private_tmp import create_private_temp_file

    temp_dir, temp_file = create_private_temp_file(plaintext)
    return str(temp_file), temp_dir


async def _optional_current_user(
    request: Request,
    db: Session = Depends(get_db),
    authorization: Optional[str] = Header(None),
) -> Optional[User]:
    """可选认证：未登录时返回 None（登录前离线导入权限包场景）。

    **必须复用 get_current_user 的完整校验链**（黑名单 / token_version / is_active /
    must_change_password / 2FA 中间态），本依赖只把 401/403 转成 None。

    历史缺陷（2026-10-29 审计，Critical）：本依赖原先是"手写解码 + 按 username 查库"，
    黑名单、token_version、is_active、首登改密拦截四项全不查；而 middleware/viewer_readonly.py
    明确把这几项交给认证依赖。它又被"重写全库 RBAC"的 /import 与 /confirm 使用，且
    is_admin 成立时会跳过本机来源限制 —— 于是**已吊销的令牌**可以远程改写整库权限。
    手写解码是这类漏洞的根因，禁止再写第二份。
    """
    if not authorization or not authorization.strip():
        return None
    parts = authorization.split(" ", 1)
    token = parts[1] if len(parts) == 2 and parts[0].lower() == "bearer" else parts[0]
    if not token:
        return None
    try:
        from fastapi.security import HTTPAuthorizationCredentials

        return cast(Optional[User], await get_current_user(
            credentials=HTTPAuthorizationCredentials(scheme="Bearer", credentials=token),
            db=db,
            request=request,
        ))
    except HTTPException:
        # v1.18.47：**带了凭证但校验失败**（过期/被吊销/token_version 变更/需改密/禁用）
        # 必须如实上报 401/403。旧实现一律 return None，于是已登录的管理员在令牌失效后
        # 会被下面的导入闸门误报成「系统已存在账号，请先登录管理员账号后再导入权限包」，
        # 现场完全无法判断该重新登录还是该改密。None 只代表"压根没带凭证"。
        raise


def _is_pristine_first_run(db: Session) -> bool:
    """出厂首装等价判定：仅「出厂种子管理员、从未登录、未真正初始化」。

    SEC-1 的原始语义是「空库 + 本机」允许离线首装导入；但启动种子
    （``app.startup.seed._seed_default_admin``）会在空库立即创建 admin，
    若只认「无任何用户」，登录页的离线首装导入将永远 403
    （2026-11-14 实测：全新库 users 只有 admin，import 返回 403）。

    这里把「只有出厂 admin 且从未使用」在白名单意义上等价视为空库；
    一旦管理员登录过（``last_login`` 非空）、改过密码
    （``must_change_password=False``）或存在第二个账号，立即回到
    「必须登录管理员」，不放宽 SEC-1 对已使用机器的约束。

    **不能用 ``initialized`` 布尔标记判定「已使用」**（2026-11-15 修复）：
    ``seed._seed_default_admin`` 为了保护匿名 ``/system/init/initialize``
    入口，每次启动播种都会补写 ``initialized=true`` —— 拿它当「机器已用过」，
    全新安装的登录页「导入权限包」会恒 403（打包后端实测：
    ``POST /permission-packages/import`` → 403「系统已存在账号，请先登录…」），
    而光盘开通流程第 2 步正是登录前导入权限包。
    真正的「有人初始化过」信号是 ``set_initialized()`` 同时写入的
    ``organization_id`` / ``system_id``（种子的兜底分支只写 ``initialized``）。
    """
    # 账号开通包与权限包共用同一判定，避免两套“空库”口径漂移。
    # 保留本函数名作为既有调用点/回归测试的兼容入口。
    from app.services.first_run_service import is_pristine_first_run

    return is_pristine_first_run(db)


def _assert_package_import_principal(
    request: Optional[Request],
    current_user: Optional[User],
    db: Session,
) -> bool:
    """校验权限包导入调用者，返回是否允许授予超管级权限（SEC-1，2026-10-31）。

    合法通道只有两条：
    1) 已登录**管理员** —— 预览放行；确认时仅超管可授予 super_admin / data_scope=all，
       部门级 admin 导入由服务层把超管级取值收敛（见 ``confirm_import(allow_privileged=...)``）；
    2) **空库 + 本机来源** —— 离线首装一次性引导（库内无任何账号，提权无意义）。
       启动种子会立即创建出厂 admin，故「仅出厂 admin 且从未登录/未初始化」也按
       空库等价处理（见 ``_is_pristine_first_run``）；登录过或改过密后立即失效。

    历史缺陷（Critical）：旧实现把「本机来源」当成免认证通道 ——
    ``if not current_user or not is_admin(current_user): 仅校验 loopback``。
    于是已登录的 viewer/user 在本机（桌面应用天然 loopback）即可调用
    ``/import`` + ``/confirm`` 改写整库 RBAC 并把自己提成 super_admin；
    而权限包内容与校验和均由上传者自造、签名验证默认关闭，不构成第二道门槛。
    """
    if current_user is not None:
        if not is_admin(current_user):
            raise HTTPException(status_code=403, detail="仅管理员可导入权限配置包")
        return is_superuser(current_user)
    if not _client_is_loopback(request):
        raise HTTPException(status_code=403, detail="仅允许本机导入权限包")
    if db.query(User.id).first() is not None and not _is_pristine_first_run(db):
        raise HTTPException(
            status_code=403,
            detail="系统已存在账号；请在系统管理中登录管理员账号后再导入权限包（当前请求未携带登录凭证）",
        )
    return True


@router.post("/export", response_model=PermissionPackageExportResult, summary="导出权限配置包")
def export_permission_package(
    body: PermissionPackageExportRequest = Body(default_factory=PermissionPackageExportRequest),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    导出完整权限配置为 ZIP 包。

    包含: RBAC 角色、角色权限、用户-角色关联、用户直接权限、
    用户菜单覆盖、用户遗留权限字段。
    """
    if not is_admin(current_user):
        raise HTTPException(status_code=403, detail="需要管理员权限")
    service = PermissionPackageService(db)
    result = service.export_package(
        password=body.password if body else None,
        description=body.description if body else None,
        role_names=body.role_names if body else None,
        bind_machine_code=bool(getattr(body, "bind_machine_code", False)) if body else False,
        exporter=current_user,
    )
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("message", "导出失败"))

    return JSONResponse(content=result)


@router.get("/download/{file_name}", summary="下载权限配置包文件")
def download_permission_package(
    file_name: str,
    current_user: User = Depends(get_current_user),
):
    """
    下载已导出的权限配置包 ZIP 文件。
    """
    if not is_admin(current_user):
        raise HTTPException(status_code=403, detail="需要管理员权限")
    from app.utils.paths import get_runtime_uploads_path

    upload_dir = str(get_runtime_uploads_path("permission_packages"))
    # 路径遍历防护: 仅允许合法文件名(不允许 ../ 或绝对路径)
    safe_name = os.path.basename(file_name)
    if safe_name != file_name:
        raise HTTPException(status_code=400, detail="非法文件名")
    file_path = os.path.join(upload_dir, safe_name)
    # 二次校验: realpath 必须在 upload_dir 内
    real_path = os.path.realpath(file_path)
    real_dir = os.path.realpath(upload_dir)
    if not real_path.startswith(real_dir):
        raise HTTPException(status_code=400, detail="非法文件路径")

    if not os.path.exists(file_path) or not os.path.isfile(file_path):
        raise HTTPException(status_code=404, detail="文件不存在或已被清理")

    return FileResponse(
        path=file_path,
        filename=safe_name,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


@router.post("/import", response_model=PermissionPackageImportResult, summary="导入权限配置包（验证预览）")
async def import_permission_package(
    request: Request,
    file: UploadFile = File(...),
    password: Optional[str] = Form(None),
    current_user: Optional[User] = Depends(_optional_current_user),
    db: Session = Depends(get_db),
):
    """
    上传权限配置包 ZIP 文件，进行验证并返回预览数据。

    此步骤不实际修改数据库，让管理员确认后再执行导入。

    **离线导入场景**: 全新系统在登录前即可导入权限包（管理员在
    其他机器导出,新机器导入后获得页面访问权限）。此步骤仅做
    验证预览,不写入数据,因此允许未登录调用——但仅限本机来源,
    与 /confirm 门禁一致（W1-T2）。
    """
    if not file.filename or not file.filename.endswith(".zip"):
        raise HTTPException(status_code=400, detail="请上传 .zip 格式的权限配置包文件")

    # SEC-1：仅「已登录管理员」或「空库 + 本机来源（离线首装一次性引导）」可上传预览
    _assert_package_import_principal(request, current_user, db)

    # 路径遍历防护：净化文件名并解析到上传目录内
    from app.utils.paths import get_runtime_uploads_path

    file_path = _resolve_package_upload_path(file.filename)
    upload_dir = str(get_runtime_uploads_path("permission_packages"))
    os.makedirs(upload_dir, exist_ok=True)

    # M2：8MB 分块流式落盘 + 大小上限（防 OOM），对齐 backup upload-restore 约定。
    # 超限/落盘失败由 helper 内部清理残留后原样抛出（零磁盘残留）。
    await _stream_package_to_disk(file, file_path)

    try:
        service = PermissionPackageService(db)
        # Phase E：解密口令 + 本机机器码（用于绑定校验）
        _machine_code = _resolve_local_machine_code()
        result = service.import_package(
            file_path, password=password, current_machine_code=_machine_code
        )

        # S4(b)：预览 success:false（校验和不匹配/机器码不符/密码错误等）→ 删除上传
        # 文件，所有拒绝路径零磁盘残留，杜绝绕过预览直接 POST /confirm/{file_name}。
        if not (isinstance(result, dict) and result.get("success")):
            _safe_unlink(file_path)
            return JSONResponse(content=result)

        # 加密包预览成功也绝不在上传路径落明文：上传文件保持密文，
        # 确认导入时由 /confirm 重新要求口令并解密到私有临时区（用完即删）。

        # 契约：返回服务端保存的文件名，前端两步导入（import → confirm）必需。
        # 旧版前端缺陷即因响应缺失该字段导致 confirm 永不执行、导入不落库。
        saved_name = os.path.basename(file_path)
        result["saved_file_name"] = saved_name
        result["file_name"] = saved_name
        return JSONResponse(content=result)
    except HTTPException:
        _safe_unlink(file_path)
        raise
    except Exception as e:
        logger.error("权限配置包导入预览失败: %s", e, exc_info=True)
        # Clean up on error since confirm won't need it
        _safe_unlink(file_path)
        raise HTTPException(status_code=500, detail="导入预览失败，请稍后重试或联系管理员")


@router.post("/confirm/{file_name}", response_model=PermissionPackageConfirmResult, summary="确认导入权限配置包")
def confirm_import_permission_package(
    file_name: str,
    body: PermissionPackageConfirmRequest = Body(default_factory=PermissionPackageConfirmRequest),
    current_user: Optional[User] = Depends(_optional_current_user),
    db: Session = Depends(get_db),
    request: Request = None,
    # 同一校验和的权限包重复确认必须显式声明（追加在末尾，避免打乱既有位置参数调用）
    force: bool = False,
    confirm_password: str = Header("", alias="X-Confirm-Password"),
    # 2026-11-28 产品边界：默认不把包内 user_legacy 的账号级角色/数据范围/权限
    # 写回 users 表；仅管理员可显式开启（恢复 1.0 全量恢复行为）。
    apply_legacy_privileges: bool = False,
):
    """
    确认导入权限配置包，将所有权限配置写入数据库。

    导入策略: 完全替换（mirror mode）。
    警告: 此操作会删除目标电脑上的现有 RBAC 权限配置（系统角色除外）。

    **离线导入场景**: 与 /import 配套,全新系统登录前即可应用权限包
    （管理员在其他机器导出,新机器导入后获得页面访问权限）。
    未登录调用时仅允许本机来源(127.0.0.1/::1),防止远程未授权导入。

    **账号级遗留权限**: `apply_legacy_privileges=false`（默认）时，包内
    `user_legacy.json` 的 role / data_scope / permissions **不落库**，返回体
    `legacy_privileges_skipped` 给出跳过数量并在 `warnings` 中说明；只有管理员
    传 `true` 才恢复 1.0 的账号级恢复行为。
    """
    mode = getattr(body, "mode", None)
    password = getattr(body, "password", None)
    overwrite_existing = getattr(body, "overwrite_existing", True)
    try:
        # SEC-1：确认阶段会重写全库 RBAC，故非超管调用者只允许「收敛后的导入」
        allow_privileged = _assert_package_import_principal(request, current_user, db)

        # 产品边界：遗留权限恢复会改写 users.role/data_scope，仅管理员可显式开启。
        if apply_legacy_privileges and not is_admin(current_user):
            raise HTTPException(
                status_code=403,
                detail="仅管理员可启用遗留权限恢复（apply_legacy_privileges）",
            )

        # 已登录管理员确认导入会重写全库 RBAC，必须二次确认；
        # 匿名 pristine 首装路径没有密码可验，沿用原有 loopback 门禁。
        if current_user is not None:
            from app.api.v1.deps import verify_confirm_password_value

            # 路由处理函数中 request 始终由 FastAPI 注入真实 Request；cast 仅用于类型收敛。
            verify_confirm_password_value(cast(Request, request), confirm_password, current_user)

        # 路径遍历防护：净化 file_name（历史缺陷可致任意文件删除）
        file_path = _resolve_package_upload_path(file_name)

        if not os.path.exists(file_path):
            raise HTTPException(status_code=404, detail="导入文件不存在，请先通过 /import 上传")
    except HTTPException:
        _audit_package_confirm(
            current_user, request, success=False, reason="request_rejected",
            file_name=file_name, mode=mode,
        )
        raise

    work_path = file_path
    temp_dir = None
    try:
        # 加密包上传目录只留密文：confirm 需重新提供口令并解密到私有临时区。
        work_path, temp_dir = _materialize_confirm_package(file_path, password)
        # P2：权限包查重（确认阶段才拦，避免预览就被挡）
        checksum = assert_not_duplicate(db, work_path, force=force)

        service = PermissionPackageService(db)
        result = service.confirm_import(
            work_path,
            overwrite_existing=overwrite_existing,
            mode=mode,
            allow_privileged=allow_privileged,
            caller=current_user,
            apply_legacy_privileges=apply_legacy_privileges,
        )
    except HTTPException:
        _audit_package_confirm(
            current_user, request, success=False, reason="request_rejected",
            file_name=file_name, mode=mode,
        )
        raise
    except Exception:
        # 非预期异常：留审计后原样上抛（由框架转 500；不内插异常原文）
        _audit_package_confirm(
            current_user, request, success=False, reason="unexpected_error",
            file_name=file_name, mode=mode,
        )
        raise
    finally:
        # 清理解密临时目录与上传文件（成功/失败/异常均无残留）
        if temp_dir is not None:
            from app.core.private_tmp import remove_private_temp

            remove_private_temp(temp_dir)
        _safe_unlink(file_path)

    if not result.get("success"):
        reason = str(
            result.get("error_code")
            or ("integrity_failed" if result.get("integrity_failed") else "confirm_failed")
        )
        _audit_package_confirm(
            current_user, request, success=False, reason=reason,
            file_name=file_name, mode=mode,
        )
        status_code = result.get("status_code")
        if not isinstance(status_code, int) or not (400 <= status_code <= 599):
            status_code = 422 if result.get("integrity_failed") else 500
        raise HTTPException(status_code=status_code, detail=result.get("message", "导入失败"))

    # 短期项 7（2026-11-01）：业务指标 —— 权限包确认导入次数进 /system/metrics
    from app.core import business_metrics

    business_metrics.incr("permission_package.import")

    # R26-W07：确认导入（RBAC 权限镜像写入）成功后补记工作日志。审计失败不阻断主流程。
    try:
        write_work_log(
            db, "permission_package", "import", 0,
            f"确认导入权限配置包 file={file_name}",
            user_id=getattr(current_user, "id", None),
            username=getattr(current_user, "username", ""),
        )
    except Exception:
        logger.debug("记录工作日志失败", exc_info=True)

    # P2：写导入台账（失败不阻断）
    record_import(
        db,
        checksum=checksum,
        package_type="permission_package",
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", ""),
        file_name=file_name,
    )
    _audit_package_confirm(
        current_user, request, success=True, reason="ok",
        file_name=file_name, mode=mode,
    )

    return JSONResponse(content=result)
