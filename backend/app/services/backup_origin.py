"""备份包「本机来源认证」：自动接管本机密钥前的来源绑定 / 完整性 / 防篡改校验。

背景：旧覆盖式恢复在跨密钥时会「自动接管」备份包内携带的 PII / Fernet 密钥
（写回本机运行时密钥存储）。若不校验来源，任意伪造/他机/被篡改的备份包都
能让本机换上它携带的密钥，进而影响现场库密文的可读性。本模块给自动接管
加上四道前置条件：

1. **可认证为本机生成**：本机首次需要签名时生成随机 ``installation_id`` 与
   32 字节 HMAC 密钥，保存在数据目录 ``backup-origin.json``（0600）。
2. **来源绑定**：备份创建时把 ``installation_id`` 与随机 ``backup_id`` 写入
   ``backup_info.json`` 的 ``origin_binding``。
3. **完整性**：校验时对 zip 做成员 CRC 校验（``ZipFile.testzip``）——包体任一
   成员损坏即不通过。
4. **防篡改**：``origin_binding.sig`` 是对
   ``{installation_id, backup_id, created_at, key_fingerprint,
   pii_secret_sha256, fernet_key_sha256}`` 的 HMAC-SHA256（密钥即本机 HMAC
   密钥）。改密钥、换指纹、改 ID 都会导致验签失败。

任一条件不满足 → ``verify_backup_origin`` 返回 False，调用方**不得**自动接管
（仍可走显式强制跨密钥恢复，但密钥不会被替换）。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import uuid
import zipfile
import zlib
from pathlib import Path
from typing import Any, Optional, cast

logger = logging.getLogger(__name__)

ORIGIN_FIELD = "origin_binding"
IDENTITY_FILENAME = "backup-origin.json"
_PII_SECRET_FIELD = "pii_key_secret"
_FERNET_FIELD = "fernet_key"
_KEY_FP_FIELD = "key_fingerprint"
_MAX_INFO_BYTES = 1024 * 1024
_READ_ERRORS = (
    OSError,
    EOFError,
    KeyError,
    ValueError,
    zipfile.BadZipFile,
    zipfile.LargeZipFile,
    zlib.error,
)


def _identity_path() -> Path:
    """本机身份文件路径（测试可 monkeypatch 本函数隔离目录）。"""
    from app.utils.paths import get_data_path

    return Path(get_data_path()) / IDENTITY_FILENAME


def _read_identity() -> Optional[dict[str, str]]:
    """只读读取本机身份；文件缺失/损坏返回 None（不创建）。"""
    try:
        raw = _identity_path().read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    installation_id = data.get("installation_id")
    secret = data.get("secret")
    if not isinstance(installation_id, str) or not installation_id.strip():
        return None
    if not isinstance(secret, str):
        return None
    cleaned_secret = secret.strip()
    if len(cleaned_secret) < 32:
        return None
    return {"installation_id": installation_id.strip(), "secret": cleaned_secret}


def get_or_create_identity() -> Optional[dict[str, str]]:
    """读取本机身份；不存在则原子创建（0600）。失败返回 None（不阻断备份创建）。"""
    existing = _read_identity()
    if existing:
        return existing
    path = _identity_path()
    data = {"installation_id": uuid.uuid4().hex, "secret": os.urandom(32).hex()}
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(data), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            logger.warning("设置备份来源身份文件权限失败（继续）", exc_info=True)
        os.replace(tmp, path)
        return data
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        logger.warning("创建本机备份来源身份失败（备份将不带来源签名）", exc_info=True)
        return None


def _sha256_text(value: Any) -> str:
    if not isinstance(value, str) or not value:
        return ""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _sign_payload(
    installation_id: str,
    backup_id: str,
    created_at: str,
    info: dict[str, Any],
) -> bytes:
    """待签名载荷（字段固定、排序、紧凑序列化——创建与校验必须逐字节一致）。"""
    payload = {
        "installation_id": installation_id,
        "backup_id": backup_id,
        "created_at": created_at,
        "key_fingerprint": info.get(_KEY_FP_FIELD) or "",
        "pii_secret_sha256": _sha256_text(info.get(_PII_SECRET_FIELD)),
        "fernet_key_sha256": _sha256_text(info.get(_FERNET_FIELD)),
    }
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _compute_sig(secret: str, payload: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def sign_backup_origin(info: dict[str, Any]) -> None:
    """给 backup_info 写 origin_binding（就地修改）；取不到身份则跳过。"""
    if not isinstance(info, dict):
        return
    identity = get_or_create_identity()
    if not identity:
        return
    backup_id = uuid.uuid4().hex
    created_at = str(info.get("created_at") or "")
    payload = _sign_payload(identity["installation_id"], backup_id, created_at, info)
    info[ORIGIN_FIELD] = {
        "installation_id": identity["installation_id"],
        "backup_id": backup_id,
        "created_at": created_at,
        "sig": _compute_sig(identity["secret"], payload),
    }


def read_backup_info(zip_path: str, *, verify_crc: bool = False) -> Optional[dict[str, Any]]:
    """只读读取备份包内 backup_info.json（限长）；读不到/非 JSON 对象返回 None。"""
    try:
        with zipfile.ZipFile(zip_path, "r") as zipf:
            if verify_crc and zipf.testzip() is not None:
                return None
            # 限长读取：最多读 _MAX_INFO_BYTES + 1 字节即停（不把未声明上限的成员读进内存）
            with zipf.open("backup_info.json") as fp:
                raw = fp.read(_MAX_INFO_BYTES + 1)
            if len(raw) > _MAX_INFO_BYTES:
                return None
        data = json.loads(raw.decode("utf-8"))
    except _READ_ERRORS:
        return None
    return data if isinstance(data, dict) else None


def verify_backup_origin(zip_path: str) -> bool:
    """校验备份包是否可认证为本机生成且来源绑定/完整/未篡改（fail-closed）。"""
    identity = _read_identity()
    if not identity:
        return False
    info = read_backup_info(zip_path, verify_crc=True)
    if not info:
        return False
    binding = info.get(ORIGIN_FIELD)
    if not isinstance(binding, dict):
        return False
    installation_id = binding.get("installation_id")
    backup_id = binding.get("backup_id")
    created_at = binding.get("created_at")
    sig = binding.get("sig")
    parts = [
        v
        for v in (installation_id, backup_id, created_at, sig)
        if isinstance(v, str) and v
    ]
    if len(parts) != 4:
        return False
    iid, bid, created, signature = cast(tuple[str, str, str, str], tuple(parts))
    if not hmac.compare_digest(iid, identity["installation_id"]):
        return False
    payload = _sign_payload(iid, bid, created, info)
    expected = _compute_sig(identity["secret"], payload)
    return hmac.compare_digest(signature, expected)
