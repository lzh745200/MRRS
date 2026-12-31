"""P1 上报包（.mrpack v2）校验、版本化与幂等回执。

本模块是中心/基层新边界的包级服务：包以原始 zip 文件为权威载体，只在
``report_packages`` 保存元数据和状态，不将包内行展开到旧业务表。所有
校验失败抛 :class:`ReportPackageError`，调用方不落任何业务记录。
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, cast

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.account_package_keys import key_fingerprint
from app.core.grant_signing import verify_payload
from app.models.report_package import (
    REPORT_PACKAGE_SCHEMA_VERSION,
    REPORT_PACKAGE_TYPE,
    REPORT_RECEIPT_RESULTS,
    ReportPackage,
    ReportReceipt,
)
from app.models.unit import Unit, UnitGrant
from app.models.unit_package_key import UnitPackageKey
from app.services import unit_key_service
from app.services.system_config_service import get_config, set_config
from app.services.unit_key_service import UnitKeyError
from app.utils.paths import get_runtime_exports_path
from app.utils.upload_helper import read_zip_member

logger = logging.getLogger(__name__)

MAX_PACKAGE_BYTES = 128 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 256 * 1024 * 1024
MAX_ZIP_MEMBERS = 512

# 回执包（.rcpt）远小于上报包：仅含一份 JSON、签名与校验和
RECEIPT_SCHEMA_VERSION = "1.0"
RECEIPT_PACKAGE_TYPE = "receipt"
MAX_RECEIPT_BYTES = 1024 * 1024
MAX_RECEIPT_UNCOMPRESSED_BYTES = 2 * 1024 * 1024
MAX_RECEIPT_MEMBERS = 16
RECEIPT_REQUIRED_MEMBERS = ("receipt.json", "checksums.sha256", "signature.ed25519")
RECEIPT_ALLOWED_MEMBERS = frozenset(RECEIPT_REQUIRED_MEMBERS) | {"README.txt"}
TRUSTED_CENTER_KEYS_CONFIG_KEY = "trusted_center_keys"

CODE_INVALID = "invalid_package"
CODE_TAMPER = "package_tamper"
CODE_CONFLICT = "package_conflict"
CODE_FORBIDDEN = "package_forbidden"
CODE_NOT_FOUND = "package_not_found"
CODE_STATE = "invalid_state"
CODE_KEY = "signing_key_unavailable"
CODE_KEY_UNTRUSTED = "center_key_untrusted"

_PERIOD_RE = re.compile(r"^\d{4}(?:-(?:0[1-9]|1[0-2]))?$")
_UNIT_CODE_RE = re.compile(r"^\d{6}$")
_FORM_KEY_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_DATA_FILE_RE = re.compile(r"^data/form_([A-Za-z0-9_]{1,64})\.jsonl$")
_CHECKSUM_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?([^\s].*)$")
_STATIC_MEMBERS = frozenset(
    {"manifest.json", "checksums.sha256", "signature.ed25519", "README.txt"}
)


class ReportPackageError(Exception):
    """上报包服务错误；``code`` 供接口层映射 400/403/404/409。"""

    def __init__(self, message: str, code: str = CODE_INVALID):
        super().__init__(message)
        self.code = code


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _fail(message: str, code: str = CODE_INVALID) -> ReportPackageError:
    return ReportPackageError(message, code)


def canonical_json_bytes(value: Any) -> bytes:
    """规范化 JSON 字节：排序键、紧凑分隔符、UTF-8。"""
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _reject_json_constant(token: str) -> Any:
    """拒绝 NaN / Infinity 等非标准 JSON 常量。"""
    raise ValueError(f"non-finite JSON constant: {token}")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """拒绝重复键，避免签名规范化时产生键值歧义。"""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _loads_strict(text: str) -> Any:
    """严格 JSON 解析：禁止非有限数与重复键。"""
    return json.loads(
        text,
        parse_constant=_reject_json_constant,
        object_pairs_hook=_reject_duplicate_keys,
    )


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _remove_file_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("清理上报包残片失败: %s", path, exc_info=True)


def _ensure_output_dir(path: Path) -> None:
    """创建上报包输出目录；不可用时转业务错误而非 500。"""
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise _fail("上报包输出目录不可用，请检查导出目录权限或磁盘空间", CODE_STATE) from exc


def _write_package_file(path: Path, raw: bytes) -> None:
    try:
        path.write_bytes(raw)
    except OSError as exc:
        _remove_file_quietly(path)
        raise _fail("上报包落盘失败，请检查导出目录权限或磁盘空间", CODE_STATE) from exc


def _commit_or_cleanup(db: Session, path: Path, conflict_message: str) -> None:
    """提交上报包记录；失败时回滚并清理已落盘文件。"""
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        _remove_file_quietly(path)
        raise _fail(conflict_message, CODE_CONFLICT) from exc
    except SQLAlchemyError:
        db.rollback()
        _remove_file_quietly(path)
        raise


def _parse_iso(value: Any) -> datetime:
    if not isinstance(value, str) or not value:
        raise ValueError("时间戳必须是非空 ISO-8601 字符串")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("时间戳必须带时区")
    return parsed.astimezone(timezone.utc)


def _check_member_name(name: str) -> None:
    if not name or name.startswith("/") or "\\" in name or "\x00" in name:
        raise _fail(f"包内文件名非法：{name!r}")
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise _fail(f"包内文件名存在路径穿越风险：{name!r}")
    if name in _STATIC_MEMBERS:
        return
    if not _DATA_FILE_RE.fullmatch(name):
        raise _fail(f"包内存在未允许的文件：{name!r}")


def _validate_manifest(manifest: Any) -> dict:  # noqa: C901 - 逐字段协议校验，集中一处便于审计
    if not isinstance(manifest, dict):
        raise _fail("manifest.json 必须是 JSON 对象")
    if manifest.get("schema_version") != REPORT_PACKAGE_SCHEMA_VERSION:
        raise _fail("不支持的 manifest schema_version（仅接受 2.0）")
    if manifest.get("package_type") != REPORT_PACKAGE_TYPE:
        raise _fail("package_type 必须为 report")

    package_id = manifest.get("package_id")
    try:
        parsed_uuid = uuid.UUID(str(package_id))
    except (ValueError, TypeError, AttributeError) as exc:
        raise _fail("package_id 必须是 UUID v4") from exc
    if parsed_uuid.version != 4 or str(parsed_uuid) != package_id:
        raise _fail("package_id 必须是规范小写 UUID v4")

    unit_code = manifest.get("unit_code")
    if not isinstance(unit_code, str) or not _UNIT_CODE_RE.fullmatch(unit_code):
        raise _fail("unit_code 必须是 6 位数字单位编码")
    if not isinstance(manifest.get("unit_name"), str) or not manifest["unit_name"].strip():
        raise _fail("unit_name 必须是非空字符串")
    if not isinstance(manifest.get("period"), str) or not _PERIOD_RE.fullmatch(manifest["period"]):
        raise _fail("period 必须为 YYYY 或 YYYY-MM")

    seq = manifest.get("seq")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
        raise _fail("seq 必须是 >=1 的整数")
    base_id = manifest.get("base_package_id")
    if base_id is not None and (not isinstance(base_id, str) or not base_id.strip()):
        raise _fail("base_package_id 必须为空或非空字符串")
    try:
        _parse_iso(manifest.get("created_at"))
    except (TypeError, ValueError) as exc:
        raise _fail("created_at 必须是带时区的 ISO-8601 时间") from exc
    if not isinstance(manifest.get("app_version"), str) or not manifest["app_version"].strip():
        raise _fail("app_version 必须是非空字符串")

    record_count = manifest.get("record_count")
    if isinstance(record_count, bool) or not isinstance(record_count, int) or record_count < 0:
        raise _fail("record_count 必须是 >=0 的整数")
    form_keys = manifest.get("form_keys")
    if not isinstance(form_keys, list) or not form_keys:
        raise _fail("form_keys 必须是非空列表")
    if any(
        not isinstance(key, str) or not _FORM_KEY_RE.fullmatch(key) for key in form_keys
    ):
        raise _fail("form_keys 含非法表单编码")
    if len(set(form_keys)) != len(form_keys):
        raise _fail("form_keys 不可重复")

    files = manifest.get("files")
    if not isinstance(files, list) or len(files) != len(form_keys):
        raise _fail("files 必须与 form_keys 一一对应")
    expected_names = {f"data/form_{key}.jsonl" for key in form_keys}
    seen_names: set[str] = set()
    total_rows = 0
    for item in files:
        if not isinstance(item, dict):
            raise _fail("files 项必须是对象")
        name = item.get("name")
        digest = item.get("sha256")
        rows = item.get("rows")
        if not isinstance(name, str) or name not in expected_names or name in seen_names:
            raise _fail("files[].name 非预期、缺失或重复")
        if not isinstance(digest, str) or not _HEX64_RE.fullmatch(digest):
            raise _fail("files[].sha256 必须是 64 位十六进制")
        if isinstance(rows, bool) or not isinstance(rows, int) or rows < 0:
            raise _fail("files[].rows 必须是 >=0 的整数")
        seen_names.add(name)
        total_rows += rows
    if total_rows != record_count:
        raise _fail("record_count 与 files[].rows 合计不一致")
    signer = manifest.get("signer_key_id")
    if not isinstance(signer, str) or not signer.strip():
        raise _fail("signer_key_id 必须是非空字符串")
    return manifest


def _read_zip(raw: bytes) -> dict[str, bytes]:
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        raise _fail("上报包为空")
    if len(raw) > MAX_PACKAGE_BYTES:
        raise _fail("上报包超过大小上限")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_MEMBERS:
                raise _fail("上报包成员数量超出上限")
            declared_total = 0
            read_total = 0
            members: dict[str, bytes] = {}
            for info in infos:
                _check_member_name(info.filename)
                if info.is_dir() or info.filename in members:
                    raise _fail("上报包含目录项或重复成员")
                if info.flag_bits & 0x1:
                    raise _fail("不支持加密 zip 成员")
                declared_total += info.file_size
                if declared_total > MAX_UNCOMPRESSED_BYTES:
                    raise _fail("上报包解压后大小超出上限")
                try:
                    content = read_zip_member(
                        zf, info.filename, max_bytes=MAX_UNCOMPRESSED_BYTES - read_total
                    )
                except HTTPException as exc:
                    raise _fail("上报包解压后大小超出上限") from exc
                read_total += len(content)
                members[info.filename] = content
    except ReportPackageError:
        raise
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        OSError,
        RuntimeError,
        ValueError,
        NotImplementedError,
        EOFError,
    ) as exc:
        raise _fail("无法读取上报包 zip") from exc
    for required in ("manifest.json", "checksums.sha256", "signature.ed25519"):
        if required not in members:
            raise _fail(f"上报包缺少 {required}")
    return members


def _parse_checksums(raw: bytes) -> dict[str, str]:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _fail("checksums.sha256 不是 UTF-8") from exc
    parsed: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        match = _CHECKSUM_LINE_RE.fullmatch(line.strip())
        if match is None:
            raise _fail("checksums.sha256 格式非法")
        digest, name = match.group(1).lower(), match.group(2)
        if name in parsed:
            raise _fail("checksums.sha256 存在重复路径")
        parsed[name] = digest
    return parsed


def _parse_signature(raw: bytes) -> dict:
    try:
        value = _loads_strict(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise _fail("signature.ed25519 不是有效 JSON") from exc
    if not isinstance(value, dict):
        raise _fail("signature.ed25519 必须是签名对象")
    for field in ("key_id", "signature", "signed_at"):
        if not isinstance(value.get(field), str) or not value[field]:
            raise _fail("signature.ed25519 缺少字段")
    return value


def _parse_package_structure(raw: bytes) -> dict:
    """解包并校验 manifest / 签名头结构（不含数据库验签与摘要校验）。

    按设计口径，调用方应先基于本结构完成数据库验签，再做 checksums 与
    数据内容校验；``parse_package`` 则把两步顺序串联，供纯解析场景使用。
    """
    members = _read_zip(raw)
    try:
        manifest = _validate_manifest(_loads_strict(members["manifest.json"].decode("utf-8")))
    except (UnicodeDecodeError, ValueError) as exc:
        raise _fail("manifest.json 不是有效 UTF-8 JSON") from exc
    signature = _parse_signature(members["signature.ed25519"])
    if signature["key_id"] != manifest["signer_key_id"]:
        raise _fail("签名 key_id 与 manifest.signer_key_id 不一致")
    return {
        "members": members,
        "manifest": manifest,
        "signature": signature,
        "sha256": _sha256(raw),
    }


def _validate_package_payload(parsed: dict) -> dict:  # noqa: C901 - 完整性校验分支多，集中一处便于审计
    """校验 checksums 与各数据文件内容；失败整包拒绝。"""
    members = parsed["members"]
    manifest = parsed["manifest"]
    signature = parsed["signature"]

    checksums = _parse_checksums(members["checksums.sha256"])
    expected = {"manifest.json"} | {item["name"] for item in manifest["files"]}
    if set(checksums) != expected:
        raise _fail("checksums.sha256 未覆盖且仅覆盖 manifest 与全部 data 文件")
    static_extra = {"checksums.sha256", "signature.ed25519", "README.txt"}
    extra_members = set(members) - expected - static_extra
    if extra_members:
        raise _fail(f"上报包存在未声明文件：{sorted(extra_members)[0]}")
    for name in expected:
        if name not in members:
            raise _fail(f"上报包缺少 {name}")
        if checksums[name] != _sha256(members[name]):
            raise _fail(f"checksums.sha256 校验失败：{name}")
    for item in manifest["files"]:
        if item["sha256"].lower() != checksums[item["name"]]:
            raise _fail(f"manifest 中文件摘要不一致：{item['name']}")

    data: dict[str, list[dict]] = {}
    for item in manifest["files"]:
        key = _DATA_FILE_RE.fullmatch(item["name"]).group(1)  # type: ignore[union-attr]
        try:
            text = members[item["name"]].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _fail(f"{item['name']} 不是 UTF-8") from exc
        rows: list[dict] = []
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                row = _loads_strict(line)
            except ValueError as exc:
                raise _fail(f"{item['name']} 不是有效 JSONL") from exc
            if not isinstance(row, dict):
                raise _fail(f"{item['name']} 每行必须是 JSON 对象")
            rows.append(row)
        if len(rows) != item["rows"]:
            raise _fail(f"{item['name']} 记录行数与 manifest 不一致")
        data[key] = rows
    return {
        "manifest": manifest,
        "signature": signature,
        "data": data,
        "sha256": parsed["sha256"],
    }


def parse_package(raw: bytes) -> dict:
    """解析并做包级结构与内容校验（不含数据库验签）。"""
    return _validate_package_payload(_parse_package_structure(raw))


def _verify_signature_and_grants(db: Session, parsed: dict) -> tuple[Unit, UnitPackageKey]:
    manifest = parsed["manifest"]
    sig = parsed["signature"]
    # signed_at 位于 signature.ed25519，本身不在 Ed25519 签名对象（manifest）内。
    # 若直接把它交给密钥有效期判定，持有旧私钥者可改写 signed_at 绕过吊销时间。
    # 导出端始终以同一时刻写入 manifest.created_at 与 signed_at，因此强制二者一致；
    # created_at 在签名覆盖范围内，可用来锚定「签发时间」。
    try:
        signed_at = _parse_iso(sig["signed_at"])
    except ValueError as exc:
        raise _fail("签名时间格式非法", CODE_INVALID) from exc
    if signed_at != _parse_iso(manifest["created_at"]):
        raise _fail("签名时间与 manifest.created_at 不一致", CODE_INVALID)
    unit = db.query(Unit).filter(Unit.unit_code == manifest["unit_code"]).first()
    if unit is None:
        raise _fail("上报单位不存在", CODE_FORBIDDEN)
    if unit.status != "active":
        raise _fail("上报单位已停用", CODE_FORBIDDEN)
    key = (
        db.query(UnitPackageKey)
        .filter(UnitPackageKey.key_id == manifest["signer_key_id"])
        .first()
    )
    if key is None or key.unit_id != unit.id:
        raise _fail("签名密钥不存在或不属于该单位", CODE_FORBIDDEN)
    result = unit_key_service.verify_package(
        db,
        key_id=cast(str, key.key_id),
        payload=manifest,
        signature=sig["signature"],
        signed_at=sig["signed_at"],
    )
    if not result.get("valid"):
        raise _fail(f"签名校验失败：{result.get('reason', 'bad_signature')}", CODE_FORBIDDEN)
    grants = {
        row.form_code: row.grant_level
        for row in db.query(UnitGrant).filter(UnitGrant.unit_id == unit.id).all()
    }
    for key_name in manifest["form_keys"]:
        if grants.get(key_name) != "edit":
            raise _fail(f"未获该表单的 edit 授权：{key_name}", CODE_FORBIDDEN)
    return unit, key


def _get_or_raise(db: Session, package_id: str) -> ReportPackage:
    pkg = db.query(ReportPackage).filter(ReportPackage.package_id == package_id).first()
    if pkg is None and str(package_id).isdigit():
        pkg = db.query(ReportPackage).filter(ReportPackage.id == int(package_id)).first()
    if pkg is None:
        raise _fail("上报包不存在", CODE_NOT_FOUND)
    return pkg


def _reset_receipt_artifacts(receipt: ReportReceipt) -> None:
    """回执结果/文案变化时清空签名文件与确认状态，等待中心重新签发与基层重确认。"""
    receipt.acknowledged_at = None
    receipt.acknowledged_by = None
    receipt.receipt_id = None
    receipt.receipt_file_path = None
    receipt.receipt_sha256 = None
    receipt.receipt_signer_key_id = None
    receipt.receipt_signer_fingerprint = None
    receipt.receipt_signed_at = None
    receipt.center_code = None


def _receipt_for(db: Session, package: ReportPackage, result: str, message: str) -> ReportReceipt:
    receipt = db.query(ReportReceipt).filter(ReportReceipt.package_id == package.package_id).first()
    if receipt is None:
        receipt = ReportReceipt(
            package_id=package.package_id,
            unit_id=package.unit_id,
            unit_code=package.unit_code,
            period=package.period,
            seq=package.seq,
            result=result,
            message=message,
        )
        db.add(receipt)
    else:
        changed = receipt.result != result or (receipt.message or "") != (message or "")
        receipt.result = result
        receipt.message = message
        if changed:
            _reset_receipt_artifacts(receipt)
    package.error_summary = None if result in ("accepted", "archived") else package.error_summary
    return receipt


def import_package(
    db: Session, raw: bytes, *, actor_id: Optional[int] = None
) -> tuple[ReportPackage, bool]:
    """解析、验签并接收入库；返回 (记录, 是否幂等命中既有包)。

    顺序：manifest 结构预校验 → 幂等/篡改判定 → 单位验签与授权 → checksums
    与数据内容校验（设计口径「先验签，再校验 checksums，再校验数据内容」）。
    """
    staged = _parse_package_structure(raw)
    manifest = staged["manifest"]
    existing = db.query(ReportPackage).filter(ReportPackage.package_id == manifest["package_id"]).first()
    if existing is not None:
        if existing.sha256 == staged["sha256"]:
            return existing, True
        logger.warning("上报包篡改检测：package_id=%s", manifest["package_id"])
        raise _fail("相同 package_id 的内容发生变化（篡改）", CODE_TAMPER)
    unit, key = _verify_signature_and_grants(db, staged)
    parsed = _validate_package_payload(staged)
    same_seq = (
        db.query(ReportPackage)
        .filter(
            ReportPackage.unit_id == unit.id,
            ReportPackage.period == manifest["period"],
            ReportPackage.seq == manifest["seq"],
        )
        .first()
    )
    if same_seq is not None:
        raise _fail("同单位同周期同 seq 已存在其他包，须人工裁决", CODE_CONFLICT)
    base_id = manifest.get("base_package_id")
    if base_id:
        base = db.query(ReportPackage).filter(ReportPackage.package_id == base_id).first()
        if base is None or base.unit_id != unit.id or base.period != manifest["period"]:
            raise _fail("base_package_id 基线不存在或不属于同单位同周期")
        if base.seq >= manifest["seq"]:
            raise _fail("增量包基线序号必须小于当前 seq")

    out_dir = get_runtime_exports_path("report_packages")
    _ensure_output_dir(out_dir)
    file_path = out_dir / f"{manifest['package_id']}.mrpack"
    _write_package_file(file_path, raw)
    pkg = ReportPackage(
        package_id=manifest["package_id"],
        unit_id=unit.id,
        unit_code=unit.unit_code,
        period=manifest["period"],
        seq=manifest["seq"],
        schema_version=manifest["schema_version"],
        package_type=manifest["package_type"],
        file_path=str(file_path),
        file_size=len(raw),
        sha256=parsed["sha256"],
        signature=parsed["signature"]["signature"],
        signer_key_id=key.key_id,
        record_count=manifest["record_count"],
        manifest_json=canonical_json_bytes(manifest).decode("utf-8"),
        base_package_id=base_id,
        status="received",
        received_at=_utcnow(),
        received_by=actor_id,
    )
    db.add(pkg)
    _commit_or_cleanup(db, file_path, "上报包已存在或同单位同周期同 seq 冲突")
    db.refresh(pkg)
    return pkg, False


def _reject_package(db: Session, pkg: ReportPackage, message: str) -> None:
    pkg.status = "rejected"
    pkg.error_summary = message
    db.commit()


def validate_package(db: Session, package_id: str, *, actor_id: Optional[int] = None) -> ReportPackage:
    """对已接收包再次核验并进入 validated；核验失败标 rejected 并抛错。"""
    pkg = _get_or_raise(db, package_id)
    if pkg.status == "validated":
        return pkg
    if pkg.status != "received":
        raise _fail("仅 received 状态可校验", CODE_STATE)
    path = Path(cast(str, pkg.file_path))
    try:
        if path.stat().st_size > MAX_PACKAGE_BYTES:
            raise _fail("落盘包内容与接收记录不一致", CODE_TAMPER)
        raw = path.read_bytes()
    except OSError as exc:
        message = "落盘包文件不可读或已丢失"
        logger.error("上报包落盘文件不可读：package_id=%s", pkg.package_id)
        _reject_package(db, pkg, message)
        raise _fail(message, CODE_STATE) from exc
    except ReportPackageError as exc:
        _reject_package(db, pkg, str(exc))
        raise
    try:
        staged = _parse_package_structure(raw)
        if staged["sha256"] != pkg.sha256 or staged["manifest"]["package_id"] != pkg.package_id:
            logger.warning("上报包落盘内容与接收记录不一致：package_id=%s", pkg.package_id)
            raise _fail("落盘包内容与接收记录不一致", CODE_TAMPER)
        _verify_signature_and_grants(db, staged)
        _validate_package_payload(staged)
    except ReportPackageError as exc:
        _reject_package(db, pkg, str(exc))
        raise
    pkg.status = "validated"
    pkg.validated_at = _utcnow()
    pkg.error_summary = None
    db.commit()
    db.refresh(pkg)
    return pkg


def commit_package(db: Session, package_id: str, *, actor_id: Optional[int] = None) -> ReportPackage:
    """提交已校验包；旧版本 superseded，迟到旧 seq 只归档不覆盖。"""
    pkg = _get_or_raise(db, package_id)
    if pkg.status in ("committed", "archived"):
        return pkg
    if pkg.status != "validated":
        raise _fail("仅 validated 状态可提交", CODE_STATE)
    max_seq = (
        db.query(ReportPackage.seq)
        .filter(
            ReportPackage.unit_id == pkg.unit_id,
            ReportPackage.period == pkg.period,
            ReportPackage.id != pkg.id,
            ReportPackage.status.in_(("committed", "superseded")),
        )
        .order_by(ReportPackage.seq.desc())
        .first()
    )
    if max_seq is not None and max_seq[0] > pkg.seq:
        pkg.status = "archived"
        _receipt_for(db, pkg, "archived", "迟到旧序号包已归档，不覆盖当前汇总")
        db.commit()
        db.refresh(pkg)
        return pkg
    previous = (
        db.query(ReportPackage)
        .filter(
            ReportPackage.unit_id == pkg.unit_id,
            ReportPackage.period == pkg.period,
            ReportPackage.status == "committed",
        )
        .all()
    )
    for old in previous:
        old.status = "superseded"
    pkg.status = "committed"
    pkg.committed_at = _utcnow()
    pkg.committed_by = actor_id
    _receipt_for(db, pkg, "accepted", "上报包已提交并接收")
    db.commit()
    db.refresh(pkg)
    return pkg


def revoke_package(db: Session, package_id: str, *, actor_id: Optional[int] = None) -> ReportPackage:
    """撤回已提交包并恢复上一提交版本；不物理删除。"""
    pkg = _get_or_raise(db, package_id)
    if pkg.status != "committed":
        raise _fail("仅 committed 状态可撤回", CODE_STATE)
    pkg.status = "revoked"
    pkg.revoked_at = _utcnow()
    pkg.revoked_by = actor_id
    previous = (
        db.query(ReportPackage)
        .filter(
            ReportPackage.unit_id == pkg.unit_id,
            ReportPackage.period == pkg.period,
            ReportPackage.seq < pkg.seq,
            ReportPackage.status == "superseded",
        )
        .order_by(ReportPackage.seq.desc())
        .first()
    )
    if previous is not None:
        previous.status = "committed"
    _receipt_for(db, pkg, "revoked", "上报包已撤回，已恢复上一提交版本")
    db.commit()
    db.refresh(pkg)
    return pkg


def list_packages(
    db: Session,
    *,
    unit_id: Optional[int] = None,
    unit_code: Optional[str] = None,
    status: Optional[str] = None,
    period: Optional[str] = None,
) -> list[ReportPackage]:
    query = db.query(ReportPackage)
    if unit_id is not None:
        query = query.filter(ReportPackage.unit_id == unit_id)
    if unit_code:
        query = query.filter(ReportPackage.unit_code == unit_code)
    if status:
        query = query.filter(ReportPackage.status == status)
    if period:
        query = query.filter(ReportPackage.period == period)
    return query.order_by(
        ReportPackage.unit_id, ReportPackage.period.desc(), ReportPackage.seq.desc()
    ).all()


def get_package_file_for_download(
    db: Session, package_id: str, *, unit_id: Optional[int] = None
) -> tuple[Path, str]:
    """取可下载的原包路径与文件名（校验存在性、单位归属与目录边界）。

    ``unit_id`` 非空时只允许下载该单位的包（基层越权不泄露存在性，统一 not_found）；
    文件必须位于当前空间导出目录 ``report_packages`` 内，防数据库被改指向任意文件。
    """
    pkg = _get_or_raise(db, package_id)
    if unit_id is not None and pkg.unit_id != unit_id:
        raise _fail("上报包不存在", CODE_NOT_FOUND)
    raw_path = pkg.file_path
    if not raw_path:
        raise _fail("上报包文件不存在或已被清理", CODE_NOT_FOUND)
    path = Path(raw_path).resolve()
    base_dir = get_runtime_exports_path("report_packages").resolve()
    try:
        path.relative_to(base_dir)
    except ValueError as exc:
        raise _fail("上报包文件路径不合法", CODE_STATE) from exc
    if not path.is_file():
        raise _fail("上报包文件不存在或已被清理", CODE_NOT_FOUND)
    return path, path.name


def _validate_export_inputs(
    db: Session,
    unit: Unit,
    period: str,
    seq: int,
    form_data: dict[str, list[dict]],
    base_package_id: Optional[str],
) -> list[str]:
    if not isinstance(period, str) or not _PERIOD_RE.fullmatch(period):
        raise _fail("period 必须为 YYYY 或 YYYY-MM")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
        raise _fail("seq 必须是 >=1 的整数")
    if not isinstance(form_data, dict) or not form_data:
        raise _fail("form_data 必须是非空的对象")
    if any(not isinstance(key, str) or not _FORM_KEY_RE.fullmatch(key) for key in form_data):
        raise _fail("form_data 含非法表单编码")
    if base_package_id is not None and (
        not isinstance(base_package_id, str) or not base_package_id.strip()
    ):
        raise _fail("base_package_id 必须为空或非空字符串")
    grants = {
        row.form_code: row.grant_level
        for row in db.query(UnitGrant).filter(UnitGrant.unit_id == unit.id).all()
    }
    form_keys = sorted(form_data)
    for form_key in form_keys:
        if grants.get(form_key) != "edit":
            raise _fail(f"未获该表单的 edit 授权：{form_key}", CODE_FORBIDDEN)
        rows = form_data[form_key]
        if not isinstance(rows, list) or any(not isinstance(item, dict) for item in rows):
            raise _fail(f"{form_key} 的记录必须是 JSON 对象列表")
    same_seq = (
        db.query(ReportPackage)
        .filter(
            ReportPackage.unit_id == unit.id,
            ReportPackage.period == period,
            ReportPackage.seq == seq,
        )
        .first()
    )
    if same_seq is not None:
        raise _fail("同单位同周期同 seq 的上报包已存在", CODE_CONFLICT)
    if base_package_id:
        base = db.query(ReportPackage).filter(ReportPackage.package_id == base_package_id).first()
        if (
            base is None
            or base.unit_id != unit.id
            or base.period != period
            or cast(int, base.seq) >= seq
        ):
            raise _fail("base_package_id 基线不存在或不属于同单位同周期的较早版本")
    return form_keys


def export_unit_package(  # noqa: C901 - 导出前多段边界校验，保持顺序可见
    db: Session,
    *,
    unit_id: int,
    period: str,
    seq: int,
    form_data: dict[str, list[dict]],
    base_package_id: Optional[str] = None,
    app_version: str,
    now: Optional[datetime] = None,
) -> ReportPackage:
    """基层导出 .mrpack；使用本单位 active 私钥签 manifest。"""
    unit = db.query(Unit).filter(Unit.id == unit_id).first()
    if unit is None:
        raise _fail("单位不存在", CODE_NOT_FOUND)
    if unit.status != "active":
        raise _fail("单位已停用，不能导出", CODE_FORBIDDEN)
    if not isinstance(unit.unit_code, str) or not _UNIT_CODE_RE.fullmatch(unit.unit_code):
        raise _fail("单位编码必须为 6 位数字，无法生成上报包", CODE_INVALID)
    if not isinstance(unit.name, str) or not unit.name.strip():
        raise _fail("单位名称不能为空，无法生成上报包", CODE_INVALID)
    if not isinstance(app_version, str) or not app_version.strip():
        raise _fail("app_version 必须是非空字符串")
    form_keys = _validate_export_inputs(db, unit, period, seq, form_data, base_package_id)
    now_value = now or _utcnow()
    if now_value.tzinfo is None:
        now_value = now_value.replace(tzinfo=timezone.utc)
    created = now_value.astimezone(timezone.utc)
    try:
        active_key = unit_key_service.get_active_key(db, cast(int, unit.id), now=created)
    except UnitKeyError as exc:
        raise _fail(f"读取签名密钥失败：{exc}", CODE_KEY) from exc
    if active_key is None:
        raise _fail("本单位没有可用的启用签名密钥，请先由单位管理员生成", CODE_KEY)
    package_id = str(uuid.uuid4())
    files: list[dict] = []
    data_blobs: dict[str, bytes] = {}
    total_rows = 0
    for form_key in form_keys:
        rows = form_data[form_key]
        try:
            body = b"".join(canonical_json_bytes(row) + b"\n" for row in rows)
        except (TypeError, ValueError) as exc:
            raise _fail(f"{form_key} 的记录无法序列化为规范 JSON") from exc
        name = f"data/form_{form_key}.jsonl"
        data_blobs[name] = body
        files.append({"name": name, "sha256": _sha256(body), "rows": len(rows)})
        total_rows += len(rows)
    if sum(len(blob) for blob in data_blobs.values()) > MAX_UNCOMPRESSED_BYTES:
        raise _fail("上报包解压后大小超出上限")
    manifest = {
        "schema_version": REPORT_PACKAGE_SCHEMA_VERSION,
        "package_id": package_id,
        "package_type": REPORT_PACKAGE_TYPE,
        "unit_code": unit.unit_code,
        "unit_name": unit.name,
        "period": period,
        "seq": seq,
        "base_package_id": base_package_id,
        "created_at": created.isoformat(),
        "app_version": app_version,
        "record_count": total_rows,
        "form_keys": form_keys,
        "files": files,
        "signer_key_id": active_key.key_id,
    }
    try:
        signature = unit_key_service.sign_package(
            db, cast(str, active_key.key_id), manifest, now=created
        )
    except UnitKeyError as exc:
        raise _fail(f"签名失败：{exc}", CODE_KEY) from exc
    # unit_key_service 的签名头 signed_at 为 naive UTC 文本，而 manifest.created_at
    # 为带时区的 UTC 文本；同一时刻统一为带时区格式，保证导入端「签名时间与
    # manifest.created_at 一致」的绑定校验对导出包成立。
    signature["signed_at"] = created.isoformat()
    manifest_bytes = canonical_json_bytes(manifest)
    checksum_lines = [f"{_sha256(manifest_bytes)}  manifest.json"]
    checksum_lines.extend(
        f"{_sha256(data_blobs[item['name']])}  {item['name']}" for item in files
    )
    checksum_bytes = ("\n".join(checksum_lines) + "\n").encode("utf-8")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", manifest_bytes)
        for item in files:
            zf.writestr(item["name"], data_blobs[item["name"]])
        zf.writestr("checksums.sha256", checksum_bytes)
        zf.writestr("signature.ed25519", canonical_json_bytes(signature))
        zf.writestr("README.txt", "MRRS report package (.mrpack) v2\n")
    raw = buf.getvalue()
    if len(raw) > MAX_PACKAGE_BYTES:
        raise _fail("上报包超过大小上限")
    out_dir = get_runtime_exports_path("report_packages")
    _ensure_output_dir(out_dir)
    file_path = out_dir / f"{unit.unit_code}_{period}_{seq}_{package_id[:8]}.mrpack"
    _write_package_file(file_path, raw)
    pkg = ReportPackage(
        package_id=package_id,
        unit_id=unit.id,
        unit_code=unit.unit_code,
        period=period,
        seq=seq,
        file_path=str(file_path),
        file_size=len(raw),
        sha256=_sha256(raw),
        signature=signature["signature"],
        signer_key_id=active_key.key_id,
        record_count=total_rows,
        manifest_json=manifest_bytes.decode("utf-8"),
        base_package_id=base_package_id,
        status="received",
    )
    db.add(pkg)
    _commit_or_cleanup(db, file_path, "同单位同周期同 seq 的上报包已存在")
    db.refresh(pkg)
    return pkg


# ── 回执包（.rcpt）：中心签名导出 + 基层验签导入 ─────────────────────────────


def _load_trusted_center_keys() -> dict[str, dict[str, str]]:
    """读取本机已信任的汇总中心回执签名公钥指纹（按 center_code → key_id → 指纹）。"""
    raw = get_config(TRUSTED_CENTER_KEYS_CONFIG_KEY, "") or ""
    if not raw:
        return {}
    try:
        data = _loads_strict(raw)
    except ValueError:
        logger.warning("已信任中心签名公钥配置不是有效 JSON，按空处理")
        return {}
    if not isinstance(data, dict):
        return {}
    registry: dict[str, dict[str, str]] = {}
    for center_code, keys in data.items():
        if not isinstance(center_code, str) or not isinstance(keys, dict):
            continue
        valid = {
            key_id: fp
            for key_id, fp in keys.items()
            if isinstance(key_id, str) and isinstance(fp, str)
        }
        if valid:
            registry[center_code] = valid
    return registry


def _save_trusted_center_keys(registry: dict[str, dict[str, str]]) -> None:
    set_config(
        TRUSTED_CENTER_KEYS_CONFIG_KEY,
        json.dumps(registry, ensure_ascii=False, sort_keys=True),
        "已信任的汇总中心回执签名公钥指纹",
    )


def _is_canonical_uuid4(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = uuid.UUID(value)
    except (ValueError, TypeError, AttributeError):
        return False
    return parsed.version == 4 and str(parsed) == value


def _validate_receipt_doc(doc: Any) -> dict:
    """校验 receipt.json 协议字段（签发/导入共用口径）。"""
    if not isinstance(doc, dict):
        raise _fail("receipt.json 必须是 JSON 对象")
    if doc.get("schema_version") != RECEIPT_SCHEMA_VERSION:
        raise _fail("不支持的 receipt schema_version（仅接受 1.0）")
    if doc.get("package_type") != RECEIPT_PACKAGE_TYPE:
        raise _fail("package_type 必须为 receipt")
    if not _is_canonical_uuid4(doc.get("receipt_id")):
        raise _fail("receipt_id 必须是规范小写 UUID v4")
    if not _is_canonical_uuid4(doc.get("package_id")):
        raise _fail("package_id 必须是规范小写 UUID v4")
    package_sha = doc.get("package_sha256")
    if not isinstance(package_sha, str) or not _HEX64_RE.fullmatch(package_sha):
        raise _fail("package_sha256 必须是 64 位十六进制")
    unit_code = doc.get("unit_code")
    if not isinstance(unit_code, str) or not _UNIT_CODE_RE.fullmatch(unit_code):
        raise _fail("unit_code 必须是 6 位数字单位编码")
    center_code = doc.get("center_code")
    if not isinstance(center_code, str) or not center_code.strip() or len(center_code) > 64:
        raise _fail("center_code 必须是非空字符串")
    period = doc.get("period")
    if not isinstance(period, str) or not _PERIOD_RE.fullmatch(period):
        raise _fail("period 必须为 YYYY 或 YYYY-MM")
    seq = doc.get("seq")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
        raise _fail("seq 必须是 >=1 的整数")
    if doc.get("result") not in REPORT_RECEIPT_RESULTS:
        raise _fail("result 必须是 accepted / archived / revoked")
    if not isinstance(doc.get("message"), str):
        raise _fail("message 必须是字符串")
    try:
        _parse_iso(doc.get("issued_at"))
    except (TypeError, ValueError) as exc:
        raise _fail("issued_at 必须是带时区的 ISO-8601 时间") from exc
    signer = doc.get("signer_key_id")
    if not isinstance(signer, str) or not signer.strip():
        raise _fail("signer_key_id 必须是非空字符串")
    return doc


def _validate_receipt_signature(signature: dict, doc: dict) -> None:
    """签名头与回执正文绑定：key_id 一致、signed_at 与 issued_at 同刻。"""
    if signature["key_id"] != doc["signer_key_id"]:
        raise _fail("签名 key_id 与回执 signer_key_id 不一致")
    try:
        signed_at = _parse_iso(signature["signed_at"])
    except ValueError as exc:
        raise _fail("签名时间格式非法") from exc
    if signed_at != _parse_iso(doc["issued_at"]):
        raise _fail("签名时间与回执 issued_at 不一致")


def _read_receipt_zip(raw: bytes) -> dict[str, bytes]:
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        raise _fail("回执包为空")
    if len(raw) > MAX_RECEIPT_BYTES:
        raise _fail("回执包超过大小上限")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_RECEIPT_MEMBERS:
                raise _fail("回执包成员数量超出上限")
            declared = 0
            read_total = 0
            members: dict[str, bytes] = {}
            for info in infos:
                name = info.filename
                if name not in RECEIPT_ALLOWED_MEMBERS or info.is_dir() or name in members:
                    raise _fail(f"回执包包含未允许的文件：{name!r}")
                if info.flag_bits & 0x1:
                    raise _fail("不支持加密 zip 成员")
                declared += info.file_size
                if declared > MAX_RECEIPT_UNCOMPRESSED_BYTES:
                    raise _fail("回执包解压后大小超出上限")
                try:
                    content = read_zip_member(
                        zf, name, max_bytes=MAX_RECEIPT_UNCOMPRESSED_BYTES - read_total
                    )
                except HTTPException as exc:
                    raise _fail("回执包解压后大小超出上限") from exc
                read_total += len(content)
                members[name] = content
    except ReportPackageError:
        raise
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        OSError,
        RuntimeError,
        ValueError,
        NotImplementedError,
        EOFError,
    ) as exc:
        raise _fail("无法读取回执包 zip") from exc
    for required in RECEIPT_REQUIRED_MEMBERS:
        if required not in members:
            raise _fail(f"回执包缺少 {required}")
    return members


def _parse_receipt_payload(members: dict[str, bytes]) -> dict:
    try:
        doc = _loads_strict(members["receipt.json"].decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise _fail("回执 receipt.json 不是有效 JSON") from exc
    _validate_receipt_doc(doc)
    checksums = _parse_checksums(members["checksums.sha256"])
    if set(checksums) != {"receipt.json"}:
        raise _fail("回执 checksums.sha256 必须仅覆盖 receipt.json")
    if checksums["receipt.json"] != _sha256(members["receipt.json"]):
        raise _fail("回执 checksums.sha256 校验失败：receipt.json")
    signature = _parse_signature(members["signature.ed25519"])
    _validate_receipt_signature(signature, doc)
    public_key = signature.get("public_key")
    fingerprint = signature.get("fingerprint")
    if not isinstance(public_key, str) or not _HEX64_RE.fullmatch(public_key):
        raise _fail("回执签名缺少合法公钥")
    if not isinstance(fingerprint, str) or not fingerprint:
        raise _fail("回执签名缺少公钥指纹")
    if key_fingerprint(public_key) != fingerprint:
        raise _fail("回执签名公钥与指纹不一致", CODE_TAMPER)
    if not verify_payload(doc, signature["signature"], public_key):
        raise _fail("回执签名校验失败", CODE_FORBIDDEN)
    return {"receipt": doc, "signature": signature}


def parse_receipt_package(raw: bytes) -> dict:
    """解析并校验 .rcpt 回执包（结构、摘要、指纹与 Ed25519 签名）。"""
    members = _read_receipt_zip(raw)
    parsed = _parse_receipt_payload(members)
    parsed["sha256"] = _sha256(raw)
    return parsed


def _ensure_center_key_trusted(
    center_code: str, key_id: str, fingerprint: str, *, trust_center_key: bool
) -> bool:
    """校验中心签名公钥信任状态；首次信任需调用方显式 trust_center_key=true。

    同一 key_id 在任何中心下出现不同指纹一律按篡改拒绝；返回是否本次新增信任。
    """
    registry = _load_trusted_center_keys()
    for keys in registry.values():
        known_fp = keys.get(key_id)
        if known_fp is not None and known_fp != fingerprint:
            raise _fail("中心签名公钥指纹不一致（疑似篡改）", CODE_TAMPER)
    if key_id in registry.get(center_code, {}):
        return False
    if not trust_center_key:
        raise ReportPackageError(
            f"尚未信任该汇总中心签名密钥（center_code={center_code}, key_id={key_id}, "
            f"fingerprint={fingerprint}）；请带外核对指纹后以 trust_center_key=true 重新导入",
            CODE_KEY_UNTRUSTED,
        )
    registry.setdefault(center_code, {})[key_id] = fingerprint
    _save_trusted_center_keys(registry)
    return True


def _resolve_center_unit(db: Session, center_unit_id: int) -> Unit:
    center = db.query(Unit).filter(Unit.id == center_unit_id).first()
    if center is None or center.unit_type != "center":
        raise _fail("汇总中心单位不存在", CODE_NOT_FOUND)
    if center.status != "active":
        raise _fail("汇总中心单位已停用", CODE_FORBIDDEN)
    if not isinstance(center.unit_code, str) or not center.unit_code.strip():
        raise _fail("汇总中心编码不能为空", CODE_INVALID)
    return center


def _build_receipt_zip(doc: dict, signature: dict) -> bytes:
    doc_bytes = canonical_json_bytes(doc)
    signature_bytes = canonical_json_bytes(signature)
    checksum_bytes = f"{_sha256(doc_bytes)}  receipt.json\n".encode("utf-8")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("receipt.json", doc_bytes)
        zf.writestr("signature.ed25519", signature_bytes)
        zf.writestr("checksums.sha256", checksum_bytes)
        zf.writestr("README.txt", "MRRS report receipt (.rcpt) v1\n")
    raw = buf.getvalue()
    if len(raw) > MAX_RECEIPT_BYTES:
        raise _fail("回执包超过大小上限")
    return raw


def _existing_receipt_file(receipt: ReportReceipt) -> Optional[Path]:
    if not receipt.receipt_file_path or not receipt.receipt_sha256:
        return None
    path = Path(receipt.receipt_file_path).resolve()
    try:
        path.relative_to(get_runtime_exports_path("report_receipts").resolve())
    except ValueError:
        return None
    return path if path.is_file() else None


def export_receipt_package(
    db: Session, package_id: str, *, center_unit_id: int, now: Optional[datetime] = None
) -> ReportReceipt:
    """中心为已产生回执的上报包签发 .rcpt（幂等：已签发且文件在则复用）。"""
    pkg = _get_or_raise(db, package_id)
    receipt = db.query(ReportReceipt).filter(ReportReceipt.package_id == pkg.package_id).first()
    if receipt is None:
        raise _fail("仅已提交、归档或撤回的上报包可导出回执", CODE_STATE)
    if _existing_receipt_file(receipt) is not None:
        return receipt
    center = _resolve_center_unit(db, center_unit_id)
    now_value = now or _utcnow()
    if now_value.tzinfo is None:
        now_value = now_value.replace(tzinfo=timezone.utc)
    created = now_value.astimezone(timezone.utc)
    try:
        active_key = unit_key_service.get_active_key(db, cast(int, center.id), now=created)
    except UnitKeyError as exc:
        raise _fail(f"读取签名密钥失败：{exc}", CODE_KEY) from exc
    if active_key is None:
        raise _fail("汇总中心没有可用的启用签名密钥，请先生成", CODE_KEY)
    receipt_id = str(uuid.uuid4())
    doc = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "package_type": RECEIPT_PACKAGE_TYPE,
        "receipt_id": receipt_id,
        "package_id": pkg.package_id,
        "package_sha256": pkg.sha256,
        "unit_code": pkg.unit_code,
        "center_code": center.unit_code,
        "period": pkg.period,
        "seq": pkg.seq,
        "result": receipt.result,
        "message": receipt.message or "",
        "issued_at": created.isoformat(),
        "signer_key_id": active_key.key_id,
    }
    _validate_receipt_doc(doc)
    try:
        signature = unit_key_service.sign_package(
            db, cast(str, active_key.key_id), doc, now=created
        )
    except UnitKeyError as exc:
        raise _fail(f"签名失败：{exc}", CODE_KEY) from exc
    signature["signed_at"] = created.isoformat()
    signature["public_key"] = active_key.public_key
    raw = _build_receipt_zip(doc, signature)
    out_dir = get_runtime_exports_path("report_receipts")
    _ensure_output_dir(out_dir)
    file_path = out_dir / f"{pkg.unit_code}_{pkg.period}_{pkg.seq}_{cast(str, pkg.package_id)[:8]}.rcpt"
    _write_package_file(file_path, raw)
    receipt.receipt_id = receipt_id
    receipt.receipt_file_path = str(file_path)
    receipt.receipt_sha256 = _sha256(raw)
    receipt.receipt_signer_key_id = active_key.key_id
    receipt.receipt_signer_fingerprint = active_key.fingerprint
    receipt.receipt_signed_at = created
    receipt.center_code = center.unit_code
    _commit_or_cleanup(db, file_path, "回执导出冲突")
    db.refresh(receipt)
    return receipt


def get_receipt_file_for_download(db: Session, package_id: str) -> tuple[Path, str]:
    """取中心签发的 .rcpt 回执文件（校验存在性与导出目录边界）。"""
    receipt = db.query(ReportReceipt).filter(ReportReceipt.package_id == package_id).first()
    if receipt is None:
        raise _fail("回执不存在", CODE_NOT_FOUND)
    raw_path = receipt.receipt_file_path
    if not raw_path:
        raise _fail("回执文件尚未生成", CODE_NOT_FOUND)
    path = Path(raw_path).resolve()
    base_dir = get_runtime_exports_path("report_receipts").resolve()
    try:
        path.relative_to(base_dir)
    except ValueError as exc:
        raise _fail("回执文件路径不合法", CODE_STATE) from exc
    if not path.is_file():
        raise _fail("回执文件不存在或已被清理", CODE_NOT_FOUND)
    return path, path.name


def _apply_receipt_to_package(pkg: ReportPackage, result: str) -> None:
    """基层收到回执后同步本单位包状态（accepted→committed 等）。"""
    pkg.status = {"accepted": "committed", "archived": "archived", "revoked": "revoked"}[result]


def _store_receipt_doc(receipt: ReportReceipt, doc: dict, parsed: dict) -> None:
    receipt.receipt_id = doc["receipt_id"]
    receipt.receipt_sha256 = parsed["sha256"]
    receipt.receipt_signer_key_id = parsed["signature"]["key_id"]
    receipt.receipt_signer_fingerprint = parsed["signature"]["fingerprint"]
    receipt.receipt_signed_at = _parse_iso(doc["issued_at"])
    receipt.center_code = doc["center_code"]


def import_receipt_package(
    db: Session,
    raw: bytes,
    *,
    unit_id: int,
    actor_id: Optional[int] = None,
    trust_center_key: bool = False,
) -> tuple[ReportReceipt, bool, bool]:
    """基层导入 .rcpt 回执：验签、绑定本单位上报包并幂等落库/确认。

    返回 ``(回执, 是否幂等命中相同回执文件, 是否本次新增信任中心公钥)``。
    """
    parsed = parse_receipt_package(raw)
    doc = parsed["receipt"]
    unit = db.query(Unit).filter(Unit.id == unit_id).first()
    if unit is None or unit.status != "active":
        raise _fail("本单位不存在或已停用", CODE_FORBIDDEN)
    if doc["unit_code"] != unit.unit_code:
        raise _fail("回执不属于本单位", CODE_FORBIDDEN)
    pkg = (
        db.query(ReportPackage)
        .filter(ReportPackage.package_id == doc["package_id"], ReportPackage.unit_id == unit_id)
        .first()
    )
    if pkg is None:
        raise _fail("回执对应的上报包不存在或不属于本单位", CODE_FORBIDDEN)
    if (
        pkg.unit_code != doc["unit_code"]
        or pkg.sha256 != doc["package_sha256"]
        or pkg.period != doc["period"]
        or pkg.seq != doc["seq"]
    ):
        raise _fail("回执内容与本单位上报包不一致（疑似篡改）", CODE_TAMPER)
    trusted_new = _ensure_center_key_trusted(
        doc["center_code"],
        doc["signer_key_id"],
        parsed["signature"]["fingerprint"],
        trust_center_key=trust_center_key,
    )
    now = _utcnow()
    receipt = (
        db.query(ReportReceipt)
        .filter(ReportReceipt.package_id == pkg.package_id, ReportReceipt.unit_id == unit_id)
        .first()
    )
    already = receipt is not None and receipt.receipt_sha256 == parsed["sha256"]
    if receipt is None:
        receipt = ReportReceipt(
            package_id=pkg.package_id,
            unit_id=unit_id,
            unit_code=pkg.unit_code,
            period=pkg.period,
            seq=pkg.seq,
            result=doc["result"],
            message=doc["message"] or None,
        )
        db.add(receipt)
    receipt.result = doc["result"]
    receipt.message = doc["message"] or None
    _store_receipt_doc(receipt, doc, parsed)
    receipt.acknowledged_at = now
    receipt.acknowledged_by = actor_id
    _apply_receipt_to_package(pkg, doc["result"])
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise _fail("回执写入冲突", CODE_CONFLICT) from exc
    db.refresh(receipt)
    return receipt, already, trusted_new


def list_receipts(
    db: Session, *, unit_id: int, package_id: Optional[str] = None
) -> list[ReportReceipt]:
    query = db.query(ReportReceipt).filter(ReportReceipt.unit_id == unit_id)
    if package_id:
        query = query.filter(ReportReceipt.package_id == package_id)
    return query.order_by(ReportReceipt.id.desc()).all()
