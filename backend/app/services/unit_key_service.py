"""单位上报包签名密钥生命周期（P1 新边界）。

职责：
- 生成 / 轮换 / 吊销 / 到期判定 / 签名 / 验签；
- 私钥只写本机 ``runtime_secrets.json``（键 ``UNIT_PACKAGE_SIGNING_KEY_<key_id>``），
  不入库、不随包下发；表里只有公钥与生命周期；
- 复用冻结模块 ``app.core.grant_signing`` 的 Ed25519 算法与验签（**只调用，不修改**）。

不变式与验签口径：
- 同一单位同时最多一个 ``active`` 密钥：已有启用密钥时再生成 → 冲突，须走轮换；
- 轮换把旧密钥置 ``retired``（仍可验历史包），新密钥为 ``active``；
- 验签按「签名时间 + 当时有效密钥指纹」判定：``not_before <= signed_at < expires_at``，
  且 ``revoked_at`` 只让**该时刻及之后**签发的包失效 —— 吊销不追溯历史包。
"""

from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, cast

from sqlalchemy.orm import Session

from app.core.account_package_keys import key_fingerprint
from app.core.grant_signing import (
    GrantSigningError,
    derive_public_key,
    generate_keypair,
    sign_payload,
    verify_payload,
)
from app.core.transaction import safe_commit
from app.models.unit import Unit
from app.models.unit_package_key import (
    KEY_STATUS_ACTIVE,
    KEY_STATUS_RETIRED,
    KEY_STATUS_REVOKED,
    UNIT_PACKAGE_KEY_ALGORITHM,
    UnitPackageKey,
)
from app.utils import runtime_secrets
from app.utils.time_utils import as_utc_naive, utcnow_naive

logger = logging.getLogger(__name__)

SECRET_PREFIX = "UNIT_PACKAGE_SIGNING_KEY_"

# 错误码：接口层据此映射 HTTP 状态（not_found→404, conflict→409, 其余→400）
CODE_NOT_FOUND = "not_found"
CODE_CONFLICT = "conflict"
CODE_INVALID = "invalid"


class UnitKeyError(RuntimeError):
    """单位签名密钥不可用 / 状态非法。"""

    def __init__(self, message: str, code: str = CODE_INVALID):
        super().__init__(message)
        self.code = code


def secret_name(key_id: str) -> str:
    """该密钥私钥在本机密钥文件中的键名。"""
    return f"{SECRET_PREFIX}{key_id}"


def _now(now: Optional[datetime]) -> datetime:
    """统一为 naive UTC 时刻（传空取当前时刻）。"""
    return as_utc_naive(now) or utcnow_naive()


def _parse_time(value: Any) -> datetime:
    """把 ``datetime`` / ISO 字符串统一为 naive UTC。"""
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return cast(datetime, as_utc_naive(value))


def _get_unit_or_raise(db: Session, unit_id: int) -> Unit:
    unit = db.query(Unit).filter(Unit.id == unit_id).first()
    if unit is None:
        raise UnitKeyError("单位不存在", CODE_NOT_FOUND)
    return unit


def key_invalid_reason(key: UnitPackageKey, at: datetime) -> Optional[str]:
    """密钥在时刻 ``at`` 不可用的原因；可用返回 ``None``。"""
    ts = _parse_time(at)
    if ts < cast(datetime, key.not_before):
        return "not_yet_valid"
    if key.expires_at is not None and ts >= key.expires_at:
        return "expired"
    if key.revoked_at is not None and ts >= key.revoked_at:
        return "revoked"
    return None


def key_valid_at(key: UnitPackageKey, at: datetime) -> bool:
    """密钥在时刻 ``at`` 是否可用于签名/验签。"""
    return key_invalid_reason(key, at) is None


def list_keys(db: Session, unit_id: int) -> List[UnitPackageKey]:
    """列出某单位全部密钥（按 ID 升序，含历史/已吊销）。"""
    return (
        db.query(UnitPackageKey)
        .filter(UnitPackageKey.unit_id == unit_id)
        .order_by(UnitPackageKey.id.asc())
        .all()
    )


def get_active_key(
    db: Session, unit_id: int, *, now: Optional[datetime] = None
) -> Optional[UnitPackageKey]:
    """取该单位此刻可用的启用密钥（无则 ``None``）。"""
    ts = _now(now)
    rows = (
        db.query(UnitPackageKey)
        .filter(
            UnitPackageKey.unit_id == unit_id,
            UnitPackageKey.status == KEY_STATUS_ACTIVE,
        )
        .order_by(UnitPackageKey.id.desc())
        .all()
    )
    for key in rows:
        if key_valid_at(key, ts):
            return key
    return None


def _validate_valid_days(valid_days: Optional[int]) -> None:
    """有效期天数只接受正整数（省略表示不过期）。"""
    if valid_days is not None and valid_days <= 0:
        raise UnitKeyError("有效期天数必须为正整数")


def _build_new_key(unit_id: int, valid_days: Optional[int], ts: datetime) -> UnitPackageKey:
    """生成密钥对并写入本机私钥，返回尚未入库的模型对象。

    私钥写盘失败直接抛 ``UnitKeyError``，不留下任何密钥记录；调用方再入库。
    落库失败最多留下一条未被引用的本机密钥条目（无副作用），不会出现
    「有记录但签不了名」。
    """
    private_hex, public_hex = generate_keypair()
    key_id = f"uk_{secrets.token_hex(8)}"
    try:
        runtime_secrets.set_secret(secret_name(key_id), private_hex)
    except RuntimeError as exc:
        raise UnitKeyError(f"无法保存本机私钥材料：{exc}") from exc
    return UnitPackageKey(
        unit_id=unit_id,
        key_id=key_id,
        algorithm=UNIT_PACKAGE_KEY_ALGORITHM,
        public_key=public_hex,
        fingerprint=key_fingerprint(public_hex),
        status=KEY_STATUS_ACTIVE,
        not_before=ts,
        expires_at=(ts + timedelta(days=valid_days)) if valid_days is not None else None,
    )


def generate_key(
    db: Session,
    unit_id: int,
    *,
    valid_days: Optional[int] = None,
    now: Optional[datetime] = None,
) -> UnitPackageKey:
    """为单位生成新的启用密钥（同一单位已有启用密钥则冲突）。"""
    _get_unit_or_raise(db, unit_id)
    _validate_valid_days(valid_days)
    existing = (
        db.query(UnitPackageKey)
        .filter(
            UnitPackageKey.unit_id == unit_id,
            UnitPackageKey.status == KEY_STATUS_ACTIVE,
        )
        .first()
    )
    if existing is not None:
        raise UnitKeyError("该单位已有启用密钥，请使用轮换", CODE_CONFLICT)

    key = _build_new_key(unit_id, valid_days, _now(now))
    db.add(key)
    safe_commit(db)
    db.refresh(key)
    return key


def rotate_key(
    db: Session,
    unit_id: int,
    *,
    valid_days: Optional[int] = None,
    now: Optional[datetime] = None,
) -> UnitPackageKey:
    """轮换：当前启用密钥置 ``retired``（仍可验历史包），再生成新的启用密钥。

    先备好新密钥材料，再在同一事务里把旧密钥置 ``retired`` 并写入新密钥：
    参数校验失败、私钥写盘失败或提交失败时旧密钥保持 ``active``，
    不会出现单位没有任何可用密钥的空档。
    """
    _get_unit_or_raise(db, unit_id)
    _validate_valid_days(valid_days)
    ts = _now(now)
    new_key = _build_new_key(unit_id, valid_days, ts)
    actives = (
        db.query(UnitPackageKey)
        .filter(
            UnitPackageKey.unit_id == unit_id,
            UnitPackageKey.status == KEY_STATUS_ACTIVE,
        )
        .all()
    )
    for old in actives:
        old.status = KEY_STATUS_RETIRED
    db.add(new_key)
    safe_commit(db)
    db.refresh(new_key)
    return new_key


def revoke_key(
    db: Session,
    key_id: str,
    *,
    unit_id: Optional[int] = None,
    now: Optional[datetime] = None,
) -> UnitPackageKey:
    """吊销密钥：仅影响吊销时刻及之后签发的包（历史包仍按签名时间验签）。

    传入 ``unit_id`` 时必须同时匹配归属单位：中心端按 URL 里的单位定位密钥，
    不能先按全局 ``key_id`` 吊销再比较归属，否则跨单位请求会误吊销其他单位的密钥。
    """
    query = db.query(UnitPackageKey).filter(UnitPackageKey.key_id == key_id)
    if unit_id is not None:
        query = query.filter(UnitPackageKey.unit_id == unit_id)
    key = query.first()
    if key is None:
        raise UnitKeyError("密钥不存在", CODE_NOT_FOUND)
    if key.status == KEY_STATUS_REVOKED:
        raise UnitKeyError("密钥已吊销", CODE_CONFLICT)
    key.status = KEY_STATUS_REVOKED
    key.revoked_at = _now(now)
    safe_commit(db)
    db.refresh(key)
    return key


def sign_package(
    db: Session,
    key_id: str,
    payload: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """用指定启用密钥签名，返回随包下发的签名头（不含私钥）。"""
    key = db.query(UnitPackageKey).filter(UnitPackageKey.key_id == key_id).first()
    if key is None:
        raise UnitKeyError("密钥不存在", CODE_NOT_FOUND)
    ts = _now(now)
    if key.status != KEY_STATUS_ACTIVE:
        raise UnitKeyError("密钥不是启用状态，无法签名", CODE_CONFLICT)
    reason = key_invalid_reason(key, ts)
    if reason is not None:
        raise UnitKeyError(f"密钥当前不可用（{reason}），无法签名", CODE_CONFLICT)
    private_hex = runtime_secrets.get_secret(secret_name(key_id))
    if not private_hex:
        raise UnitKeyError("本机缺少该密钥的私钥材料", CODE_CONFLICT)
    try:
        derived = derive_public_key(private_hex)
    except GrantSigningError as exc:
        raise UnitKeyError("本机私钥材料非法", CODE_CONFLICT) from exc
    if derived != key.public_key:
        raise UnitKeyError("本机私钥与登记公钥不匹配", CODE_CONFLICT)
    signature = sign_payload(payload, private_hex)
    return {
        "key_id": key.key_id,
        "algorithm": key.algorithm,
        "fingerprint": key.fingerprint,
        "signature": signature,
        "signed_at": ts.isoformat(),
    }


def verify_package(
    db: Session,
    *,
    key_id: str,
    payload: Dict[str, Any],
    signature: str,
    signed_at: Any,
) -> Dict[str, Any]:
    """按「签名时间 + 当时有效密钥指纹」验签。

    返回 ``{"valid": bool, "reason": ...}``；``reason`` ∈
    ``key_not_found`` / ``invalid_signed_at`` / ``not_yet_valid`` / ``expired`` /
    ``revoked`` / ``bad_signature`` / ``ok``。吊销只影响 ``signed_at >= revoked_at`` 的包。
    """
    key = db.query(UnitPackageKey).filter(UnitPackageKey.key_id == key_id).first()
    if key is None:
        return {"valid": False, "reason": "key_not_found"}
    if signed_at is None:
        return {"valid": False, "reason": "invalid_signed_at"}
    try:
        signed_ts = _parse_time(signed_at)
    except (TypeError, ValueError, AttributeError):
        return {"valid": False, "reason": "invalid_signed_at"}
    reason = key_invalid_reason(key, signed_ts)
    if reason is not None:
        return {"valid": False, "reason": reason}
    if not verify_payload(payload, signature, cast(str, key.public_key)):
        return {"valid": False, "reason": "bad_signature"}
    return {
        "valid": True,
        "reason": "ok",
        "key_id": key.key_id,
        "fingerprint": key.fingerprint,
    }
