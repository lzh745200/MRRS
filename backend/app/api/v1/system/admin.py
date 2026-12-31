"""
系统管理员专用API
提供系统配置、备份恢复、系统监控等功能
"""

# security-audit: exempt data_scope — 超级管理员全局系统管理域（用户/项目/村计数、强制下线、2FA 重置），无组织隔离主体

import logging
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.async_utils import run_in_thread
from app.core.config import settings
from app.core.database import get_db
from app.core.disabled_features import FEATURE_ADMIN_RESTORE, raise_feature_disabled
from app.api.v1.deps import require_confirm_password
from app.core.permission_utils import require_admin, require_superuser
from app.core.response import ok_list, success_response
from app.core.security import get_current_user
from app.core.transaction import safe_commit
from app.models.user import User
from app.services import admin_recovery_service
from app.utils.audit_logger import AuditAction, log_audit
from app.utils.paths import get_backup_directory, get_database_path

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["系统管理"])


def _assert_can_manage_target(db: Session, current_user, target_user, *, action: str) -> None:
    """系统管理域「管理某个用户」的统一前置守卫（提权收敛 + 跨组织可达性）。

    本模块的会话列表 / 强制登出 / 2FA 重置此前只有角色级 ``require_admin``：
    role=admin 但只挂某个部门的账号可以遍历 user_id 操作**他组织**用户，
    也能对 super_admin 账号强制下线或重置第二因子（安全强度降级）。

    复用 ``auth.users`` 的两个既有守卫，保持全系统同一口径：
    - ``_assert_can_manage_super_admin``：非超管不得管理超管账号；
    - ``_assert_user_org_reachable``：非超管要求目标用户组织在自身子树内，
      无组织归属账号 fail-closed（仅超管可管理）。
    """
    from app.api.v1.auth.users import _assert_can_manage_super_admin, _assert_user_org_reachable
    from app.core.space_admin_guard import assert_not_shadow_local_admin
    from app.core.space_context import get_current_space_id

    assert_not_shadow_local_admin(get_current_space_id(), current_user, target_user, action)
    _assert_can_manage_super_admin(current_user, target=target_user)
    _assert_user_org_reachable(db, current_user, target_user, action=action)


# ==================== Pydantic 模型 ====================


class SystemInfo(BaseModel):
    """系统信息"""

    version: str
    database_size: int
    user_count: int
    organization_count: int
    project_count: int
    village_count: int
    uptime: str


class BackupInfo(BaseModel):
    """备份信息"""

    filename: str
    size: int
    created_at: str


class SystemConfig(BaseModel):
    """系统配置"""

    system_name: Optional[str] = None
    max_login_attempts: Optional[int] = None
    session_timeout: Optional[int] = None
    password_expiry_days: Optional[int] = None


# ==================== API 端点 ====================


@router.get("/info", response_model=SystemInfo)
async def get_system_info(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    """获取系统信息"""
    require_admin(current_user, error_message="需要管理员权限")

    db_path = get_database_path()
    db_size = db_path.stat().st_size if db_path.exists() else 0

    # 统计各类数据数量
    from app.models.organization import Organization
    from app.models.project import Project
    from app.models.supported_village import SupportedVillage

    user_count = db.query(User).count()
    org_count = db.query(Organization).count()
    project_count = db.query(Project).filter(Project.is_active == True).count()  # noqa: E712
    village_count = db.query(SupportedVillage).filter(SupportedVillage.is_active.is_(True)).count()

    # 注意：本端点带 response_model=SystemInfo，由 Pydantic 序列化顶层字段，
    # 不能包 data 层（信封化会导致 response_model 校验 500）
    return {
        "version": settings.PROJECT_VERSION,
        "database_size": db_size,
        "user_count": user_count,
        "organization_count": org_count,
        "project_count": project_count,
        "village_count": village_count,
        "uptime": "运行中",
    }


@router.post("/backup")
async def create_backup(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    """创建数据库备份（加密 ZIP，走统一备份服务）。

    历史实现直接用 ``shutil.copy2`` 复制 ``.db`` 主库文件：明文落盘、绕过
    WAL 快照/完整性校验/保留策略，也没有任何审计痕迹（审计报告 2026-10-31
    立即项）。现改为复用 ``BackupService.create_backup``：一致性快照、
    zip CRC + integrity_check 恢复性校验、默认平台密钥加密、保留策略统一收敛，
    并写 ``backup_create`` 审计。返回值字段保持不变（filename/size/created_at），
    前端零调用方无需调整。
    """
    require_superuser(current_user, error_message="仅超级管理员可创建系统备份")

    from app.api.v1.system.backup import _resolve_auto_backup_password
    from app.services.backup_service import BackupService

    try:
        backup_dir = get_backup_directory()
        backup_dir.mkdir(parents=True, exist_ok=True)

        record = await run_in_thread(
            BackupService(db, backup_dir=str(backup_dir)).create_backup,
            description="管理员手工备份",
            include_uploads=True,
            password=_resolve_auto_backup_password(None),
        )

        from app.utils.audit_logger import AuditLogger

        # 审计是附加动作：写失败不得让「备份已成功」变成 500（log_safely 内部留 WARNING）
        AuditLogger.log_safely(
            action="backup_create",
            user_id=getattr(current_user, "id", None),
            username=getattr(current_user, "username", "unknown"),
            resource_type="backup",
            resource_id=record.file_name,
            details={"file_name": record.file_name, "encrypted": True, "source": "system/admin/backup"},
        )

        return success_response(
            data={
                "filename": record.file_name,
                "size": record.file_size,
                "created_at": record.created_at.isoformat() if record.created_at else None,
            },
            message="备份创建成功",
        )
    except HTTPException:
        raise
    except Exception:
        logger.error("创建备份失败", exc_info=True)
        raise HTTPException(status_code=500, detail="备份失败，请稍后重试或联系管理员")


@router.get("/backups")
async def list_backups(current_user=Depends(get_current_user)):
    """获取备份列表"""
    require_admin(current_user, error_message="需要管理员权限")

    backup_dir = get_backup_directory()

    if not backup_dir.exists():
        return ok_list([], 0)

    backups = []
    for backup_file in backup_dir.glob("backup_*.db"):
        stat = backup_file.stat()
        backups.append(
            {
                "filename": backup_file.name,
                "size": stat.st_size,
                "created_at": datetime.fromtimestamp(stat.st_mtime).isoformat(),
            }
        )

    # 按创建时间倒序排序
    backups.sort(key=lambda x: x["created_at"], reverse=True)

    return ok_list(backups, len(backups))


@router.post("/restore", deprecated=True)
async def restore_backup(
    filename: str = Query(..., description="备份文件名（该端点已停用，仅保留参数以给出明确错误）"),
    current_user=Depends(get_current_user),
):
    """【已停用，恒返回 403 + 中文说明并写审计】旧的管理员直连恢复端点。

    历史实现直接 ``shutil.copy2(backup_path, db_path)`` 覆盖数据库文件，绕过：

    - 维护窗口（``maintenance_window()``：恢复期间写请求不拦截、在途请求不收敛）；
    - 备份包完整性与 schema 版本校验（不同版本库覆盖后可能起不来）；
    - 备份 PII 密钥指纹闸门（可把不同密钥机器的老库覆盖进来，令 9 列 AES-SIV
      密文永久不可解，且用户毫无感知）。

    前端零调用（全仓仅旧测试在用），故不保留兼容分支，直接下线并给出替代路径；
    保留路由与 ``require_admin`` 是为了让未认证/非管理员仍然先拿到 401/403，
    而不是把"端点已停用"泄露给未授权调用方。

    正规入口：``POST /api/v1/system/backup/restore``（或上传恢复
    ``POST /api/v1/system/backup/upload-restore``）。
    """
    require_admin(current_user, error_message="需要管理员权限")

    raise_feature_disabled(
        None,
        FEATURE_ADMIN_RESTORE,
        "该端点已停用，请使用 备份管理 → 恢复备份（带维护窗口/完整性/密钥指纹校验）",
        current_user=current_user,
    )


@router.delete("/backups/{filename}")
async def delete_backup(filename: str, current_user=Depends(get_current_user)):
    """删除备份文件"""
    require_superuser(current_user, error_message="仅超级管理员可删除备份")

    # 安全检查：防止路径遍历攻击
    if ".." in filename or "/" in filename or "\\" in filename or filename.startswith("."):
        raise HTTPException(status_code=400, detail="无效的文件名")

    backup_dir = get_backup_directory()
    backup_path = backup_dir / filename

    # 确保文件在实际备份目录内（防御：realpath 检查）
    if not str(backup_path.resolve()).startswith(str(backup_dir.resolve())):
        raise HTTPException(status_code=400, detail="无效的文件名")

    try:
        backup_path.unlink()
        return success_response(message="备份删除成功")
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="备份文件不存在")
    except Exception:  # pragma: no cover - 未知异常兜底：业务分支未列明的意外异常统一转 500，正常路径不可达
        raise HTTPException(status_code=500, detail="删除失败，请稍后重试或联系管理员")


@router.get("/config")
async def get_system_config(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    """获取系统配置（从 system_configs 表读取，回退到默认值）"""
    require_admin(current_user, error_message="需要管理员权限")

    from app.services.system_config_service import SystemConfigService

    svc = SystemConfigService(db)
    return success_response(
        data={
            "system_name": svc.get("system_name", "帮扶管理信息系统"),
            # svc.get(key, default) 保留两参数调用契约（兼容 mock）；
            # 额外用 ``or`` 防御配置值显式为 None 时 int(None) 抛 TypeError。
            "max_login_attempts": int(svc.get("max_login_attempts", "5") or "5"),
            "session_timeout": int(svc.get("session_timeout", "480") or "480"),
            "password_expiry_days": int(svc.get("password_expiry_days", "90") or "90"),
        },
    )


@router.put("/config")
async def update_system_config(
    config: SystemConfig,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """更新系统配置（持久化到 system_configs 表）"""
    require_superuser(current_user, error_message="仅超级管理员可修改系统配置")

    from app.services.system_config_service import SystemConfigService

    svc = SystemConfigService(db)

    if config.system_name is not None:
        svc.set("system_name", config.system_name, "系统名称")
    if config.max_login_attempts is not None:
        svc.set("max_login_attempts", config.max_login_attempts, "最大登录尝试次数")
    if config.session_timeout is not None:
        svc.set("session_timeout", config.session_timeout, "会话超时时间（分钟）")
    if config.password_expiry_days is not None:
        svc.set("password_expiry_days", config.password_expiry_days, "密码过期天数")

    import logging as _logging

    _logging.getLogger(__name__).info(
        f"系统配置已更新，操作人: {getattr(current_user, 'username', None) or '未知用户'}"
    )
    return success_response(message="系统配置更新成功")


@router.post("/clear-cache")
async def clear_cache(current_user=Depends(get_current_user)):
    """清理系统缓存"""
    require_admin(current_user, error_message="需要管理员权限")

    try:
        from app.core.cache import cache_manager

        # CacheManager.clear 是 async 协程包装 —— 不 await 等于缓存从未清理
        await cache_manager.clear()

        # 清除各模块独立的 diskcache 实例
        try:
            from app.api.v1.data.data.dashboard import invalidate_dashboard_cache

            invalidate_dashboard_cache()
        except Exception as e:  # pragma: no cover - 纯加速层：缓存读写失败不影响业务正确性
            logger.warning("清理 dashboard 缓存失败: %s", e)

        try:
            from app.api.v1.map import invalidate_map_cache

            invalidate_map_cache()
        except Exception as e:  # pragma: no cover - 纯加速层：缓存读写失败不影响业务正确性
            logger.warning("清理 map 缓存失败: %s", e)

        return success_response(message="缓存清理成功")
    except Exception:
        logger.exception("缓存清理失败")
        raise HTTPException(status_code=500, detail="清理失败，请稍后重试或联系管理员")


@router.get("/logs")
async def get_system_logs(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    current_user=Depends(get_current_user),
):
    """获取系统日志"""
    require_admin(current_user, error_message="需要管理员权限")

    log_file = Path(settings.LOG_FILE)
    if not log_file.exists():
        return ok_list([], 0)

    try:
        from collections import deque

        # 使用 deque 高效读取最后 N 行，避免加载整个文件到内存
        max_lines_needed = page * page_size
        with open(log_file, "r", encoding="utf-8") as f:
            # 只保留需要的行数，自动丢弃更早的行
            recent_lines = deque(f, maxlen=max_lines_needed)

        # 转换为列表并倒序（最新的在前）
        lines = list(recent_lines)
        lines.reverse()

        # 分页
        start = (page - 1) * page_size
        end = start + page_size
        page_lines = lines[start:end]

        # 获取总行数（需要完整扫描，但不加载到内存）
        with open(log_file, "r", encoding="utf-8") as f:
            total_lines = sum(1 for _ in f)

        return ok_list(
            [{"line": line.strip()} for line in page_lines],
            total_lines,
            page=page,
            page_size=page_size,
        )
    except Exception:  # pragma: no cover - 未知异常兜底：业务分支未列明的意外异常统一转 500，正常路径不可达
        raise HTTPException(status_code=500, detail="读取日志失败，请稍后重试或联系管理员")


@router.post("/db-optimize", summary="一键数据库优化")
def optimize_database(
    current_user=Depends(get_current_user),
):
    """执行 WAL checkpoint + PRAGMA optimize，返回优化前后空间对比。

    同步端点：FastAPI 会放到线程池执行；async 端点里做 WAL checkpoint /
    PRAGMA optimize 会阻塞事件循环（库大时可达数秒）。连接用 closing 保证
    异常路径也释放。
    """
    require_admin(current_user, error_message="仅管理员可执行数据库优化")
    import os
    import sqlite3
    from contextlib import closing
    from urllib.parse import unquote
    from app.core.database import engine

    db_url = str(engine.url)
    if not db_url.startswith("sqlite"):
        raise HTTPException(status_code=400, detail="仅支持 SQLite 数据库")

    # 提取文件路径：sqlite:///path/to/db, sqlite://path, sqlite:path
    if ":///" in db_url:
        db_path = db_url.split(":///", 1)[1]
    elif "://" in db_url:
        db_path = db_url.split("://", 1)[1]
    elif ":" in db_url:
        db_path = db_url.split(":", 1)[1]
    else:
        db_path = db_url

    # :memory: 不支持文件级优化
    if db_path == ":memory:" or db_path.startswith(":memory"):
        raise HTTPException(status_code=400, detail="内存数据库不支持文件优化")

    # 解码 URL 编码字符（空格、中文路径等）
    db_path = unquote(db_path)

    # 兼容修正：`sqlite://<posix-abs>` 双斜杠变体在解析时会吞掉绝对路径的
    # 首个 "/"（如 sqlite:///tmp/x 落入 "://" 分支得到 "tmp/x"）。
    # 以相对路径不存在而补 "/" 后存在为准，恢复真实绝对路径（Windows 不受影响）。
    if not os.path.exists(db_path):
        candidate = "/" + db_path.lstrip("/")
        if os.path.exists(candidate):
            db_path = candidate

    if not os.path.exists(db_path):
        raise HTTPException(status_code=404, detail="数据库文件不存在")

    size_before = os.path.getsize(db_path)
    with closing(sqlite3.connect(db_path)) as conn:
        cursor = conn.cursor()
        cursor.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        cursor.execute("PRAGMA optimize")
    size_after = os.path.getsize(db_path)

    saved = size_before - size_after
    return success_response(
        message=f"优化完成，{'释放' if saved >= 0 else '增加'} {abs(saved) / 1024:.1f} KB",
        size_before_kb=round(size_before / 1024, 1),
        size_after_kb=round(size_after / 1024, 1),
        saved_kb=round(saved / 1024, 1),
    )


# ==================== 用户会话管理 ====================


@router.get("/users/{user_id}/sessions")
async def list_user_sessions(
    user_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """查看用户活跃会话（基于 token 黑名单反向推断）"""
    require_admin(current_user, error_message="仅管理员可查看用户会话")
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    # H4 补口（跨组织越权读取）：会话列表含会话标识（可用于精确吊销）与登录设备信息，
    # 原实现只有角色级 require_admin —— 部门级管理员可遍历 user_id 检视他组织用户会话。
    _assert_can_manage_target(db, current_user, user, action="查看该用户会话")

    # 安全获取黑名单计数：优先用内存计数，失败时回退到 DB 查询
    try:
        from app.core.token_blacklist import count as blacklist_count_fn
        blacklisted = blacklist_count_fn()
    except Exception as exc:  # noqa: BLE001 - 兜底但必须留痕
        logger.warning('list_user_sessions 兜底失败（已降级）: %s', exc, exc_info=True)
        try:
            from app.models.token_blacklist import TokenBlacklist
            blacklisted = db.query(TokenBlacklist).count()
        except Exception as exc:  # noqa: BLE001 - 兜底但必须留痕
            logger.warning('list_user_sessions 兜底失败（已降级）: %s', exc, exc_info=True)
            blacklisted = 0

    # 2026-10-14：user_sessions 表上线后返回真实活跃会话
    # （此前只能返回 sessions:[]，会话区与"强制登出"不可达）。
    from app.services.session_service import list_active_sessions

    sessions = list_active_sessions(db, user_id)
    return success_response(data={
        "user_id": user_id,
        "username": user.username,
        "blacklisted_tokens": blacklisted,
        "sessions": [s.to_dict() for s in sessions],
    })


@router.post("/users/{user_id}/sessions/{session_id}/revoke")
async def revoke_user_session(
    user_id: int,
    session_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """强制登出用户。

    2026-10-14 起支持**按会话精确吊销**：session_id 命中 user_sessions 表时，
    只吊销该会话（access/refresh 的 jti 一并进黑名单），不影响该用户其它设备；
    未命中（历史登录/未登记会话）则退回原有"递增 token_version 全量踢下线"语义。
    """
    require_admin(current_user, error_message="仅管理员可强制登出用户")
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    # 提权收敛 + 跨组织守卫：强制登出可中断他人业务，部门级管理员不得对
    # 超级管理员或他组织用户执行（否则可定向踢下线关键岗位）。
    _assert_can_manage_target(db, current_user, user, action="强制登出该用户")

    from app.services.session_service import get_session, revoke_session

    session = get_session(db, user_id, session_id)
    if session is not None:
        revoke_session(
            db,
            session,
            operator_id=getattr(current_user, "id", None),
            reason="admin_force_logout",
        )
        logger.info(
            "管理员 %s 精确吊销用户 %s 的会话 #%s", current_user.username, user.username, session.id
        )
        return success_response(message=f"已强制登出用户 {user.username} 的该会话")

    # 未登记会话（历史登录）：递增 token_version 使该用户全部现存 token 立即失效
    # （get_current_user 的版本校验拦截）。
    try:
        setattr(user, "token_version", (getattr(user, "token_version", 0) or 0) + 1)
        # safe_commit 失败时已在其内部 rollback（见 app/core/transaction.py），
        # 此处再调 db.rollback() 属重复回滚（session 幂等无害但语义冗余）——
        # 移除以免与 safe_commit 的单一回滚职责重叠。
        safe_commit(db)
    except Exception as e:
        logger.error("强制下线失败（token_version 递增）: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="强制登出失败，请稍后重试")

    if session_id and session_id.count(".") == 2:
        from app.core.token_manager import revoke_token

        revoke_token(session_id, reason="admin_force_logout")

    logger.info("管理员 %s 强制登出用户 %s (session: %s)", current_user.username, user.username, session_id)
    return success_response(message=f"已强制登出用户 {user.username}")


@router.post("/users/{user_id}/two-factor/reset")
async def reset_user_two_factor(
    user_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """重置用户双因素认证"""
    require_admin(current_user, error_message="仅管理员可重置双因素认证")
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    # 重置 2FA = 关闭他人第二因子（安全强度降级），必须与 users.py 的
    # admin-reset-password 同口径：超管账号仅超管可动，且目标须在自身组织子树内。
    _assert_can_manage_target(db, current_user, user, action="重置该用户双因素认证")

    from app.models.two_factor_auth import TwoFactorAuth

    tfa = db.query(TwoFactorAuth).filter(TwoFactorAuth.user_id == user_id).first()
    if tfa:
        tfa.enabled = False
        tfa.secret_key = ""
        tfa.backup_codes = None
        tfa.verified_at = None
        safe_commit(db)
        logger.info("管理员 %s 重置用户 %s 的双因素认证", current_user.username, user.username)
        return success_response(message=f"已重置用户 {user.username} 的双因素认证")

    return success_response(message=f"用户 {user.username} 未启用双因素认证，无需重置")


# ── P1：per-admin 离线恢复密钥（生成 / 查看状态 / 吊销） ──────────────────────


@router.get("/recovery-key")
async def get_admin_recovery_key(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """查看当前管理员是否已有生效的离线恢复密钥（只返回末 4 位提示）。"""
    require_admin(current_user, error_message="仅管理员可查看离线恢复密钥状态")
    active = admin_recovery_service.get_active_key(db, current_user.id)
    return success_response(
        {
            "active": bool(active),
            "key": active.to_dict() if active else None,
        },
        message="成功",
    )


@router.post("/recovery-key")
async def create_admin_recovery_key(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
    _confirm=Depends(require_confirm_password),
):
    """生成 per-admin 离线恢复密钥（明文只返回本次；需当前密码二次确认）。"""
    require_admin(current_user, error_message="仅管理员可生成离线恢复密钥")
    plaintext, row = admin_recovery_service.generate_key(db, current_user)
    log_audit(
        AuditAction.ADMIN_RECOVERY_KEY_GENERATE,
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="admin_recovery_key",
        resource_id=str(row.id),
        details={"key_hint": row.key_hint},
    )
    return success_response(
        {
            "recovery_key": plaintext,
            "key_hint": row.key_hint,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "message": "恢复密钥仅显示一次，请离线妥善保管；使用一次后即失效",
        },
        message="离线恢复密钥已生成",
    )


@router.delete("/recovery-key")
async def delete_admin_recovery_key(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
    _confirm=Depends(require_confirm_password),
):
    """吊销当前管理员生效的离线恢复密钥。"""
    require_admin(current_user, error_message="仅管理员可吊销离线恢复密钥")
    try:
        row = admin_recovery_service.revoke_active_key(db, current_user.id)
    except admin_recovery_service.RecoveryKeyError as exc:
        status_code = 404 if exc.code == admin_recovery_service.CODE_NOT_FOUND else 400
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc
    log_audit(
        AuditAction.ADMIN_RECOVERY_KEY_REVOKE,
        user_id=getattr(current_user, "id", None),
        username=getattr(current_user, "username", None),
        resource_type="admin_recovery_key",
        resource_id=str(row.id),
        details={"key_hint": row.key_hint},
    )
    return success_response(row.to_dict(), message="离线恢复密钥已吊销")
