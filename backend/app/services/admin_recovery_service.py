"""per-admin 离线恢复密钥服务（本机生成、离线保管、一次性使用）。

- 明文只在生成响应中出现一次，库中仅存 bcrypt 哈希与末 4 位提示；
- 同一管理员同一时刻最多一个 ``active`` 密钥：生成新密钥会把旧密钥置 ``revoked``；
- 校验失败累计达到上限后自动吊销该密钥，避免离线接口被反复猜测；
- 使用成功后密钥置 ``used``，并吊销该账号全部旧令牌、清除锁定状态。
"""

from __future__ import annotations

import re
import secrets
from typing import Optional, Tuple, cast

from sqlalchemy.orm import Session

from app.core.permission_utils import is_admin
from app.core.security import get_password_hash, verify_password
from app.core.transaction import safe_commit
from app.models.admin_recovery_key import (
    RECOVERY_KEY_ACTIVE,
    RECOVERY_KEY_REVOKED,
    RECOVERY_KEY_USED,
    AdminRecoveryKey,
)
from app.models.user import User
from app.utils.time_utils import utcnow

KEY_PREFIX = "MRRS"
KEY_GROUPS = 8
KEY_GROUP_LEN = 4
_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 32 个无歧义字符（去掉 I/O/0/1）
MAX_FAILED_ATTEMPTS = 5
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128
_NON_ALNUM_RE = re.compile(r"[^A-Z0-9]")

CODE_INVALID = "invalid"
CODE_PASSWORD = "invalid_password"
CODE_NOT_FOUND = "not_found"

GENERIC_INVALID_MESSAGE = "恢复密钥不正确或已失效"


class RecoveryKeyError(RuntimeError):
    """离线恢复密钥不可用/校验失败；``code`` 供接口层区分提示文案。"""

    def __init__(self, message: str, code: str = CODE_INVALID):
        super().__init__(message)
        self.code = code


def _generate_plaintext() -> str:
    """生成带格式的一次性离线恢复密钥，如 ``MRRS-XXXX-XXXX-...``。"""
    raw = "".join(secrets.choice(_ALPHABET) for _ in range(KEY_GROUPS * KEY_GROUP_LEN))
    groups = [raw[i : i + KEY_GROUP_LEN] for i in range(0, len(raw), KEY_GROUP_LEN)]
    return f"{KEY_PREFIX}-" + "-".join(groups)


def normalize_recovery_key(value: str) -> str:
    """归一化输入：去分隔符、转大写，并去掉固定前缀 ``MRRS``。"""
    compact = _NON_ALNUM_RE.sub("", (value or "").upper())
    if compact.startswith(KEY_PREFIX):
        return compact[len(KEY_PREFIX) :]
    return compact


def get_active_key(db: Session, user_id: int) -> Optional[AdminRecoveryKey]:
    """取该管理员当前生效（未使用/未吊销）的恢复密钥记录。"""
    return (
        db.query(AdminRecoveryKey)
        .filter(
            AdminRecoveryKey.user_id == user_id,
            AdminRecoveryKey.status == RECOVERY_KEY_ACTIVE,
        )
        .order_by(AdminRecoveryKey.id.desc())
        .first()
    )


def generate_key(db: Session, user: User) -> Tuple[str, AdminRecoveryKey]:
    """为当前管理员生成新的离线恢复密钥；旧的 active 密钥自动作废。"""
    now = utcnow()
    actives = (
        db.query(AdminRecoveryKey)
        .filter(
            AdminRecoveryKey.user_id == user.id,
            AdminRecoveryKey.status == RECOVERY_KEY_ACTIVE,
        )
        .all()
    )
    for old in actives:
        old.status = RECOVERY_KEY_REVOKED
        old.revoked_at = now
    plaintext = _generate_plaintext()
    normalized = normalize_recovery_key(plaintext)
    row = AdminRecoveryKey(
        user_id=user.id,
        username=user.username,
        key_hash=get_password_hash(normalized),
        key_hint=plaintext[-4:],
        status=RECOVERY_KEY_ACTIVE,
    )
    db.add(row)
    safe_commit(db)
    db.refresh(row)
    return plaintext, row


def revoke_active_key(db: Session, user_id: int) -> AdminRecoveryKey:
    """吊销当前生效的恢复密钥；没有生效密钥时抛 not_found。"""
    row = get_active_key(db, user_id)
    if row is None:
        raise RecoveryKeyError("当前没有生效的恢复密钥", CODE_NOT_FOUND)
    row.status = RECOVERY_KEY_REVOKED
    row.revoked_at = utcnow()
    safe_commit(db)
    db.refresh(row)
    return row


def _validate_new_password(new_password: str) -> None:
    if (
        not isinstance(new_password, str)
        or len(new_password) < MIN_PASSWORD_LENGTH
        or len(new_password) > MAX_PASSWORD_LENGTH
    ):
        raise RecoveryKeyError(
            f"新密码长度需为 {MIN_PASSWORD_LENGTH}-{MAX_PASSWORD_LENGTH} 位",
            CODE_PASSWORD,
        )


def _record_failed_attempt(db: Session, row: AdminRecoveryKey) -> None:
    """累计失败次数；达到上限即吊销该密钥。"""
    row.failed_attempts = (row.failed_attempts or 0) + 1
    if row.failed_attempts >= MAX_FAILED_ATTEMPTS:
        row.status = RECOVERY_KEY_REVOKED
        row.revoked_at = utcnow()
    safe_commit(db)


def use_key(db: Session, *, username: str, recovery_key: str, new_password: str) -> User:
    """用离线恢复密钥一次性重置管理员口令。

    无效用户名/非管理员/密钥不匹配统一返回同一提示，避免枚举账号；
    新密码长度不合规在消耗密钥前先校验，不浪费管理员唯一的一次性密钥。
    """
    _validate_new_password(new_password)
    user = db.query(User).filter(User.username == username).first()
    if user is None or not getattr(user, "is_active", True) or not is_admin(user):
        raise RecoveryKeyError(GENERIC_INVALID_MESSAGE)
    row = get_active_key(db, cast(int, user.id))
    if row is None:
        raise RecoveryKeyError(GENERIC_INVALID_MESSAGE)
    if not verify_password(normalize_recovery_key(recovery_key), row.key_hash or ""):
        _record_failed_attempt(db, row)
        raise RecoveryKeyError(GENERIC_INVALID_MESSAGE)
    now = utcnow()
    row.status = RECOVERY_KEY_USED
    row.used_at = now
    user.hashed_password = get_password_hash(new_password)
    user.must_change_password = False
    user.failed_login_count = 0
    user.locked_until = None
    user.revoke_all_tokens()
    safe_commit(db)
    db.refresh(user)
    return user
