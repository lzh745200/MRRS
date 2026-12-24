"""权限包信任分级、来源签名与防提权边界。

权限包是离线介质（U 盘/文件）上流转的高权限配置，必须同时回答两件事：

* **内容有没有被改** —— ``manifest.content_checksum`` + 导出者 Ed25519 签名；
* **它来自哪里、能授予多大权限** —— ``security.source`` + ``trust_level``。

信任分级（v1.19.12）：

* ``standard`` —— 旧版 1.0/1.1 无签名的兼容包，或由本机信任公钥签发但不在
  本机默认数据空间内签出的包。**只允许 merge 模式**，且禁止授予提权权限。
* ``trusted`` —— 仅当前数据空间 = ``default``、``security.source.space_id`` =
  ``default``，并且签名能被本机默认密钥/平台信任公钥验签通过。只有此档才可
  请求 overwrite 导入；overwrite 入口仍要求加密包 + 超级管理员 + 现密码。

所有异常（缺签名、验签失败、篡改、来源空间不一致、降级声明、过期、未来签发、
回放）一律 fail-closed，返回可操作的中文错误与稳定 ``error_code``。
"""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple, cast

from sqlalchemy.orm import Session

from app.core.space_context import DEFAULT_SPACE_ID, get_current_space_id

TRUST_STANDARD = "standard"
TRUST_TRUSTED = "trusted"
TRUST_LEVELS = (TRUST_STANDARD, TRUST_TRUSTED)

SECURITY_SCHEMA = "permission-package-security/v1"
DEFAULT_TTL_HOURS = 24
# 允许导出端时钟与导入端有少量偏差，但不能接受“未来签发”的包。
MAX_FUTURE_SKEW_SECONDS = 300
MAX_SECURITY_LIFETIME = timedelta(days=30)

_PACKAGE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{7,127}$")

# 普通信任档禁止授予的高权限（以及任何通配权限）。
HIGH_RISK_PERMISSIONS = frozenset({
    "admin:all",
    "roles:manage_roles",
    "users-orgs:manage_roles",
    "roles:write",
    "roles:delete",
    "users-orgs:write",
    "users-orgs:delete",
    "secrets:read",
    "secrets:write",
    "secrets:delete",
    "backup:write",
    "backup:delete",
    "system:write",
    "system:delete",
    "organizations:delete",
    "system-permission-packs:write",
    "system-permission-packs:delete",
})
HIGH_RISK_PERMISSION_SUFFIXES = (":delete", ":manage_roles")
PRIVILEGED_ROLE_NAMES = frozenset({"super_admin", "admin"})


class PermissionPackageTrustError(ValueError):
    """信任校验失败（带可操作错误码，调用方据此映射 HTTP 状态）。"""

    def __init__(self, message: str, *, code: str = "trust_error", status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _parse_iso_datetime(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _current_space_id() -> str:
    try:
        return get_current_space_id() or DEFAULT_SPACE_ID
    except Exception:  # pragma: no cover - 上下文缺失时退回默认空间  # nosec:swallow - 降级回默认空间是预期结果
        return DEFAULT_SPACE_ID


def is_high_risk_permission(permission: Any) -> bool:
    """是否为普通信任档禁止授予的提权权限（通配/未知格式同样拒绝）。"""
    if not isinstance(permission, str):
        return True
    code = permission.strip().lower()
    if not code:
        return True
    if "*" in code or code in ("%", "all"):
        return True
    if code in HIGH_RISK_PERMISSIONS:
        return True
    if any(code.endswith(suffix) for suffix in HIGH_RISK_PERMISSION_SUFFIXES):
        return True
    # 含 admin/super 字样的自定义权限无法证明安全，按提权处理。
    if "admin" in code or "manage_roles" in code:
        return True
    return False


def _collect_exporter_permissions(db: Session, exporter: Any) -> Tuple[bool, List[str], str]:
    """收集导出者自身拥有的有效 RBAC 权限；返回 (all_permissions, codes, role)。"""
    if exporter is None:
        # 直接调用 service（系统后台任务/旧单元测试）无登录主体：视为系统全量来源。
        return True, [], ""
    role = str(getattr(exporter, "role", "") or "")
    if getattr(exporter, "is_superuser", False) or role == "super_admin":
        return True, [], role
    perms: Set[str] = set()
    try:
        from app.models.rbac import RbacRole, RolePermission, UserPermission, UserRole

        exporter_id = getattr(exporter, "id", None)
        if exporter_id is not None:
            rows = (
                db.query(UserPermission.permission)
                .filter(UserPermission.user_id == exporter_id)
                .all()
            )
            perms.update(str(row[0]) for row in rows if row and row[0])
            role_rows = (
                db.query(RbacRole.id, RbacRole.name)
                .join(UserRole, UserRole.role_id == RbacRole.id)
                .filter(UserRole.user_id == exporter_id)
                .all()
            )
            role_ids = []
            for row in role_rows:
                if row[1] in PRIVILEGED_ROLE_NAMES:
                    return True, [], role
                role_ids.append(row[0])
            if role_ids:
                perm_rows = (
                    db.query(RolePermission.permission)
                    .filter(RolePermission.role_id.in_(role_ids))
                    .all()
                )
                perms.update(str(row[0]) for row in perm_rows if row and row[0])
    except Exception:  # pragma: no cover - 查询失败按最小权限处理  # nosec:swallow - 降级为空权限集即安全结果
        perms = set()
    normalized = sorted({p.strip().lower() for p in perms if isinstance(p, str) and p.strip()})
    if "admin:all" in normalized:
        return True, [], role
    return False, normalized, role


def build_security_metadata(
    db: Session,
    exporter: Any = None,
    *,
    now: Optional[datetime] = None,
    ttl_hours: int = DEFAULT_TTL_HOURS,
) -> Dict[str, Any]:
    """构造写入 manifest 的 security 段（在签名之前调用）。"""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)
    space_id = _current_space_id()
    all_permissions, permissions, role = _collect_exporter_permissions(db, exporter)
    return {
        "schema": SECURITY_SCHEMA,
        "package_id": str(uuid.uuid4()),
        "issued_at": current.isoformat(),
        "expires_at": (current + timedelta(hours=max(1, int(ttl_hours)))).isoformat(),
        "trust_level": TRUST_TRUSTED if space_id == DEFAULT_SPACE_ID else TRUST_STANDARD,
        "source": {
            "space_id": space_id,
            "user_id": getattr(exporter, "id", None) if exporter is not None else None,
            "username": str(getattr(exporter, "username", "") or "") if exporter is not None else "system",
            "role": role,
            "is_superuser": bool(getattr(exporter, "is_superuser", False)) if exporter is not None else True,
            "all_permissions": bool(all_permissions),
            "permissions": permissions[:500],
        },
    }


def sign_manifest(manifest: Dict[str, Any], *, private_key: Optional[str] = None) -> str:
    """使用本机权限包签发密钥对 manifest 签名（Ed25519，排除 signature 字段）。"""
    from app.core import account_package_keys
    from app.core.config import settings
    from app.core.grant_signing import sign_payload

    key = private_key or str(getattr(settings, "PACKAGE_SIGNING_KEY", "") or "").strip()
    if not key:
        key = account_package_keys.local_private_key(create=True)
    if not key:
        raise PermissionPackageTrustError("无法取得本机权限包签发密钥，请检查本机密钥存储", code="signing_key_missing", status_code=500)
    return sign_payload(manifest, key)


def _candidate_public_keys() -> List[str]:
    candidates: List[str] = []
    try:
        from app.core import account_package_keys

        candidates.extend(account_package_keys.trusted_public_keys())
    except Exception:  # pragma: no cover - 信任公钥来源缺失时忽略  # nosec:swallow - 公钥收集尽力而为，失败按无公钥 fail-closed
        pass
    try:
        from app.core.config import settings

        pk = str(getattr(settings, "PACKAGE_PUBKEY", "") or "").strip()
        if pk:
            candidates.append(pk)
        # 部署方只在导出机配置 PACKAGE_SIGNING_KEY 时，也隐式信任自己签出的包。
        sk = str(getattr(settings, "PACKAGE_SIGNING_KEY", "") or "").strip()
        if sk:
            from app.core.grant_signing import derive_public_key

            try:
                candidates.append(derive_public_key(sk))
            except Exception:  # nosec:swallow - 单个候选公钥派生失败只跳过该公钥
                pass
    except Exception:  # pragma: no cover - 读取平台公钥配置失败  # nosec:swallow - 公钥收集尽力而为，失败按无公钥 fail-closed
        pass
    # 去重并保持顺序
    return list(dict.fromkeys(c for c in candidates if c))


def _new_result() -> Dict[str, Any]:
    return {
        "trust_level": TRUST_STANDARD,
        "trusted": False,
        "signed": False,
        "package_id": None,
        "source": {},
        "current_space": _current_space_id(),
        "errors": [],
        "error_code": None,
        "status_code": 400,
        "warnings": [],
        "declared_trust_level": None,
    }


def _fail(result: Dict[str, Any], message: str, code: str, status_code: int = 400) -> Dict[str, Any]:
    result["errors"].append(message)
    if not result["error_code"]:
        result["error_code"] = code
        result["status_code"] = status_code
    return result


def _evaluate_legacy_security(
    result: Dict[str, Any],
    *,
    security: Any,
    signature: Any,
    version: str,
    declared: Any,
) -> bool:
    """处理 security 缺失的旧版包兼容/降级拒绝；返回 True 表示已得出结果。"""
    if security is not None:
        return False
    if signature:
        _fail(result, "权限包缺少安全元数据（security），但带有签名；包结构异常，已拒绝导入", "security_missing", 400)
        return True
    if version not in ("1.0", "1.1"):
        _fail(
            result,
            f"权限包版本 v{version} 缺少安全元数据/来源签名，可能被降级改写；已拒绝导入。请使用 v1.19.12+ 重新导出受信权限包",
            "downgrade_rejected",
            400,
        )
        return True
    if isinstance(declared, str) and declared.strip().lower() == TRUST_TRUSTED:
        _fail(result, "权限包声明为受信，但缺少签名与安全元数据；已拒绝导入", "trust_incomplete", 400)
        return True
    result["warnings"].append(
        "该权限包为旧版无签名普通信任包：仅允许合并导入（mode=merge），禁止覆盖导入与提权权限授予"
    )
    return True


def _validate_security_header(
    result: Dict[str, Any],
    manifest: Dict[str, Any],
    security: Any,
    signature: Any,
) -> bool:
    """校验 security 头字段：schema/package_id/签名/内容校验和。"""
    if not isinstance(security, dict):
        _fail(result, "权限包安全元数据格式非法，已拒绝导入", "security_invalid", 400)
        return False
    if security.get("schema") != SECURITY_SCHEMA:
        _fail(
            result,
            f"权限包安全元数据版本不受支持：{security.get('schema')!r}；请使用当前版本重新导出",
            "security_schema_unsupported",
            400,
        )
        return False
    package_id = security.get("package_id")
    if not isinstance(package_id, str) or not _PACKAGE_ID_RE.match(package_id):
        _fail(result, "权限包缺少合法的包唯一标识（package_id），已拒绝导入", "package_id_invalid", 400)
        return False
    result["package_id"] = package_id
    if not isinstance(signature, str) or not signature.strip():
        _fail(result, "受信权限包缺少来源签名（signature），已拒绝导入；请重新导出带签名的权限包", "signature_missing", 400)
        return False
    if not manifest.get("content_checksum"):
        _fail(result, "受信权限包缺少内容校验和（content_checksum），已拒绝导入", "checksum_missing", 400)
        return False
    return True


def _validate_security_validity(
    result: Dict[str, Any],
    security: Dict[str, Any],
    now: Optional[datetime],
) -> bool:
    """校验权限包有效期与签发时间窗口。"""
    issued_at = _parse_iso_datetime(security.get("issued_at"))
    expires_at = _parse_iso_datetime(security.get("expires_at"))
    if issued_at is None or expires_at is None:
        _fail(result, "权限包有效期字段缺失或格式错误，已拒绝导入；请重新导出", "expiry_invalid", 400)
        return False
    if expires_at <= issued_at or (expires_at - issued_at) > MAX_SECURITY_LIFETIME:
        _fail(result, "权限包有效期区间非法，已拒绝导入；请重新导出", "expiry_invalid", 400)
        return False
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)
    if issued_at > current + timedelta(seconds=MAX_FUTURE_SKEW_SECONDS):
        _fail(result, "权限包签发时间晚于当前时间，时钟或来源异常，已拒绝导入", "issued_in_future", 400)
        return False
    if current >= expires_at:
        _fail(
            result,
            f"权限包已过期（有效期至 {expires_at.isoformat()}），已拒绝导入；请重新导出",
            "package_expired",
            400,
        )
        return False
    return True


def _validate_source_snapshot(
    result: Dict[str, Any],
    security: Dict[str, Any],
    current_space: str,
) -> bool:
    """校验来源空间/导出者/权限声明结构。"""
    source = security.get("source")
    if not isinstance(source, dict):
        _fail(result, "权限包缺少来源信息（security.source），已拒绝导入", "source_missing", 400)
        return False
    source_space = source.get("space_id")
    if not isinstance(source_space, str) or not source_space.strip():
        _fail(result, "权限包缺少来源数据空间标识，已拒绝导入", "source_space_missing", 400)
        return False
    if source_space != current_space:
        _fail(
            result,
            f"权限包来自其他数据空间（来源 {source_space}，当前 {current_space}），仅可导入当前数据空间导出的权限包",
            "cross_space_rejected",
            403,
        )
        return False
    if not str(source.get("username") or "").strip():
        _fail(result, "权限包缺少导出者身份（security.source.username），已拒绝导入", "source_identity_missing", 400)
        return False
    if not isinstance(source.get("all_permissions"), bool):
        _fail(result, "权限包来源权限声明格式非法，已拒绝导入", "source_permissions_invalid", 400)
        return False
    source_permissions = source.get("permissions")
    if not isinstance(source_permissions, list) or any(not isinstance(p, str) for p in source_permissions):
        _fail(result, "权限包来源权限清单格式非法，已拒绝导入", "source_permissions_invalid", 400)
        return False
    result["source"] = dict(source)
    return True


def _verify_source_signature(result: Dict[str, Any], manifest: Dict[str, Any], signature: Any) -> bool:
    """Ed25519 验签：只有受信任公钥验签通过才算 signed。"""
    from app.core.grant_signing import verify_payload

    for pubkey in _candidate_public_keys():
        try:
            if verify_payload(manifest, signature, pubkey):
                result["signed"] = True
                return True
        except Exception:  # pragma: no cover - verify_payload 已吞异常  # nosec:swallow - 仅跳过该候选公钥
            continue
    _fail(
        result,
        "权限包签名校验失败：签名无效或签发者不受信任（包可能被篡改）；已拒绝导入，请向管理员索取受信签名包",
        "signature_invalid",
        400,
    )
    return False


def _apply_manifest_trust(
    result: Dict[str, Any],
    *,
    claimed_trust: str,
    declared: Any,
    source_space: str,
    current_space: str,
) -> None:
    """按签名声明与来源空间确定最终信任档。"""
    if claimed_trust not in TRUST_LEVELS:
        _fail(result, "权限包声明的信任等级非法，已拒绝导入", "trust_level_invalid", 400)
        return
    if isinstance(declared, str) and declared.strip().lower() and declared.strip().lower() != claimed_trust:
        _fail(result, "权限包声明的信任等级与安全元数据不一致，已拒绝导入", "trust_level_mismatch", 400)
        return

    if claimed_trust == TRUST_TRUSTED and current_space != DEFAULT_SPACE_ID:
        # 非默认数据空间不是平台完全信任域：即使签名有效也只降为普通信任（仅 merge）。
        result["warnings"].append("当前不是默认数据空间，受信签名在此按普通信任处理：仅允许合并导入")
        result["trust_level"] = TRUST_STANDARD
    elif claimed_trust == TRUST_TRUSTED and source_space != DEFAULT_SPACE_ID:
        _fail(result, "权限包声明为平台受信，但来源数据空间不是默认空间；已拒绝导入", "trust_downgrade_rejected", 403)
    elif claimed_trust == TRUST_TRUSTED:
        result["trust_level"] = TRUST_TRUSTED
        result["trusted"] = True
    else:
        result["trust_level"] = TRUST_STANDARD
        result["warnings"].append(
            "该权限包为普通信任（非本机默认空间受信签名）：仅允许合并导入（mode=merge），禁止覆盖导入与提权权限授予"
        )


def evaluate_manifest_trust(manifest: Any, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """校验 manifest 的来源签名与信任等级；绝不抛异常，失败写入 errors。"""
    result = _new_result()
    if not isinstance(manifest, dict):
        return _fail(result, "权限包 manifest 格式非法，已拒绝导入", "manifest_invalid", 400)

    version = str(manifest.get("version", "") or "unknown")
    security = manifest.get("security")
    signature = manifest.get("signature")
    declared = manifest.get("trust_level")
    if isinstance(declared, str):
        result["declared_trust_level"] = declared
    current_space = result["current_space"]

    if _evaluate_legacy_security(
        result, security=security, signature=signature, version=version, declared=declared
    ):
        return result
    if not _validate_security_header(result, manifest, security, signature):
        return result
    # _validate_security_header 已保证 security 为 dict（失败时提前返回）。
    validated_security = cast(Dict[str, Any], security)
    if not _validate_security_validity(result, validated_security, now):
        return result
    if not _validate_source_snapshot(result, validated_security, current_space):
        return result
    if not _verify_source_signature(result, manifest, signature):
        return result
    _apply_manifest_trust(
        result,
        claimed_trust=str(validated_security.get("trust_level") or "").strip().lower(),
        declared=declared,
        source_space=result["source"]["space_id"],
        current_space=current_space,
    )
    return result


@dataclass(frozen=True)
class GrantValidation:
    """包内权限授予与导出者权限快照的比对结果。"""

    errors: Tuple[str, ...] = ()
    warnings: Tuple[str, ...] = ()


def _normalize_perm(value: Any) -> str:
    return str(value or "").strip().lower()


def _check_grant_permission(
    permission: Any,
    where: str,
    errors: List[str],
    *,
    is_trusted: bool,
    allow_privileged: bool,
    source_all: bool,
    source_perms: Set[str],
) -> None:
    if not isinstance(permission, str) or not permission.strip():
        errors.append(f"{where}：权限码为空或格式非法，禁止授予")
        return
    if is_high_risk_permission(permission):
        if not is_trusted:
            errors.append(f"{where}：普通信任权限包禁止授予提权权限「{permission}」")
        elif not allow_privileged:
            errors.append(f"{where}：当前调用者无权授予提权权限「{permission}」")
    if not source_all and _normalize_perm(permission) not in source_perms:
        errors.append(f"{where}：权限「{permission}」不在导出者自身权限范围内，禁止授予")


def _check_package_roles(
    roles_data: Any,
    errors: List[str],
    *,
    is_trusted: bool,
    allow_privileged: bool,
    source_all: bool,
    source_perms: Set[str],
) -> None:
    if not isinstance(roles_data, list):
        return
    for role in roles_data:
        if not isinstance(role, dict):
            continue
        name = str(role.get("name") or "")
        if name in PRIVILEGED_ROLE_NAMES:
            if not is_trusted:
                errors.append(f"角色「{name}」：普通信任权限包禁止导入提权角色")
            elif not allow_privileged:
                errors.append(f"角色「{name}」：当前调用者无权授予超级管理员角色")
        for perm in role.get("permissions") or []:
            _check_grant_permission(
                perm,
                f"角色「{name}」",
                errors,
                is_trusted=is_trusted,
                allow_privileged=allow_privileged,
                source_all=source_all,
                source_perms=source_perms,
            )


def _collect_privileged_role_ids(roles_data: Any) -> Set[Any]:
    privileged_role_ids: Set[Any] = set()
    if isinstance(roles_data, list):
        for role in roles_data:
            if isinstance(role, dict) and str(role.get("name") or "") in PRIVILEGED_ROLE_NAMES:
                privileged_role_ids.add(role.get("id"))
    return privileged_role_ids


def _check_user_role_bindings(
    user_roles_data: Any,
    privileged_role_ids: Set[Any],
    errors: List[str],
    *,
    is_trusted: bool,
    allow_privileged: bool,
) -> None:
    if not isinstance(user_roles_data, list):
        return
    for ur in user_roles_data:
        if not isinstance(ur, dict):
            continue
        rname = str(ur.get("role_name") or "")
        if rname in PRIVILEGED_ROLE_NAMES or ur.get("role_id") in privileged_role_ids:
            if not is_trusted:
                errors.append(f"用户角色绑定「{ur.get('username')}」：普通信任权限包禁止绑定提权角色")
            elif not allow_privileged:
                errors.append(f"用户角色绑定「{ur.get('username')}」：当前调用者无权授予超级管理员角色")


def _check_user_direct_permissions(
    user_permissions_data: Any,
    errors: List[str],
    *,
    is_trusted: bool,
    allow_privileged: bool,
    source_all: bool,
    source_perms: Set[str],
) -> None:
    if not isinstance(user_permissions_data, list):
        return
    for up in user_permissions_data:
        if isinstance(up, dict):
            perm = str(up.get("permission") or "")
            _check_grant_permission(
                perm,
                f"用户「{up.get('username')}」",
                errors,
                is_trusted=is_trusted,
                allow_privileged=allow_privileged,
                source_all=source_all,
                source_perms=source_perms,
            )


def _check_legacy_entry(
    legacy: Dict[str, Any],
    errors: List[str],
    *,
    is_trusted: bool,
    allow_privileged: bool,
    source_all: bool,
    source_perms: Set[str],
) -> None:
    username = legacy.get("username", "")
    role = str(legacy.get("role") or "")
    perms_raw = str(legacy.get("permissions") or "")
    if role == "super_admin" and not allow_privileged:
        errors.append(f"用户「{username}」：当前调用者无权授予 super_admin 账号角色")
    for code in re.split(r"[,;\s]+", perms_raw):
        if not code:
            continue
        _check_grant_permission(
            code,
            f"用户「{username}」遗留权限",
            errors,
            is_trusted=is_trusted,
            allow_privileged=allow_privileged,
            source_all=source_all,
            source_perms=source_perms,
        )
    if legacy.get("is_superuser") and not (is_trusted and allow_privileged):
        errors.append(f"用户「{username}」：当前调用者无权授予超级管理员账号")
    legacy_scope = str(legacy.get("data_scope") or "").strip().lower()
    if legacy_scope == "all" and not (is_trusted and allow_privileged):
        errors.append(f"用户「{username}」：当前调用者无权授予全局数据范围（data_scope=all）")


def _check_legacy_privileges(
    user_legacy_data: Any,
    errors: List[str],
    warnings: List[str],
    *,
    is_trusted: bool,
    allow_privileged: bool,
    source_all: bool,
    source_perms: Set[str],
    apply_legacy_privileges: bool,
) -> None:
    if not apply_legacy_privileges:
        warnings.append("账号级遗留权限（role/data_scope/permissions）默认不写回 users 表")
        return
    if not is_trusted:
        errors.append("只有平台受信签名权限包才允许启用账号级遗留权限恢复（apply_legacy_privileges）")
        return
    if not allow_privileged:
        errors.append("当前调用者无权启用账号级遗留权限恢复（apply_legacy_privileges）")
        return
    if not isinstance(user_legacy_data, list):
        return
    for legacy in user_legacy_data:
        if not isinstance(legacy, dict):
            continue
        _check_legacy_entry(
            legacy,
            errors,
            is_trusted=is_trusted,
            allow_privileged=allow_privileged,
            source_all=source_all,
            source_perms=source_perms,
        )


def validate_grant_boundaries(
    *,
    trust_result: Dict[str, Any],
    roles_data: Any,
    user_roles_data: Any,
    user_permissions_data: Any,
    user_legacy_data: Any = None,
    allow_privileged: bool = False,
    apply_legacy_privileges: bool = False,
) -> GrantValidation:
    """检查包内提权权限/角色与“不得授予导出者自身没有的权限”。

    普通信任档：禁止 super_admin 角色、通配权限、高权限代码及任何账号级遗留权限恢复；
    任何档位：如果来源声明 ``all_permissions=false``，包内所有权限必须是来源权限的子集；
    非特权导入（allow_privileged=False）额外禁止授予 super_admin/通配/高权限。
    """
    trust = str(trust_result.get("trust_level") or TRUST_STANDARD)
    is_trusted = trust == TRUST_TRUSTED and bool(trust_result.get("trusted"))
    errors: List[str] = []
    warnings: List[str] = []

    source = trust_result.get("source")
    if not isinstance(source, dict):
        source = {}
    # 旧版 1.0/1.1 包没有来源快照（trust_result.source 为空）：保留兼容，
    # 不因为"无来源"就拒绝所有普通权限；但标准档仍会被下面的提权禁令约束。
    # 新包只要带来源且导出者不是全量权限，任何档位都必须做"导出者自身权限"子集校验。
    source_all = True if not source else bool(source.get("all_permissions", False))
    source_perms = {_normalize_perm(p) for p in (source.get("permissions") or []) if isinstance(p, str)}

    _check_package_roles(
        roles_data,
        errors,
        is_trusted=is_trusted,
        allow_privileged=allow_privileged,
        source_all=source_all,
        source_perms=source_perms,
    )
    privileged_role_ids = _collect_privileged_role_ids(roles_data)
    _check_user_role_bindings(
        user_roles_data,
        privileged_role_ids,
        errors,
        is_trusted=is_trusted,
        allow_privileged=allow_privileged,
    )
    _check_user_direct_permissions(
        user_permissions_data,
        errors,
        is_trusted=is_trusted,
        allow_privileged=allow_privileged,
        source_all=source_all,
        source_perms=source_perms,
    )
    _check_legacy_privileges(
        user_legacy_data,
        errors,
        warnings,
        is_trusted=is_trusted,
        allow_privileged=allow_privileged,
        source_all=source_all,
        source_perms=source_perms,
        apply_legacy_privileges=apply_legacy_privileges,
    )

    # 去重保序
    return GrantValidation(errors=tuple(dict.fromkeys(errors)), warnings=tuple(dict.fromkeys(warnings)))


def source_permission_denied_message(errors: List[str] | Tuple[str, ...]) -> str:
    joined = "；".join(errors[:5])
    return f"权限包授予边界校验失败：{joined}" if joined else "权限包授予边界校验失败"


def package_id_digest(package_id: str) -> str:
    """审计里使用的包标识摘要（不直接暴露长 UUID）。"""
    return hashlib.sha256(package_id.encode("utf-8")).hexdigest()[:32]


__all__ = [
    "TRUST_STANDARD",
    "TRUST_TRUSTED",
    "TRUST_LEVELS",
    "SECURITY_SCHEMA",
    "DEFAULT_TTL_HOURS",
    "HIGH_RISK_PERMISSIONS",
    "PRIVILEGED_ROLE_NAMES",
    "PermissionPackageTrustError",
    "GrantValidation",
    "is_high_risk_permission",
    "build_security_metadata",
    "sign_manifest",
    "evaluate_manifest_trust",
    "validate_grant_boundaries",
    "source_permission_denied_message",
    "package_id_digest",
]
