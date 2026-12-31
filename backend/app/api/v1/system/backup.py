"""
系统备份 API
提供数据库备份的创建、列表、统计、恢复和计划管理功能
"""

import inspect
import logging
import os
from typing import Any, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from datetime import datetime, timedelta

from app.core.database import get_db
from app.core.error_messages import HELP_ADMIN, four_part
from app.api.v1.deps import require_confirm_password
from app.core.async_utils import run_in_thread
from app.core.response import ok_list, success_response
from app.utils.upload_helper import read_zip_member
from app.models.user import User
from app.core.transaction import safe_commit
from app.core.security import get_current_user
from app.core.permission_utils import require_admin, require_superuser
from app.services.backup_service import (
    BackupIncompleteError,
    BackupKeyMismatchError,
    BackupRestoreError,
    BackupService,
    _parse_backup_info,
    get_backup_service,
)
from app.services.system_config_service import get_config, get_int_config, set_config
from app.utils.audit_logger import AuditAction, log_audit
from app.utils.paths import get_backup_path
from app.utils.time_utils import parse_local_wallclock

from app.api.v1.system.backup_schemas import (  # noqa: F401 — 拆分后保持原模块导出契约
    CreateBackupRequest,
    RestoreBackupRequest,
    DeleteBackupRequest,
)


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/backup", tags=["备份管理"])

_ZIP_DB_MEMBER = "data/rural_revitalization.db"

# 上传恢复分块流式落盘（8MB/块，避免大包整体读入内存）与防御性大小上限 10GB
_RESTORE_UPLOAD_CHUNK_SIZE = 8 * 1024 * 1024
_MAX_RESTORE_UPLOAD_BYTES = 10 * 1024 * 1024 * 1024

# 历史备份包可能的数据库成员路径（与服务层 _locate_backup_db 保持一致）
_LEGACY_DB_MEMBERS = frozenset({
    "data/rural_revitalization.db",
    "data/assistance.db",
    "data/assistance_management.db",
    "rural_revitalization.db",
})


def _cleanup_uploaded_file(file_path: Optional[str]) -> None:
    """清理上传落盘的临时备份包（判空、不存在跳过、删除失败仅告警不抛出）。"""
    if not file_path:
        return
    try:
        if os.path.exists(file_path):
            os.remove(file_path)
    except OSError:
        logger.warning("临时备份文件删除失败: %s", file_path)


def _require_legacy_restore_admin(current_user: Any, error_message: str) -> None:
    """旧覆盖恢复只允许默认数据空间会话里的本地超级管理员。

    ``require_superuser`` 只看角色，不能区分默认空间与通过令牌进入的其他空间；
    旧入口会覆盖当前空间的数据并自动尝试本机运行时备份密钥，因此必须再加一层
    与「恢复为新空间」一致的本地超管边界，避免其他空间超管绕过隔离。
    """
    from app.services.space_restore_service import (
        SpaceRestoreError,
        _require_local_super_admin,
    )

    require_superuser(current_user, error_message=error_message)
    try:
        _require_local_super_admin(current_user)
    except SpaceRestoreError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


def _restore_audit_details(filename: str, result: Any) -> dict:
    """恢复成功审计的 details 白名单（只放可 JSON 序列化的非敏感标记）。"""
    details: dict[str, Any] = {"filename": filename, "restored": bool(result)}
    if isinstance(result, dict):
        if result.get("pii_key_unverified"):
            details["pii_key_unverified"] = True
        if result.get("key_mismatch"):
            details["key_mismatch"] = True
    return details


def _check_database_included(file_path: str, is_encrypted: bool):
    """检查备份包内是否真实包含数据库文件。

    返回 True/False；加密包无法直接读取（创建时已强制完整性校验，视为
    True）；文件不可读等异常时返回 None（未知）。前端可据此提示无效备份。
    """
    if is_encrypted:
        return True
    # 2026-12-14：文件已不存在时直接返回 None（未知），不再抛 FileNotFoundError
    # 刷屏 crash.log（麒麟现场升级/清理后 DB 仍有记录、文件已不在）。
    try:
        if not os.path.isfile(file_path):
            logger.warning("备份文件缺失，跳过完整性检查: %s", file_path)
            return None
        import zipfile

        with zipfile.ZipFile(file_path, "r") as _zf:
            return _ZIP_DB_MEMBER in _zf.namelist()
    except Exception as exc:  # noqa: BLE001 - 兜底但必须留痕
        logger.warning('_check_database_included 兜底失败（已降级）: %s', exc, exc_info=True)
        return None


# ==================== Pydantic 模型 ====================


def _resolve_auto_backup_password(provided: Optional[str]) -> Optional[str]:
    """恢复加密备份时的密码兜底。

    自动备份的加密口令是运行时持久化的随机密钥（BACKUP_ENCRYPTION_KEY，
    见 backup_scheduler.auto_backup_job），管理员无法得知其值。
    恢复时若未提供密码，自动尝试该密钥，保证自动备份可恢复；
    密钥不可用时返回 None（明文备份与用户手动设置的密码不受影响）。
    """
    if provided:
        return provided
    try:
        from app.utils.runtime_secrets import get_or_create_secret

        return get_or_create_secret("BACKUP_ENCRYPTION_KEY")
    except Exception as exc:  # pragma: no cover - 密钥存储异常时按未提供处理  # noqa: BLE001 - 兜底但必须留痕
        logger.warning('_resolve_auto_backup_password 兜底失败（已降级）: %s', exc, exc_info=True)
        return None


class BackupScheduleUpdate(BaseModel):
    """备份计划更新"""
    enabled: bool = Field(..., description="是否启用自动备份")
    schedule: Optional[str] = Field(None, description="Cron 表达式或时间间隔")
    keep_count: Optional[int] = Field(10, description="保留备份数量")


class BackupRetentionUpdate(BaseModel):
    """三层保留策略（7 日 / 4 周 / 12 月）与 3-2-1 介质目录更新。"""

    tiered_retention: Optional[bool] = Field(None, description="是否启用三层保留（默认启用）")
    daily_days: Optional[int] = Field(None, ge=1, le=365, description="日层保留天数")
    weekly_weeks: Optional[int] = Field(None, ge=1, le=104, description="周层保留周数")
    monthly_months: Optional[int] = Field(None, ge=1, le=120, description="月层保留月数")
    legacy_retention_days: Optional[int] = Field(
        None, ge=1, le=3650, description="关闭三层时的单层保留天数"
    )
    external_dir: Optional[str] = Field(None, max_length=1024, description="外置介质备份目录")
    offsite_dir: Optional[str] = Field(None, max_length=1024, description="异地/离线备份目录")


def _internal_backup_key_valid(request: Request) -> bool:
    """Electron 主进程内部通道: 环境变量密钥匹配即放行。

    密钥由 Electron 启动后端时注入, 仅本机进程持有; 未配置时恒为 False (fail-closed)。
    """
    internal_key = os.getenv("INTERNAL_BACKUP_KEY", "")
    return bool(internal_key) and request.headers.get("X-Internal-Backup", "") == internal_key


async def _jwt_user_from_request(request: Request) -> Any:
    """从 Authorization 头解析当前用户, 无有效 Bearer 凭证抛 401。

    与 FastAPI 依赖注入行为保持一致: 若 get_current_user 存在
    dependency_overrides (TestClient 注入模拟用户), 优先采用之,
    否则既有备份 API 测试的鉴权语义将全部失效。
    """
    from fastapi.security import HTTPAuthorizationCredentials

    from app.core.security import get_current_user

    override = request.app.dependency_overrides.get(get_current_user) if request.app else None
    if override is not None:
        result = override()
        if inspect.isawaitable(result):
            result = await result
        return result

    auth = request.headers.get("Authorization", "")
    scheme, _, token = auth.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=401, detail="未提供认证凭证")
    # 传 request：让首登强制改密的服务端拦截在本通道也能拿到真实路径判定，
    # 而不是因缺路径退化成 fail-closed 的"一律拦截"。
    return await get_current_user(
        HTTPAuthorizationCredentials(scheme=scheme, credentials=token),
        request=request,
    )


async def _authenticate_backup_request(request: Request) -> str:
    """备份创建鉴权：本机内部密钥 或 管理员 JWT。

    备份包含全库数据，普通用户不得触发全库 copytree/加密打包；此前允许任意
    非 viewer 用户创建，并可借 ``target_dir`` 写入任意可写目录，形成数据外泄
    与磁盘放大面。现与下载/恢复/删除统一为管理员门槛。
    """
    if _internal_backup_key_valid(request):
        return "internal-backup"
    user = await _jwt_user_from_request(request)

    from app.core.permission_utils import require_admin

    require_admin(user, error_message="仅管理员可创建备份")
    return getattr(user, "username", "unknown")


async def _authenticate_backup_read_request(request: Request) -> str:
    """备份列表读取鉴权：本机内部密钥 或 任意已登录用户（保持原 JWT 语义）。

    Electron 7 天保留策略清理需要免 JWT 读取列表。
    """
    if _internal_backup_key_valid(request):
        return "internal-backup"
    user = await _jwt_user_from_request(request)
    return getattr(user, "username", "unknown")


async def _authenticate_backup_delete_request(request: Request) -> str:
    """备份删除鉴权：本机内部密钥 或 管理员 JWT 二选一。

    Electron 7 天保留策略清理需要免 JWT 删除过期备份。
    """
    if _internal_backup_key_valid(request):
        return "internal-backup"
    user = await _jwt_user_from_request(request)
    require_superuser(user, error_message="仅超级管理员可删除备份")
    return getattr(user, "username", "unknown")


# ==================== API 端点 ====================


def _is_public_web_dir(path: str) -> bool:
    """目标目录是否落在静态可下载目录内（防止备份包被匿名直下）。"""
    from app.core.config import settings
    from app.utils.paths import get_runtime_uploads_path, get_uploads_path

    real = os.path.realpath(path)
    roots = {
        os.path.realpath(settings.UPLOAD_DIR),
        os.path.realpath(str(get_uploads_path())),
        os.path.realpath(str(get_runtime_uploads_path())),
    }
    return any(real == root or real.startswith(root + os.sep) for root in roots)


def _resolve_backup_target_dir(requested: Optional[str]) -> Optional[str]:
    """只允许默认目录或服务端已配置目录，拒绝任意客户端路径。

    前端当前不传 ``target_dir``；保留字段仅为兼容旧客户端，但不得让它成为
    “把全库备份写到任意可写目录”的入口。
    """
    from app.services.system_config_service import get_config
    from app.utils.paths import get_backup_path

    configured = (get_config("backup_target_dir", "") or "").strip()
    default_dir = str(get_backup_path())
    target = (requested or "").strip() or configured or None
    if not target:
        return None
    real_target = os.path.realpath(target)
    allowed = {os.path.realpath(default_dir)}
    if configured:
        allowed.add(os.path.realpath(configured))
    if real_target not in allowed:
        raise HTTPException(status_code=400, detail="备份目标目录必须使用系统配置的目录")
    if _is_public_web_dir(real_target):
        raise HTTPException(status_code=400, detail="备份目标目录不得位于静态下载目录内")
    return target


def _auto_backup_skip_reason(get_config) -> Optional[str]:
    """自动触发时是否应跳过本次备份；返回跳过原因（``None`` = 应当落盘）。

    后端是备份节奏的**唯一权威**：Electron 只按固定频率轮询本端点，真正的
    "今天该不该备份"由 ``auto_backup`` / ``backup_interval_days`` /
    ``last_backup_time`` 决定。此前 Electron 自带 24h 硬编码节奏直调本端点，
    使 ``backup_interval_days`` 完全失效（配置说 30 天、实际每天备）。

    手动备份（前端按钮/托盘「立即备份」）不走这里，永远无条件执行。
    """
    if get_config("auto_backup", "true") != "true":
        return "auto_backup_disabled"
    interval_days = get_int_config("backup_interval_days", 1, getter=get_config)
    last_time = get_config("last_backup_time", "")
    last_ts = parse_local_wallclock(last_time)
    if last_ts is None:
        # 缺失或损坏：按"该备份了"处理，避免脏数据让自动备份永久停摆
        return None
    from datetime import datetime as _dt, timedelta as _td

    if _dt.now() - last_ts < _td(days=interval_days):
        return f"interval_not_reached:{interval_days}"
    return None


@router.post("", summary="创建数据库备份")
async def create_backup(
    body: CreateBackupRequest,
    request: Request,
    db: Session = Depends(get_db),
    operator: str = Depends(_authenticate_backup_request),
):
    """创建系统数据库备份

    将当前数据库和上传文件打包为 ZIP 备份文件。
    支持可选的 AES-256 加密保护。
    需要管理员权限（或 Electron 内部备份密钥）。
    """

    try:
        # 目标目录解析: 请求参数 > 配置 backup_target_dir > 应用数据目录
        from app.services.system_config_service import get_config

        # 自动触发：先由后端判定是否到了该备份的时间（节奏单点）
        if body.trigger == "auto":
            skip_reason = _auto_backup_skip_reason(get_config)
            if skip_reason:
                logger.info("自动备份跳过: %s", skip_reason)
                return {
                    "success": True,
                    "message": "自动备份无需执行（未到间隔或已禁用）",
                    "data": {"skipped": True, "reason": skip_reason},
                }

        svc = get_backup_service(db)
        target_dir = _resolve_backup_target_dir(body.target_dir)
        if target_dir:
            from app.utils.drive_detect import ensure_target_dir

            if not ensure_target_dir(target_dir):
                raise HTTPException(
                    status_code=400,
                    detail=four_part(
                        "备份没有成功：系统没有权限写入备份目录。",
                        "换一个目录（如 D 盘或 U 盘），或用管理员权限重新启动程序。",
                        HELP_ADMIN,
                    ),
                )
            svc = BackupService(db, backup_dir=target_dir)
        # R18：备份是 CPU/磁盘密集的同步重活（SQLite Backup API 全库拷贝 +
        # shutil.copytree 上传目录 + zip CRC 校验 + integrity_check + 可选
        # PBKDF2 加密），此前直接跑在事件循环线程上，备份期间**全部并发请求
        # （含登录与前端轮询）无响应**。移入线程池保持事件循环可响应。
        record = await run_in_thread(
            svc.create_backup,
            description=body.description,
            include_uploads=body.include_uploads,
            # 立即项（2026-11-01）：手动备份默认加密。历史行为「不传密码即明文落盘」
            # 使全库数据（含 9 类 PII 密文之外的组织/账号信息）以可直读 ZIP 存放。
            # 未显式设置口令时统一用本机平台密钥（与自动备份同一把）；
            # 旧覆盖恢复入口（/restore、/upload-restore）未提供口令时会自动尝试同一密钥，
            # 单机灾难恢复不受影响；「恢复为新空间」不自动回退平台密钥，需显式口令，
            # 跨机拷贝或走新空间恢复请显式设置口令。
            password=_resolve_auto_backup_password(body.password),
        )

        logger.info(
            "备份已创建: %s，操作人: %s",
            record.file_name, operator,
        )

        # 立即项（2026-11-01）：备份创建写审计（此前创建/删除都没有痕迹，
        # 只剩 app.log 文本，无法回答"谁在何时拷走了全库"）。
        from app.utils.audit_logger import AuditLogger

        AuditLogger.log_safely(
            action="backup_create",
            user_id=None,
            username=operator,
            resource_type="backup",
            resource_id=record.file_name,
            details={
                "file_name": record.file_name,
                "file_size": record.file_size,
                "include_uploads": body.include_uploads,
                "encrypted": True,
            },
        )

        # 保留策略在此统一执行（单一事实源）。
        # 触发方可能是 Electron 定时任务（X-Internal-Backup）或前端手动备份，
        # 无论谁来都由后端按 backup_retention_days 收敛旧备份 —— 历史上这条策略
        # 只存在于 Electron 主进程里（硬编码 7 天），且后端自己的清理被间隔判定
        # 饿死，形成两套并行且互相打架的事实源。清理失败不影响备份结果本身。
        from app.services.backup_service import get_backup_retention_settings

        retention = get_backup_retention_settings(getter=get_config)
        try:
            if retention["tiered_enabled"]:
                tier_result = await run_in_thread(
                    svc.cleanup_by_tiered_retention,
                    daily_days=retention["daily_days"],
                    weekly_weeks=retention["weekly_weeks"],
                    monthly_months=retention["monthly_months"],
                )
                if tier_result["deleted"]:
                    logger.info(
                        "备份后按三层保留（%d 日/%d 周/%d 月）清理了 %d 个旧备份",
                        retention["daily_days"], retention["weekly_weeks"],
                        retention["monthly_months"], tier_result["deleted"],
                    )
            else:
                deleted = await run_in_thread(
                    svc.cleanup_by_retention_days, retention["legacy_days"]
                )
                if deleted:
                    logger.info("备份后按保留 %d 天清理了 %d 个旧备份", retention["legacy_days"], deleted)
        except Exception:
            logger.warning("备份后保留策略清理失败（不影响本次备份）", exc_info=True)

        return {
            "success": True,
            "message": "备份已创建",
            "data": {
                "backup_id": record.backup_id,
                "file_name": record.file_name,
                "file_size": record.file_size,
                "description": record.description,
                "created_at": record.created_at.isoformat(),
                # 默认加密（平台密钥）已成为产品行为，前端据此提示"跨机拷贝请设置口令"
                "encrypted": True,
            },
        }
    except HTTPException:
        raise
    except BackupIncompleteError as e:
        logger.error("备份不完整被中止: %s", e.message)
        # W1-T8 不变量：异常细节不出站，仅记日志
        raise HTTPException(status_code=500, detail="备份失败：备份完整性校验未通过，请稍后重试或联系管理员")
    except Exception as e:
        logger.error("创建备份失败: %s", e)
        raise HTTPException(status_code=500, detail="创建备份失败，请稍后重试或联系管理员")


@router.post("/request-download", summary="普通用户申请下载备份（通知管理员）")
async def request_backup_download(
    body: dict = None,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """普通用户发起备份下载申请 → 站内消息通知全部超管，由管理员线下授权。"""
    from app.services.message_service import MessageService
    from sqlalchemy import select as _select

    filename = (body or {}).get("filename", "")
    reason = (body or {}).get("reason", "")
    svc = MessageService(db)
    admin_ids = [
        row[0]
        for row in db.execute(
            _select(User.id).where(
                User.is_superuser == True, User.is_active == True  # noqa: E712
            )
        ).fetchall()
    ]
    for uid in admin_ids:
        svc.send_system_message(
            user_id=uid,
            title="备份下载申请",
            content=(
                f"用户 {getattr(current_user, 'username', '?')} 申请下载备份 "
                f"{filename or '(未指定)'}。理由：{reason or '未填写'}。"
                "请评估后线下授权或代为导出。"
            ),
            link="/system/backup",
        )
    safe_commit(db)
    return success_response(message="申请已提交，等待管理员处理")


@router.get("", summary="获取备份列表")
async def list_backups(
    request: Request,
    db: Session = Depends(get_db),
    operator: str = Depends(_authenticate_backup_read_request),
):
    """获取所有数据库备份文件列表

    按创建时间倒序排列，包含文件名、大小、描述等元信息。
    已登录用户或本机内部通道（Electron 保留策略清理）可访问。
    """
    try:
        svc = get_backup_service(db)
        records = svc.list_backups()

        items = []
        for r in records:
            # 检测是否为加密备份（读文件头标记），供前端决定是否提示输入解密密码
            is_encrypted = False
            # 2026-12-14：DB 有记录但文件已不在（升级/清理/换数据目录）时，
            # 明确标记 exists=False 并跳过读盘，避免 FileNotFoundError 刷屏 crash.log。
            file_exists = bool(r.file_path) and os.path.isfile(r.file_path)
            if file_exists:
                try:
                    from app.services.backup_service import BackupService

                    with open(r.file_path, "rb") as _f:
                        is_encrypted = (
                            _f.read(len(BackupService._ENCRYPTED_MARKER))
                            == BackupService._ENCRYPTED_MARKER
                        )
                except Exception as exc:  # noqa: BLE001 - 兜底但必须留痕
                    logger.warning('list_backups 兜底失败（已降级）: %s', exc, exc_info=True)
                    # 文件不可读/记录为 mock 路径时按未加密处理
                    is_encrypted = False
            else:
                logger.warning("备份记录对应的文件缺失: %s", r.file_path)

            items.append({
                "backup_id": r.backup_id,
                "file_name": r.file_name,
                # W25：本端点设计为「任意已登录用户可读」（Electron 保留策略需要），
                # 原实现把服务端**绝对路径**一并返回，对非管理员构成安装目录/盘符
                # 等内部布局泄漏。前端与 Electron 主进程都只用 file_name 下载/清理，
                # 故这里统一只给文件名（保留同名键以兼容既有消费方）。
                "file_path": os.path.basename(r.file_path or r.file_name or ""),
                "file_size": r.file_size,
                "description": r.description,
                "created_at": r.created_at.isoformat(),
                "backup_type": r.backup_type,
                "is_encrypted": is_encrypted,
                # 2026-12-14：显式告知文件是否仍在，便于前端提示/清理孤儿记录。
                "exists": file_exists,
                "database_included": (
                    _check_database_included(r.file_path, is_encrypted) if file_exists else None
                ),
            })

        return ok_list(items=items, total=len(items))
    except Exception as e:
        logger.error("获取备份列表失败: %s", e)
        raise HTTPException(status_code=500, detail="获取备份列表失败，请稍后重试或联系管理员")


@router.get("/stats", summary="获取备份统计")
async def get_backup_stats(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """获取备份统计信息

    返回备份总数、总大小、最早/最新备份时间等统计数据。
    """
    try:
        svc = get_backup_service(db)
        stats = svc.get_backup_statistics()

        # 获取调度器状态
        schedule_enabled = os.getenv("AUTO_BACKUP_ENABLED", "false").lower() == "true"

        return {
            "success": True,
            "data": {
                "totalBackups": stats.get("total_backups", 0),
                "totalSize": stats.get("total_size", 0),
                "totalSizeMb": stats.get("total_size_mb", 0),
                "fullBackups": stats.get("full_backups", 0),
                "incrementalBackups": stats.get("incremental_backups", 0),
                "lastBackup": stats.get("newest_backup"),
                "oldestBackup": stats.get("oldest_backup"),
                "scheduleEnabled": schedule_enabled,
                # W12-T045 磁盘空间感知：BackupService.get_backup_statistics() 已返回
                # disk_space，但此处字段白名单漏了它 → 前端 `resData?.disk_space`
                # 恒 undefined，`diskSpaceWarning` 永不触发（盘满时用户仍可点备份，
                # 直到后端拒绝才发现）。
                "disk_space": stats.get("disk_space"),
            },
        }
    except Exception as e:
        logger.error("获取备份统计失败: %s", e)
        raise HTTPException(status_code=500, detail="获取备份统计失败，请稍后重试或联系管理员")


@router.get("/dirs", summary="检测可用备份目标目录（U盘/移动硬盘）")
async def list_backup_dirs(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """枚举可用的备份目标目录（可移动磁盘/固定盘/网络盘），供前端备份目标选择。

    单机场景：把备份写到 U 盘/移动硬盘可防止本机硬盘故障导致数据丢失。
    """
    try:
        from app.services.system_config_service import get_config
        from app.utils.drive_detect import list_backup_dirs as _list_dirs

        dirs = _list_dirs()
        # 当前配置的目标目录若不在列表中则追加（可能尚未插入磁盘）
        current = get_config("backup_target_dir", "")
        paths = {d["path"] for d in dirs}
        if current and current not in paths:
            dirs.append({"path": current, "type": "configured", "available": False})

        return {
            "success": True,
            "data": {
                "dirs": dirs,
                "current": current,
                "default_dir": os.environ.get("BACKUP_DEFAULT_DIR", ""),
            },
        }
    except Exception as e:
        logger.error("检测备份目录失败: %s", e)
        raise HTTPException(status_code=500, detail="检测备份目录失败，请稍后重试或联系管理员")


@router.put("/target", summary="设置备份目标目录")
async def set_backup_target(
    body: dict,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """持久化备份目标目录（写入 SystemConfig）"""
    from app.core.permission_utils import require_admin

    require_admin(current_user)
    try:
        from app.services.system_config_service import set_config
        from app.utils.drive_detect import ensure_target_dir

        target = (body.get("target_dir") or "").strip()
        if target and _is_public_web_dir(target):
            raise HTTPException(status_code=400, detail="目标目录不得位于静态下载目录内")
        if target and not ensure_target_dir(target):
            raise HTTPException(status_code=400, detail="目标目录不可用或不可写")
        set_config("backup_target_dir", target, "备份目标目录（单机防丢失）")
        return {"success": True, "message": "备份目标已更新", "data": {"target_dir": target}}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("设置备份目标失败: %s", e)
        raise HTTPException(status_code=500, detail="设置备份目标失败，请稍后重试或联系管理员")


def _next_daily_2am(now: datetime) -> datetime:
    """计算下一次每日 02:00 运行时间（纯函数，便于双分支确定性测试）。

    2026-09-06 CI 实测：内联在端点里时，"当前时间已过 02:00"分支是否执行
    取决于测试运行的墙钟——跑在 02:00 前覆盖、之后缺 1 行 → Linux CI 覆盖率
    门禁随机红。提取为纯函数后用固定时间覆盖两个分支。
    """
    candidate = now.replace(hour=2, minute=0, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


@router.get("/schedule", summary="获取备份计划配置")
async def get_backup_schedule(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """获取自动备份计划配置（后端调度为唯一真相源）。

    读取 SystemConfig：auto_backup（默认 true）、backup_retention_days（默认 7）、
    backup_schedule_cron（默认每日 02:00）。前端设置保存后回读此端点保持一致。
    """
    from datetime import datetime

    enabled = get_config("auto_backup", "true") == "true"
    retention = get_int_config("backup_retention_days", 7, getter=get_config)
    cron = get_config("backup_schedule_cron", "0 2 * * *")

    # 计算下一次运行时间：以真实配置 cron 为准；脏值回退每日 02:00
    from app.services.backup_scheduler import next_backup_run

    try:
        next_run = next_backup_run(cron).isoformat()
    except ValueError:
        next_run = _next_daily_2am(datetime.now()).isoformat()

    return success_response(
        data={
            "enabled": enabled,
            "schedule": cron,
            "keepCount": retention,
            "nextRun": next_run,
            "message": "自动备份由后端调度统一执行。",
        }
    )


@router.put("/schedule", summary="更新备份计划配置")
async def update_backup_schedule(
    body: BackupScheduleUpdate,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """更新自动备份计划配置（写入 SystemConfig，后端调度热生效）。

    唯一真相源为后端 scheduler；Electron 仅触发，不维护策略。

    权限：**仅管理员**。此前只校验"已登录"，任何普通用户都能改写全局备份开关/
    频率/保留策略（前端页面自述普通用户只读，但接口未收口）。
    """
    require_admin(current_user, error_message="仅管理员可修改备份计划")
    if body.schedule is not None:
        from app.services.backup_scheduler import parse_backup_schedule

        try:
            parse_backup_schedule(body.schedule)
        except ValueError:
            # W1-T8：异常原文不出站（可能含内部解析细节）；给固定可操作提示。
            raise HTTPException(
                status_code=400,
                detail="备份计划 cron 非法：需 5 段「分 时 日 月 周」，例如 0 2 * * *",
            )
    set_config("auto_backup", "true" if body.enabled else "false", "自动备份开关")
    if body.keep_count is not None:
        set_config("backup_retention_days", str(int(body.keep_count)), "备份保留天数")
    if body.schedule is not None:
        set_config("backup_schedule_cron", body.schedule, "备份调度 Cron")
    # 配置写入后热重排；调度器未启动时该调用只校验不建 Timer。
    from app.services.backup_scheduler import reschedule_auto_backup_job

    reschedule_auto_backup_job()

    enabled = get_config("auto_backup", "true") == "true"
    retention = get_int_config("backup_retention_days", 7, getter=get_config)
    return success_response(
        data={
            "enabled": enabled,
            "schedule": get_config("backup_schedule_cron", "0 2 * * *"),
            "keepCount": retention,
        },
        message="备份计划已更新，后端调度将按新策略执行。",
    )


def _retention_snapshot(db: Session) -> dict:
    """备份三层保留配置 + 当前计划（只读：不删除任何文件）。"""
    from app.services.backup_service import get_backup_retention_settings, plan_tiered_retention

    settings = get_backup_retention_settings(getter=get_config)
    primary = (get_config("backup_target_dir", "") or "").strip() or str(get_backup_path())
    external = (get_config("backup_external_dir", "") or "").strip()
    offsite = (get_config("backup_offsite_dir", "") or "").strip()
    svc = BackupService(db)
    records = svc._query_backup_records()
    entries = [(rec.value or str(rec.id), rec.created_at) for rec in records]
    plan = plan_tiered_retention(
        entries,
        daily_days=settings["daily_days"],
        weekly_weeks=settings["weekly_weeks"],
        monthly_months=settings["monthly_months"],
    )
    planned_delete = sorted(os.path.basename(str(key)) for key in plan["delete"])
    snapshot = {
        "settings": settings,
        "dirs": {"primary": primary, "external": external, "offsite": offsite},
        "total_backups": len(records),
        "tier_counts": plan["tier_counts"],
        "planned_delete": planned_delete,
    }
    return snapshot


@router.get("/retention", summary="获取三层备份保留策略与当前保留计划")
async def get_backup_retention(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """读取 7 日 / 4 周 / 12 月三层保留配置、介质目录与只读保留计划。"""
    return success_response(_retention_snapshot(db), message="成功")


@router.put("/retention", summary="更新三层备份保留策略与 3-2-1 介质目录")
async def update_backup_retention(
    body: BackupRetentionUpdate,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """更新三层保留策略与 3-2-1 介质目录（仅管理员；写审计）。"""
    require_admin(current_user, error_message="仅管理员可修改备份保留策略")
    changed: list[str] = []
    if body.tiered_retention is not None:
        set_config(
            "backup_tiered_retention",
            "true" if body.tiered_retention else "false",
            "是否启用三层备份保留（7 日/4 周/12 月）",
        )
        changed.append("tiered_retention")
    for field, key, label in (
        ("daily_days", "backup_tier_daily_days", "日层保留天数"),
        ("weekly_weeks", "backup_tier_weekly_weeks", "周层保留周数"),
        ("monthly_months", "backup_tier_monthly_months", "月层保留月数"),
        ("legacy_retention_days", "backup_retention_days", "旧单层保留天数"),
    ):
        value = getattr(body, field)
        if value is not None:
            set_config(key, str(int(value)), label)
            changed.append(field)
    for field, key, label in (
        ("external_dir", "backup_external_dir", "外置介质备份目录"),
        ("offsite_dir", "backup_offsite_dir", "异地/离线备份目录"),
    ):
        value = getattr(body, field)
        if value is None:
            continue
        target = value.strip()
        if target and not os.path.isabs(target):
            raise HTTPException(status_code=400, detail=f"{label}必须为绝对路径或留空")
        if target and _is_public_web_dir(target):
            raise HTTPException(status_code=400, detail=f"{label}不得位于静态下载目录内")
        set_config(key, target, label)
        changed.append(field)
    log_audit(
        AuditAction.BACKUP_RETENTION_CONFIG,
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="backup_retention",
        resource_id="policy",
        details={"changed": changed},
    )
    return success_response(_retention_snapshot(db), message="备份保留策略已更新")


@router.get("/compliance/321", summary="校验备份是否符合 3-2-1 规范")
async def check_backup_321_compliance(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """只读校验：3 份副本（本机/外置/异地）、2 种介质、1 份异地或离线。"""
    from app.services.backup_service import build_backup_321_report

    primary = (get_config("backup_target_dir", "") or "").strip() or str(get_backup_path())
    external = (get_config("backup_external_dir", "") or "").strip()
    offsite = (get_config("backup_offsite_dir", "") or "").strip()
    report = build_backup_321_report(primary, external, offsite)
    return success_response(report, message="成功")


@router.delete("/{filename}", summary="删除指定备份")
async def delete_backup(
    filename: str,
    request: Request,
    db: Session = Depends(get_db),
    operator: str = Depends(_authenticate_backup_delete_request),
):
    """删除指定的备份文件

    同时删除磁盘上的备份文件和数据库中的记录。
    需要管理员权限（或本机内部通道）。
    """

    try:
        svc = get_backup_service(db)
        # 查找匹配文件名的备份
        records = svc.list_backups()
        target = None
        for r in records:
            if r.file_name == filename:
                target = r
                break

        if not target:
            raise HTTPException(status_code=404, detail=f"备份文件 '{filename}' 不存在")

        success = svc.delete_backup(target.backup_id)
        if not success:
            raise HTTPException(status_code=500, detail="删除备份失败")

        logger.info(
            "备份已删除: %s，操作人: %s",
            filename, operator,
        )

        # 立即项（2026-11-01）：删除备份写审计（全库备份的销毁需要可追溯）
        from app.utils.audit_logger import AuditLogger

        AuditLogger.log_safely(
            action="backup_delete",
            user_id=None,
            username=operator,
            resource_type="backup",
            resource_id=filename,
            details={"file_name": filename, "backup_id": target.backup_id},
        )

        return {"success": True, "message": f"备份文件 '{filename}' 已删除"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("删除备份失败: %s", e)
        raise HTTPException(status_code=500, detail="删除备份失败，请稍后重试或联系管理员")


def _resolve_backup_file_path(filename: str) -> str:
    """定位备份文件，返回绝对路径（不存在则 404）。

    备份可能落在两处：管理端配置的外部目标目录（``backup_target_dir``，用于备份到
    U 盘/移动硬盘）或默认备份目录。原实现四个入口（下载/预览/校验/恢复）只查默认
    目录，导致配置目标目录后备份「列表可见，但下载与恢复恒 404」——恰是该功能的核心用途。
    """
    from app.services.system_config_service import get_config
    from app.utils.paths import get_backup_path

    configured = (get_config("backup_target_dir", "") or "").strip()
    candidates = [str(get_backup_path())]
    if configured:
        candidates.insert(0, configured)
    for backup_dir in candidates:
        file_path = os.path.join(backup_dir, filename)
        if not os.path.exists(file_path):
            continue
        # 安全检查：确保路径在备份目录内（防 ../ 逃逸）
        real_path = os.path.realpath(file_path)
        real_dir = os.path.realpath(backup_dir)
        if not (real_path == real_dir or real_path.startswith(real_dir + os.sep)):
            raise HTTPException(status_code=403, detail="禁止访问备份目录外的文件")
        return file_path
    raise HTTPException(status_code=404, detail=f"备份文件 '{filename}' 不存在")


@router.get("/download/{filename}", summary="下载备份文件")
async def download_backup(
    filename: str,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """下载指定的备份文件

    返回备份 ZIP 文件供本地保存或迁移使用。
    需要管理员权限（备份含全库数据）。
    """
    require_superuser(current_user, error_message="仅超级管理员可下载备份文件")

    from fastapi.responses import FileResponse

    file_path = _resolve_backup_file_path(filename)

    logger.info(
        "备份文件下载: %s，操作人: %s",
        filename, getattr(current_user, "username", "unknown"),
    )

    return FileResponse(
        path=file_path,
        filename=filename,
        media_type="application/zip",
    )


@router.get("/preview/{filename}", summary="预览备份包内容")
async def preview_backup(
    filename: str,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """读取备份 ZIP 的文件清单与元信息（backup_info.json），供前端预览弹窗使用。

    返回 {filename, size, files: [{name, size}], meta}；加密/损坏的 ZIP 返回 400。
    需要管理员权限。
    """
    require_superuser(current_user, error_message="仅超级管理员可预览备份")

    import zipfile

    file_path = _resolve_backup_file_path(filename)

    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            files = [
                {"name": info.filename, "size": info.file_size}
                for info in zf.infolist()
            ]
            try:
                meta = _parse_backup_info(read_zip_member(zf, "backup_info.json"))
            except Exception as exc:  # noqa: BLE001 - 兜底但必须留痕
                logger.warning('preview_backup 兜底失败（已降级）: %s', exc, exc_info=True)
                # 无元信息文件或内容加密时降级为空 dict
                meta = {}
    except zipfile.BadZipFile:
        raise HTTPException(status_code=400, detail="备份文件损坏或已加密，无法预览")

    return {
        "success": True,
        "data": {
            "filename": filename,
            "size": os.path.getsize(file_path),
            "files": files,
            "meta": meta,
        },
    }


@router.post("/verify/{filename}", summary="验证备份文件完整性")
async def verify_backup(
    filename: str,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """验证指定备份文件的完整性

    检查 ZIP 文件是否损坏、数据库文件是否可以正常打开、
    以及备份内文件的哈希校验。
    需要管理员权限。
    """
    require_superuser(current_user, error_message="仅超级管理员可验证备份")

    try:
        file_path = _resolve_backup_file_path(filename)

        svc = get_backup_service(db)
        # 校验会做整包 SHA/testzip + integrity_check，数十~数百 MB 时同步执行
        # 会冻结事件循环；与 create/restore 同口径交给线程池。
        result = await run_in_thread(svc.verify_backup, file_path)

        logger.info(
            "备份验证: %s，结果: %s，操作人: %s",
            filename, result.get("status"), getattr(current_user, "username", "unknown"),
        )

        return {"success": True, "data": result}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("验证备份失败: %s", e)
        raise HTTPException(status_code=500, detail="验证备份失败，请稍后重试或联系管理员")


@router.post(
    "/restore",
    summary="从备份恢复系统（覆盖当前数据，兼容旧版备份包）",
    dependencies=[Depends(require_confirm_password)],
)
async def restore_backup(
    request: Request,
    body: RestoreBackupRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """从指定的备份文件恢复系统数据（覆盖当前数据库和上传文件）。

    旧覆盖式恢复入口：兼容历史版本备份包（旧库路径、无 alembic_version、
    无 PII 指纹等），未提供密码时自动尝试本机运行时备份密钥。
    需要超级管理员权限，并需确认当前账号密码。
    「恢复为新空间」见 ``POST /system/spaces/restore``（推荐，不覆盖当前数据）。
    """
    _require_legacy_restore_admin(current_user, "仅超级管理员可恢复备份")

    try:
        file_path = _resolve_backup_file_path(body.filename)

        svc = get_backup_service(db)
        # R19：恢复是比备份更重的同步活（zip 解压 + 覆盖数据库文件 + PRAGMA
        # integrity_check + 上传目录 copytree），且内部 maintenance_window 会
        # **轮询等待在途请求归零**。此前直接跑在事件循环线程上 → 在途计数由
        # async 中间件递减，事件循环被占死时永远降不下来，于是固定空转满 10s
        # 并打 ERROR，随后整个恢复期间全站无响应（登录/健康检查/前端轮询全挂）。
        result = await run_in_thread(
            svc.restore_backup,
            file_path,
            password=_resolve_auto_backup_password(body.password),
            allow_key_mismatch=body.allow_key_mismatch,
            operator=getattr(current_user, "username", "unknown"),
        )

        logger.warning(
            "系统已从备份恢复: %s，操作人: %s",
            body.filename, getattr(current_user, "username", "unknown"),
        )
        # 批次 3（危险操作强制审计）：恢复备份覆盖全库，必须留审计痕迹
        from app.utils.audit_logger import AuditLogger

        AuditLogger.log_safely(
            action="system_restore",
            user_id=getattr(current_user, "id", None),
            username=getattr(current_user, "username", "unknown"),
            resource_type="backup",
            resource_id=body.filename,
            # 只记录可 JSON 序列化的白名单字段：恢复结果里可能含 datetime/指纹，
            # 直接塞进 JSON 列会让审计写入失败（虽被兜底吞掉，但审计就丢了）
            details=_restore_audit_details(body.filename, result),
        )

        # 恢复后建议重启服务以回收 SQLite 连接池
        logger.warning(
            "系统已从备份恢复，建议立即重启应用以回收数据库连接池。"
            "恢复文件: %s，操作人: %s",
            body.filename, getattr(current_user, "username", "unknown"),
        )

        return {
            "success": True,
            "message": "系统恢复成功（建议重启应用以确保数据库连接正确）",
            "data": result,
        }
    except BackupKeyMismatchError as e:
        # 备份来自不同密钥的机器（跨机/重装）：默认拒绝自动恢复。
        # 服务层已写审计（system_restore_key_mismatch），这里只负责 409 语义。
        raise HTTPException(status_code=409, detail=e.message)
    except ValueError as e:
        # 原文可能带本地绝对路径 / 内部结构（2026-10-29 审计，Minor）：只进日志，
        # 响应给固定文案；需要定位时按 traceback 查 app.log。
        logger.warning("恢复备份参数无效: %s", e)
        raise HTTPException(status_code=400, detail="备份包或解密密码无效，请核对后重新选择备份文件")
    except FileNotFoundError as e:
        logger.warning("恢复备份时文件缺失: %s", e)
        raise HTTPException(status_code=404, detail="备份文件不存在或已被移动，请重新选择")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("恢复备份失败: %s", e)
        raise HTTPException(status_code=500, detail="恢复备份失败，请稍后重试或联系管理员")


@router.post(
    "/upload-restore",
    summary="上传备份文件并恢复系统（覆盖当前数据，兼容旧版备份包）",
    dependencies=[Depends(require_confirm_password)],
)
async def upload_and_restore(  # noqa: C901 - 恢复流程多分支校验,拆分风险高
    file: UploadFile = File(...),
    password: Optional[str] = Form(None),
    allow_key_mismatch: bool = Form(
        False,
        description=(
            "备份的 PII 密钥指纹与本机不一致时是否强制恢复（默认 False，"
            "跨机迁移时若确认使用旧密钥才置 true）"
        ),
    ),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """上传备份 ZIP 文件并立即用于恢复系统数据（覆盖当前数据库和上传文件）。

    适用于跨机器迁移/旧版备份恢复场景：支持加密备份（需提供创建备份时设置的
    密码；未提供时自动尝试本机运行时备份密钥）。上传的文件会临时保存到备份
    目录，恢复完成后（含失败路径）自动删除。需要超级管理员权限并确认当前账号密码。
    """
    _require_legacy_restore_admin(current_user, "仅超级管理员可上传恢复备份")

    # W12-T045: 上传恢复前本盘容量预检（备份目录所在盘 <500MB 拒绝，避免写出损坏文件）
    try:
        from app.core.database import check_disk_space
        from app.utils.paths import get_backup_path

        disk = check_disk_space(min_mb=500, path=str(get_backup_path()))
        if not disk.get("sufficient", False):
            raise HTTPException(
                status_code=409,
                detail=f"磁盘剩余空间不足（{disk.get('free_mb', -1)}MB < 500MB），"
                "无法安全接收并恢复备份包",
            )
    except HTTPException:
        raise
    except Exception as _disk_err:  # pragma: no cover - 预检失败不阻断上传
        logger.warning("upload-restore 磁盘预检失败: %s", _disk_err)

    # 安全校验：文件名不得包含路径分隔符，防止路径遍历
    original_name = file.filename or "uploaded_backup.zip"
    if "/" in original_name or "\\" in original_name or ".." in original_name:
        raise HTTPException(status_code=400, detail="非法的文件名")

    # 仅允许 ZIP 文件
    if not original_name.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="仅支持 ZIP 格式的备份文件")

    file_path: Optional[str] = None  # 预初始化，便于异常时清理
    try:
        import time
        import zipfile

        from app.utils.paths import get_backup_path

        backup_dir = str(get_backup_path())
        os.makedirs(backup_dir, exist_ok=True)

        # 使用时间戳前缀避免覆盖已有备份
        safe_name = f"upload_{int(time.time())}_{original_name}"
        file_path = os.path.join(backup_dir, safe_name)

        # 确保最终路径仍在备份目录内
        real_path = os.path.realpath(file_path)
        real_backup_dir = os.path.realpath(backup_dir)
        if not (real_path == real_backup_dir or real_path.startswith(real_backup_dir + os.sep)):
            raise HTTPException(status_code=403, detail="禁止写入备份目录外的路径")

        # 分块流式落盘（避免大备份包整体读入内存导致 OOM），并施加防御性大小上限
        total = 0
        with open(file_path, "wb") as f:
            while True:
                chunk = await file.read(_RESTORE_UPLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_RESTORE_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="备份包超过大小限制（10GB）")
                f.write(chunk)

        logger.info(
            "备份文件已上传: %s (%d bytes)，操作人: %s",
            safe_name, total, getattr(current_user, "username", "unknown"),
        )

        # ── 落盘后校验：拒绝明显无效的备份包（fail fast，避免进入恢复流程） ──
        # 1. 加密备份：必须提供密码（未提供时尝试本机运行时备份密钥）
        with open(file_path, "rb") as _f:
            _head = _f.read(len(BackupService._ENCRYPTED_MARKER))
        if _head == BackupService._ENCRYPTED_MARKER:
            if not password:
                password = _resolve_auto_backup_password(None)
                if not password:
                    raise HTTPException(status_code=400, detail="备份文件已加密，请提供解密密码")
        else:
            # 2. 明文 ZIP：必须是有效 ZIP 且包含数据库文件
            try:
                with zipfile.ZipFile(file_path, "r") as _zf:
                    _names = {n.replace("\\", "/") for n in _zf.namelist()}
            except zipfile.BadZipFile:
                raise HTTPException(status_code=400, detail="上传的文件不是有效的备份包（ZIP 已损坏）")
            # 与服务层 _locate_backup_db 保持一致：历史包可能用不同库名/路径。
            if not (_names & _LEGACY_DB_MEMBERS) and not any(
                n.lower().endswith((".db", ".sqlite", ".sqlite3")) for n in _names
            ):
                raise HTTPException(
                    status_code=400,
                    detail="上传的文件不是有效的备份包（缺少数据库文件）",
                )

        # 调用恢复逻辑（同 /restore：同步重活必须离开事件循环，见上方说明）
        svc = get_backup_service(db)
        result = await run_in_thread(
            svc.restore_backup,
            file_path,
            password=password,
            allow_key_mismatch=allow_key_mismatch,
            operator=getattr(current_user, "username", "unknown"),
        )

        logger.warning(
            "系统已从上传的备份恢复: %s，操作人: %s",
            safe_name, getattr(current_user, "username", "unknown"),
        )

        # 成功路径审计（资源标识用落盘安全名，details 仅白名单字段）
        from app.utils.audit_logger import AuditLogger

        AuditLogger.log_safely(
            action="system_restore",
            user_id=getattr(current_user, "id", None),
            username=getattr(current_user, "username", "unknown"),
            resource_type="backup",
            resource_id=safe_name,
            details=_restore_audit_details(safe_name, result),
        )

        return {
            "success": True,
            "message": "上传恢复成功（建议重启应用以确保数据库连接正确）",
            "data": result,
        }
    except BackupKeyMismatchError as e:
        # 跨机迁移：备份来自不同密钥的机器 → 409（服务层已写审计）。
        # 临时包由 finally 统一清理（与其它失败分支一致）。
        raise HTTPException(status_code=409, detail=e.message)
    except BackupRestoreError as e:
        # 备份包内容损坏/缺库/schema 不支持等：原文只进日志，响应给固定文案，
        # 临时文件由 finally 统一清理（W1 异常细节不出站）。
        logger.warning("上传恢复备份失败（备份包无效）: %s", e)
        raise HTTPException(
            status_code=400,
            detail="备份包已损坏或格式不受支持，请重新选择备份文件",
        )
    except ValueError as e:
        # 解密密码错误/加密包未提供密码等：原文只进日志，响应固定文案
        logger.warning("上传恢复参数无效: %s", e)
        raise HTTPException(
            status_code=400,
            detail="备份包或解密密码无效，请核对后重新选择备份文件",
        )
    except HTTPException:
        # 校验/大小限制/路径逃逸等拒绝分支由 finally 统一清理临时文件
        raise
    except Exception as e:
        logger.error("上传恢复备份失败: %s", e)
        raise HTTPException(status_code=500, detail="上传恢复备份失败，请稍后重试或联系管理员")
    finally:
        # 成功与失败路径统一清理上传临时包（helper 内部判空/不存在跳过/OSError 降级）
        _cleanup_uploaded_file(file_path)
