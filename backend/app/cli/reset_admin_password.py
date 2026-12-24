"""单机离线超级管理员密码重置（assistance-reset-admin-password）核心逻辑。

设计边界（实施一期 §5.2）
------------------------
* 只操作**默认数据空间**的现有 SQLite 数据库（按 ``DATABASE_URL`` /
  ``app.utils.paths.get_database_path()`` 解析），数据库文件不存在时失败，
  绝不创建空库。
* 由 root 包装脚本（``deploy/kylin/scripts/reset-admin-password.sh``）负责
  加载环境、临时停止/恢复服务、以服务用户降权执行并把暂存口令安装为通知。
  CLI 本身不启动服务、不接触前端/调度器/控制面。
* 目标必须是默认空间超级管理员；未指定 ``--username`` 时默认 ``admin``，
  若存在多个超级管理员账号则列出用户名并失败，要求显式指定。
* 生成 20 位强口令并用 ``hash_password`` 写入；置 ``must_change_password``、
  清锁定计数、``User.revoke_all_tokens()``；不改 ``role`` 与 ``is_active``。
  审计与账号更新处于同一事务，审计失败整体回滚。
* 明文只写入 0600 暂存文件（原子写），不进入 argv、环境变量、日志或标准输出；
  任何失败都返回泛化中文提示，不内插异常原文。
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Sequence, cast

from app.core.config import settings

if TYPE_CHECKING:
    from app.models.user import User

logger = logging.getLogger(__name__)

DEFAULT_ADMIN_USERNAME = "admin"
DEFAULT_SPACE_ID = "default"
RESET_ACTION = "reset_admin_password"
AUDIT_ACTOR = "kylin-reset-tool"
AUDIT_USER_AGENT = "assistance-reset-admin-password"
STAGING_SCHEMA = 1
DEFAULT_STAGING_FILE = "/var/lib/assistance-management-system/reset-password.staging"
_FORBIDDEN_USERNAME_CHARS = frozenset("\r\n\"\\")


class ResetError(RuntimeError):
    """可向运维人员展示的泛化拒绝/失败原因（不包含密码或异常原文）。"""


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _configured_staging_path() -> Path:
    raw = getattr(settings, "RESET_PASSWORD_STAGING_FILE", "") or ""
    if isinstance(raw, str) and raw.strip():
        return Path(raw.strip())
    return Path(DEFAULT_STAGING_FILE)


def _resolve_staging_path(requested: Optional[str]) -> Path:
    """解析暂存路径：只允许固定允许目录下的目标文件，拒绝相对路径/逃逸/符号链接。"""
    configured = _configured_staging_path()
    allowed_dir = configured.parent.resolve()
    candidate_raw = requested if requested else str(configured)
    candidate = Path(candidate_raw)
    if not candidate.is_absolute():
        raise ResetError("暂存文件路径必须是绝对路径")
    resolved = candidate.resolve()
    if resolved.parent != allowed_dir:
        raise ResetError("暂存文件路径不在允许目录内")
    return resolved


def _resolve_database_path() -> Path:
    from app.utils.paths import get_database_path

    db_path = get_database_path()
    if not db_path.is_file():
        raise ResetError("默认数据空间数据库不存在，拒绝创建空库")
    return db_path


def _generate_temporary_password(username: str) -> str:
    from app.core.security import PasswordPolicy, generate_password

    for _ in range(100):
        candidate = generate_password(length=20, exclude_ambiguous=True)
        valid, _message = PasswordPolicy.validate(candidate, username)
        if valid:
            return candidate
    raise ResetError("无法生成符合密码策略的临时密码")


def _is_super_admin(user: object) -> bool:
    from app.core.constants import normalize_role

    return normalize_role(getattr(user, "role", "") or "") == "super_admin" or bool(
        getattr(user, "is_superuser", False)
    )


def _select_target_user(session: object, username_option: Optional[str]) -> "User":
    from app.models.user import User

    users = session.query(User).all()  # type: ignore[attr-defined]
    super_admins = sorted(
        (user for user in users if _is_super_admin(user)),
        key=lambda user: str(getattr(user, "username", "")),
    )
    if username_option is None:
        if len(super_admins) > 1:
            names = ", ".join(str(user.username) for user in super_admins)
            raise ResetError(f"检测到多个超级管理员账号（{names}），请使用 --username 指定目标")
        target_username = DEFAULT_ADMIN_USERNAME
    else:
        target_username = username_option.strip()
        if not target_username:
            raise ResetError("目标用户名不能为空")
    target = next((user for user in users if user.username == target_username), None)
    if target is None:
        raise ResetError(f"用户不存在: {target_username}")
    if not _is_super_admin(target):
        raise ResetError(f"用户 {target_username} 不是超级管理员，拒绝重置")
    if any(char in _FORBIDDEN_USERNAME_CHARS for char in target_username):
        raise ResetError("目标用户名包含不允许的字符，拒绝重置")
    return target


def _build_staging_body(
    *,
    user_id: int,
    username: str,
    nonce: str,
    issued_at: str,
    password: str,
) -> str:
    lines = [
        f"schema={STAGING_SCHEMA}",
        f"space_id={DEFAULT_SPACE_ID}",
        f"user_id={int(user_id)}",
        f"username={username}",
        f"nonce={nonce}",
        f"issued_at={issued_at}",
        f"password={password}",
    ]
    return "\n".join(lines) + "\n"


def _write_staging_temp(staging_path: Path, body: str) -> Path:
    """在目标目录写入 0600 临时文件并 fsync；失败删除临时文件并返回泛化错误。"""
    temp_path: Optional[Path] = None
    try:
        staging_path.parent.mkdir(parents=True, exist_ok=True)
        fd, raw_path = tempfile.mkstemp(
            prefix=f".{staging_path.name}.",
            suffix=".tmp",
            dir=str(staging_path.parent),
        )
        temp_path = Path(raw_path)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, 0o600)
    except OSError as exc:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
        logger.error("写入重置密码暂存文件失败: %s", type(exc).__name__)
        raise ResetError("无法写入密码暂存文件，密码未更改") from None
    return temp_path


def _install_staging(temp_path: Path, staging_path: Path) -> None:
    try:
        os.replace(temp_path, staging_path)
        os.chmod(staging_path, 0o600)
    except OSError as exc:
        temp_path.unlink(missing_ok=True)
        logger.error("安装重置密码暂存文件失败: %s", type(exc).__name__)
        raise ResetError("安装密码暂存文件失败") from None


def _perform_reset(
    db_path: Path,
    staging_path: Path,
    username_option: Optional[str],
    new_password: str,
    nonce: str,
    issued_at: str,
) -> dict:
    """单事务更新账号与审计；暂存临时文件在提交前写入、提交后原子安装。"""
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.orm import Session

    from app.core.audit_chain import compute_payload_hash
    from app.core.security import hash_password
    from app.models.audit import AuditLog

    engine = create_engine(f"sqlite:///{db_path.as_posix()}", connect_args={"timeout": 0.3})
    try:
        with Session(engine) as session:
            try:
                session.execute(text("BEGIN IMMEDIATE"))
            except SQLAlchemyError:
                raise ResetError("数据库正被其他写操作占用（服务可能仍在运行），拒绝重置") from None
            target = _select_target_user(session, username_option)
            was_active = bool(target.is_active)
            target_username = str(target.username)
            target_id = int(cast(int, target.id))
            temp_path = _write_staging_temp(
                staging_path,
                _build_staging_body(
                    user_id=target_id,
                    username=target_username,
                    nonce=nonce,
                    issued_at=issued_at,
                    password=new_password,
                ),
            )
            previous = session.query(AuditLog.payload_hash).order_by(AuditLog.id.desc()).first()
            token_before = target.token_version_safe
            target.hashed_password = hash_password(new_password)
            target.must_change_password = True
            # 与 LockoutService.clear 同语义：清零失败次数并解除锁定；
            # 这里不调用其 safe_commit 以避免审计写入前提前提交。
            target.failed_login_count = 0
            target.locked_until = None
            target.revoke_all_tokens()
            token_after = target.token_version_safe
            audit = AuditLog(
                user_id=None,
                username=AUDIT_ACTOR,
                action=RESET_ACTION,
                resource_type="user",
                resource_id=str(target_id),
                new_value={
                    "target_username": target_username,
                    "space_id": DEFAULT_SPACE_ID,
                    "source": "offline_cli",
                    "token_version_before": token_before,
                    "token_version_after": token_after,
                    "must_change_password": True,
                    "forced_change": True,
                    "was_active": was_active,
                },
                status="success",
                level="warning",
                user_ip=None,
                user_agent=AUDIT_USER_AGENT,
            )
            audit.prev_hash = previous[0] if previous else None
            audit.payload_hash = compute_payload_hash(audit)
            session.add(audit)
            try:
                session.commit()
            except SQLAlchemyError:
                session.rollback()
                temp_path.unlink(missing_ok=True)
                raise ResetError("数据库更新失败，密码未更改") from None
            _install_staging(temp_path, staging_path)
            return {
                "user_id": target_id,
                "username": target_username,
                "token_version_before": token_before,
                "token_version": token_after,
                "audit_prev_hash": audit.prev_hash,
                "was_active": was_active,
                "staging_path": str(staging_path),
            }
    finally:
        engine.dispose()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="assistance-reset-admin-password",
        description="离线重置默认数据空间超级管理员密码（由 root 包装脚本调度）。",
    )
    parser.add_argument(
        "--username",
        default=None,
        help="目标超级管理员用户名；未指定时默认 admin（多超管时必须显式指定）",
    )
    parser.add_argument(
        "--notice-staging",
        default=None,
        dest="notice_staging",
        help="重置口令暂存文件路径（仅允许固定允许目录内）",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        db_path = _resolve_database_path()
        staging_path = _resolve_staging_path(args.notice_staging)
        username_for_policy = (args.username or "").strip() or DEFAULT_ADMIN_USERNAME
        password = _generate_temporary_password(username_for_policy)
        result = _perform_reset(
            db_path,
            staging_path,
            args.username,
            password,
            uuid.uuid4().hex,
            _utc_timestamp(),
        )
        print("超级管理员密码重置成功（离线）")
        print(f"  数据空间: {DEFAULT_SPACE_ID}")
        print(f"  用户名:   {result['username']}")
        print(f"  暂存文件: {result['staging_path']}")
        print(f"  新令牌版本: {result['token_version']}")
        if not result["was_active"]:
            print(
                f"警告: 用户 {result['username']} 已停用（is_active=False），"
                "密码已重置但账号保持停用，请由管理员核实是否启用。",
                file=sys.stderr,
            )
        return 0
    except ResetError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    except Exception:  # noqa: BLE001 - 未预期异常只出泛化提示并记录服务端日志
        logger.error("离线密码重置发生未预期错误", exc_info=True)
        print("错误: 密码重置失败，请检查服务状态与数据目录权限后重试", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover - 由 start.py / 打包入口调用
    raise SystemExit(main())
