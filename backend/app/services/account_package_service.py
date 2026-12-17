"""账号开通包业务：导出、预览、确认、回执（P1-b）。

离线场景下源机只负责生成一个受签名保护的包，目标机在本地一次性落库。
所有安全校验都在 :mod:`app.core.account_package`，本层只做权限、组织和事务。
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core import account_package_keys
from app.core.account_package import (
    AccountPackageError,
    build_manifest,
    generate_otp,
    inspect_package,
    open_package,
    seal_package,
)
from app.core.account_package_authz import (
    AccountPackageAuthorizationError,
    authorization_summary,
    validate_manifest_grants,
    validate_menu_selection,
)
from app.core.config import settings
from app.core.constants import ACCOUNT_PACKAGE_DATA_SCOPES, ACCOUNT_PACKAGE_ROLES
from app.core.security import get_password_hash
from app.core.transaction import safe_commit
from app.models.account_package import AccountPackageAttempt, AccountPackageExport, AccountPackageReceipt
from app.models.organization import Organization
from app.models.org_grant import LEVEL_RANK, OrgGrant
from app.models.user import User
from app.services.effective_grant_service import clear_cache
from app.services.user_service import UserService
from app.utils.paths import get_runtime_uploads_path
from app.utils.time_utils import utcnow

logger = logging.getLogger(__name__)

_BCRYPT_PREFIXES = ("$2a$", "$2b$", "$2y$")

# 已初始化机器的登录页匿名导入只接受本机签发或已受信任签发机：
# 不允许现场用 confirmed_fingerprint 把新的签发机直接加入既有系统的信任根。
_UNTRUSTED_ANONYMOUS_SIGNER = (
    "系统已初始化，登录页仅支持导入本机签发或已受信任签发机的账号包；请登录管理员账号后导入"
)


class AccountPackageBusinessError(RuntimeError):
    def __init__(self, message: str, *, code: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status
        self.public_message = message


def _normalize_machine(code: Optional[str]) -> str:
    return (code or "").strip().upper()


def _seal_or_fail(manifest: Dict[str, Any], password: str, private_key_hex: str) -> bytes:
    """封装+签名；非业务异常统一收敛为 AP_CRYPTO_ERROR（2026-12-14）。"""
    try:
        return seal_package(
            manifest,
            password=password,
            private_key_hex=private_key_hex,
            iterations=settings.ACCOUNT_PACKAGE_KDF_ITERATIONS,
        )
    except (AccountPackageBusinessError, AccountPackageError):
        raise
    except Exception as exc:  # noqa: BLE001 - 密码学异常此前冒泡为裸 500"服务器错误"
        logger.exception("账号包封装失败")
        raise AccountPackageBusinessError(
            "账号包加密/签名失败，请重试或联系管理员（详见服务端日志）",
            code="AP_CRYPTO_ERROR",
            status=500,
        ) from exc


def _write_or_fail(path: Path, raw: bytes) -> None:
    """写盘；权限/磁盘/只读介质等 OSError 收敛为可操作的 AP_IO_ERROR。"""
    try:
        path.write_bytes(raw)
    except OSError as exc:
        logger.exception("账号包写入失败: %s", path)
        raise AccountPackageBusinessError(
            "账号包写入失败，请检查数据目录写入权限与磁盘空间（详见服务端日志）",
            code="AP_IO_ERROR",
            status=500,
        ) from exc


def _inspect_or_fail(raw: bytes) -> Dict[str, Any]:
    """自检包头；异常收敛为 AP_BAD_PACKAGE。"""
    try:
        return inspect_package(raw)
    except (AccountPackageBusinessError, AccountPackageError):
        raise
    except Exception as exc:  # noqa: BLE001 - 自检异常同样不得冒泡为裸 500
        logger.exception("账号包自检失败")
        raise AccountPackageBusinessError(
            "账号包自检失败（详见服务端日志）", code="AP_BAD_PACKAGE", status=500
        ) from exc


def _discard_package_file_quietly(path: Path) -> None:
    """清理本次新建的失败包文件；清理失败只记日志，不掩盖原始错误。"""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("清理失败的账号包文件出错: %s", path, exc_info=True)


def _commit_or_fail(db: Session, record: Any) -> None:
    """台账落库；数据库异常收敛为 AP_DB_ERROR。"""
    db.add(record)
    try:
        safe_commit(db)
    except (SQLAlchemyError, RuntimeError) as exc:  # 数据库异常此前冒泡为裸 500
        logger.exception("账号包台账写入失败")
        raise AccountPackageBusinessError(
            "账号包台账写入失败，文件已生成但未登记，请重试（详见服务端日志）",
            code="AP_DB_ERROR",
            status=500,
        ) from exc


def _safe_fingerprint(public_key: Any) -> str:
    """签发公钥指纹；格式异常时返回空串而不是让签发整体 500。"""
    if not public_key:
        return ""
    try:
        return account_package_keys.key_fingerprint(str(public_key))
    except (account_package_keys.AccountPackageKeyError, ValueError, TypeError, AttributeError):  # 指纹仅用于展示，失败不得阻断签发
        logger.warning("签发公钥指纹计算失败", exc_info=True)
        return ""


def _safe_name(item: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in item.items() if k != "credential_hash"}


def _normalize_grants(raw: Any) -> Dict[str, str]:
    """校验并推导授权矩阵；错误统一映射为稳定 AP_* 业务错误。"""
    try:
        return validate_manifest_grants(raw)
    except AccountPackageAuthorizationError as exc:
        raise AccountPackageBusinessError(str(exc), code=exc.code) from exc


def _normalize_menu_selection(raw: Any, grants: Dict[str, str]) -> Optional[List[str]]:
    try:
        return validate_menu_selection(raw, grants)
    except AccountPackageAuthorizationError as exc:
        raise AccountPackageBusinessError(str(exc), code=exc.code) from exc


def _normalize_fingerprint(value: Optional[str]) -> str:
    return re.sub(r"[^0-9A-F]", "", (value or "").upper())


def _signature_trust(raw: bytes) -> tuple[Dict[str, Any], str, bool, List[str]]:
    """读取包头签发公钥，判断它是否已在本机信任列表内。

    返回 ``(head, signer, signer_trusted, trusted_keys)``。``signer`` 为空表示
    旧版包（包头没有内嵌公钥），此时只能靠本机预置的信任公钥验签。
    """
    head = inspect_package(raw)
    signer = str(head.get("signer_public_key") or "").strip().lower()
    trusted_keys = account_package_keys.trusted_public_keys()
    if signer:
        return head, signer, signer in set(trusted_keys), trusted_keys
    return head, "", False, trusted_keys


def _assert_signer_trusted(
    signer: str, signer_trusted: bool, confirmed_fingerprint: Optional[str]
) -> None:
    """来源未受信任时必须由操作者带外核对指纹，禁止仅凭包内公钥静默信任。"""
    if not signer or signer_trusted:
        return
    expected = account_package_keys.key_fingerprint(signer)
    provided = _normalize_fingerprint(confirmed_fingerprint)
    if not provided or provided != _normalize_fingerprint(expected):
        raise AccountPackageBusinessError(
            "无法确认账号包来源：请先在目标机核对签发机指纹，再确认导入",
            code="AP_SIGNING_UNTRUSTED",
            status=403,
        )


def _assert_anonymous_signer_trusted(signer_trusted: bool) -> None:
    """登录页匿名导入（已初始化机器）必须来自本机或已受信任签发机。"""
    if signer_trusted:
        return
    raise AccountPackageBusinessError(
        _UNTRUSTED_ANONYMOUS_SIGNER, code="AP_PREREQUISITE", status=403
    )


def _ensure_target_organization(
    db: Session, manifest: Dict[str, Any], code: str
) -> tuple[Organization, bool]:
    """定位账号包的目标单位：已存在则复用，不存在才校验编码并新建。

    返回 ``(org, created)``。已存在的单位不改名称/层级/上级/编码（同机导出后再导入、
    或目标单位已存在时只做账号追加与授权合并）；新建路径仍走与
    ``POST /organizations`` 相同的编码校验入口。
    """
    from app.services.organization_code_service import OrganizationCodeService

    org = db.query(Organization).filter(Organization.code == code).first()
    if org is not None:
        return org, False

    parent_code = str(manifest.get("parent_code") or "").strip() or None
    parent = None
    if parent_code:
        parent = db.query(Organization).filter(Organization.code == parent_code).first()
        if parent is None:
            raise AccountPackageBusinessError("上级组织不存在", code="AP_ORG_NOT_FOUND", status=404)
        # 业务层级只有省/市州/县市三级（level_1..3），县级下不得再建单位。
        if (OrganizationCodeService.level_order(getattr(parent, "level", None)) or 0) >= 3:
            raise AccountPackageBusinessError("包内组织层级超过三级上限", code="AP_BAD_ORG_CODE", status=400)
    # 组织编码是跨机匹配主键，必须走与 POST /organizations 同一个落库校验入口：
    # 格式/区划存在性/父子同属一次校验，避免账号包成为绕过校验的后门。
    try:
        code = OrganizationCodeService.validate_admin_code(code, parent_code)
    except ValueError as exc:
        raise AccountPackageBusinessError(
            f"包内组织编码不合法：{exc}", code="AP_BAD_ORG_CODE", status=400
        ) from exc
    # 别名归一后可能落到本机已有单位：同样按“已存在”合并处理。
    org = db.query(Organization).filter(Organization.code == code).first()
    if org is not None:
        return org, False

    org = Organization(
        code=code,
        name=manifest.get("organization_name") or code,
        parent_id=getattr(parent, "id", None),
        level=str(int(getattr(parent, "level", 0) or 0) + 1) if parent else "1",
        path=None,
        is_active=True,
        sort_order=0,
        created_by=None,
    )
    db.add(org)
    db.flush()
    org.path = f"{parent.path or f'/{parent.id}/'}{org.id}/" if parent else f"/{org.id}/"
    return org, True


def _merge_org_grants(db: Session, org: Organization, grants: Dict[str, str]) -> bool:
    """把包内授权并集式合并进已存在单位的矩阵（只增不减）。

    同机导出后再导入时目标单位必然已存在；此时不能用替换语义清掉原有授权，
    也不能让较弱级别的旧值覆盖包内更高的授权。只有矩阵确实发生变化才递增
    ``grant_version``，避免无意义地触发权限缓存失效。
    """
    if not grants:
        return False
    existing = {
        row.module_key: row
        for row in db.query(OrgGrant).filter(OrgGrant.organization_id == org.id).all()
    }
    changed = False
    for module_key, level in grants.items():
        row = existing.get(module_key)
        if row is None:
            db.add(OrgGrant(organization_id=org.id, module_key=module_key, level=level))
            changed = True
        elif LEVEL_RANK.get(level, 0) > LEVEL_RANK.get(row.level or "", 0):
            row.level = level
            changed = True
    if changed:
        org.grant_version = int(org.grant_version or 0) + 1
    return changed


def _persist_signer_trust(signer: str, signer_trusted: bool) -> bool:
    """把已人工核对的来源公钥持久化；失败只记录，不影响本次已完成的导入。"""
    if not signer or signer_trusted:
        return signer_trusted
    try:
        account_package_keys.add_trusted_public_key(signer)
        return True
    except account_package_keys.AccountPackageKeyError as exc:
        logger.warning("账号包来源公钥持久化失败（本次导入仍成功）: %s", exc)
        return False


def _build_export_accounts(
    db, raw_accounts: List[Dict[str, str]], grants: Dict[str, str]
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """校验导出账号并生成凭据/清单项；任一账号非法即整体拒绝。"""
    seen: set[str] = set()
    credentials: List[Dict[str, Any]] = []
    items: List[Dict[str, Any]] = []
    for account in raw_accounts:
        username = str(account.get("username") or "").strip()
        if not username or username in seen:
            raise AccountPackageBusinessError("账号用户名缺失或重复", code="AP_USERNAME_TAKEN", status=409)
        seen.add(username)
        if db.query(User).filter(User.username == username).first() is not None:
            raise AccountPackageBusinessError(f"用户名已存在: {username}", code="AP_USERNAME_TAKEN", status=409)
        role = str(account.get("role") or "user")
        scope = str(account.get("data_scope") or "org")
        if role not in ACCOUNT_PACKAGE_ROLES or scope not in ACCOUNT_PACKAGE_DATA_SCOPES:
            raise AccountPackageBusinessError("账号角色或数据范围非法", code="AP_INVALID_ROLE")
        initial_password = str(account.get("initial_password") or "").strip()
        if initial_password:
            if len(initial_password) < settings.ACCOUNT_PACKAGE_MIN_PASSWORD:
                raise AccountPackageBusinessError("初始密码长度不足", code="AP_PASSWORD_WEAK")
            if not any(c.isalpha() for c in initial_password) or not any(
                c.isdigit() for c in initial_password
            ):
                raise AccountPackageBusinessError("初始密码必须同时包含字母和数字", code="AP_PASSWORD_WEAK")
            otp = initial_password
        else:
            otp = generate_otp()
        menus = _normalize_menu_selection(account.get("allowed_menus"), grants)
        credentials.append({
            "username": username,
            "one_time_password": otp,
            "generated_password": not bool(initial_password),
            "role": role,
            "data_scope": scope,
        })
        item: Dict[str, Any] = {
            "username": username,
            "full_name": str(account.get("full_name") or username),
            "credential_hash": get_password_hash(otp),
            "role": role,
            "data_scope": scope,
        }
        # 空值不写空数组：否则导入侧会把“未收窄”误判为“无可见菜单”。
        if menus:
            item["allowed_menus"] = menus
        items.append(item)
    return credentials, items


def _validated_accounts(
    manifest: Dict[str, Any], grants: Dict[str, str]
) -> List[Dict[str, Any]]:
    """导入前校验账号身份/角色/范围/菜单，返回清洗后的账号列表。

    设计约束：包内不再接受 ``allowed_permissions``；菜单只能收窄到包授权页面。
    该校验在创建组织之前执行，避免“建了组织再失败”的半成品状态。
    """
    items = manifest.get("items") or []
    if not isinstance(items, list) or not items:
        raise AccountPackageBusinessError("包内没有账号", code="AP_BAD_PACKAGE")
    seen: set[str] = set()
    cleaned: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            raise AccountPackageBusinessError("包内账号格式非法", code="AP_BAD_PACKAGE")
        username = str(item.get("username") or "").strip()
        if not username or username in seen:
            raise AccountPackageBusinessError("账号用户名缺失或重复", code="AP_USERNAME_TAKEN", status=409)
        seen.add(username)
        role = str(item.get("role") or "user")
        scope = str(item.get("data_scope") or "org")
        if role not in ACCOUNT_PACKAGE_ROLES or scope not in ACCOUNT_PACKAGE_DATA_SCOPES:
            raise AccountPackageBusinessError("账号角色或数据范围非法", code="AP_INVALID_ROLE")
        # 凭据哈希必填且必须是 bcrypt：空串/明文会在建号时被拒，此前会被
        # 误映射成“用户名已存在”（AP_USERNAME_TAKEN），排障方向完全错误。
        credential_hash = str(item.get("credential_hash") or "").strip()
        if not credential_hash:
            raise AccountPackageBusinessError(
                "包内账号缺少凭据哈希", code="AP_BAD_PACKAGE", status=400
            )
        if not credential_hash.startswith(_BCRYPT_PREFIXES):
            raise AccountPackageBusinessError(
                "包内账号凭据哈希格式非法（需 bcrypt）", code="AP_BAD_PACKAGE", status=400
            )
        cleaned.append(
            {
                "username": username,
                "full_name": str(item.get("full_name") or username),
                "credential_hash": credential_hash,
                "role": role,
                "data_scope": scope,
                "allowed_menus": _normalize_menu_selection(item.get("allowed_menus"), grants),
            }
        )
    return cleaned


def _assert_no_username_conflict(db: Session, accounts: List[Dict[str, Any]]) -> None:
    """本机用户名冲突必须在建组织之前拒绝，避免失败记录提交出组织/账号半成品。"""
    usernames = [item["username"] for item in accounts]
    existing_username = db.query(User.username).filter(User.username.in_(usernames)).first()
    if existing_username is not None:
        raise AccountPackageBusinessError(
            f"用户名已存在: {existing_username[0]}", code="AP_USERNAME_TAKEN", status=409
        )


def _credential_valid_days(manifest: Dict[str, Any]) -> int:
    """解析凭据有效期；非法值必须在建组织/建号之前拒绝。

    历史实现直接 ``int(... or 30)``：非数字抛 ValueError → 500，负数让凭据
    立即过期，超大值等于永不过期。这里统一收敛为 1..3650 天。
    """
    raw = (manifest.get("policy") or {}).get("credential_valid_days")
    if raw is None or raw == "":
        return 30
    if isinstance(raw, bool):
        raise AccountPackageBusinessError(
            "凭据有效期必须为整数天数", code="AP_BAD_PACKAGE", status=400
        )
    try:
        days = int(raw)
    except (TypeError, ValueError) as exc:
        raise AccountPackageBusinessError(
            "凭据有效期必须为整数天数", code="AP_BAD_PACKAGE", status=400
        ) from exc
    if not 1 <= days <= 3650:
        raise AccountPackageBusinessError(
            "凭据有效期需在 1-3650 天之间", code="AP_BAD_PACKAGE", status=400
        )
    return days


class AccountPackageService:
    def __init__(self, db: Session):
        self.db = db

    @staticmethod
    def package_dir() -> Path:
        # 2026-12-15：数据目录不可创建（只读介质/权限/磁盘满）此前为裸 OSError → 500
        # "服务器内部错误"。收敛为可操作的 AP_IO_ERROR（下载/签发共用）。
        try:
            path = get_runtime_uploads_path("account_packages")
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.exception("账号包目录不可用")
            raise AccountPackageBusinessError(
                "账号包目录不可用，请检查数据目录写入权限与磁盘空间",
                code="AP_IO_ERROR",
                status=500,
            ) from exc
        return path

    @classmethod
    def package_path(cls, package_id: str) -> Path:
        # package_id 仅允许 UUID 形态，避免路径穿越。
        try:
            uuid.UUID(str(package_id))
        except (ValueError, TypeError) as exc:
            raise AccountPackageBusinessError("非法包 ID", code="AP_BAD_PACKAGE") from exc
        return cls.package_dir() / f"account-package-{package_id}.apkg"

    # ---- P4：失败尝试台账（消费 ACCOUNT_PACKAGE_MAX_ATTEMPTS）----
    # subject_key 形如 export:<签发人id> / import:<目标机机器码>。导入维度选机器码而非
    # package_id，因为口令错误时 package_id 还在密文里读不到，机器码是唯一稳定可得的身份。

    @staticmethod
    def attempt_subject(kind: str, identity: Any) -> str:
        return f"{kind}:{str(identity or '').strip().upper()}"

    def _attempt_row(self, subject_key: str) -> Optional[AccountPackageAttempt]:
        return self.db.query(AccountPackageAttempt).filter(
            AccountPackageAttempt.subject_key == subject_key
        ).first()

    def check_attempt_allowed(self, subject_key: str, *, now: Optional[datetime] = None) -> None:
        """锁定中或重试过快则抛 429；锁过期自动清零放行。"""
        row = self._attempt_row(subject_key)
        if row is None:
            return
        moment = now or utcnow()
        if row.locked_until is not None:
            if row.locked_until > moment:
                raise AccountPackageBusinessError(
                    "账号包操作失败次数过多，已临时锁定，请稍后再试",
                    code="AP_ATTEMPTS_EXCEEDED", status=429,
                )
            row.locked_until = None
            row.fail_count = 0
            row.last_error = None
            row.last_attempt_at = None
            safe_commit(self.db)
            return
        interval = float(settings.ACCOUNT_PACKAGE_ATTEMPT_INTERVAL_SECONDS or 0)
        if interval > 0 and row.fail_count and row.last_attempt_at is not None:
            elapsed = (moment - row.last_attempt_at).total_seconds()
            if elapsed < interval:
                raise AccountPackageBusinessError(
                    "账号包操作过于频繁，请稍后再试", code="AP_RATE_LIMITED", status=429
                )

    def record_attempt_failure(
        self, subject_key: str, error_code: str, *, now: Optional[datetime] = None
    ) -> None:
        """累计一次失败；达到阈值写 locked_until。MAX_ATTEMPTS<=0 视为关闭锁定。"""
        moment = now or utcnow()
        row = self._attempt_row(subject_key)
        if row is None:
            row = AccountPackageAttempt(subject_key=subject_key, fail_count=0)
            self.db.add(row)
        row.fail_count = int(row.fail_count or 0) + 1
        row.last_error = (error_code or "")[:64]
        row.last_attempt_at = moment
        max_attempts = int(settings.ACCOUNT_PACKAGE_MAX_ATTEMPTS or 0)
        lockout_minutes = int(settings.ACCOUNT_PACKAGE_LOCKOUT_MINUTES or 0)
        if max_attempts > 0 and row.fail_count >= max_attempts:
            row.locked_until = moment + timedelta(minutes=max(lockout_minutes, 1))
        safe_commit(self.db)

    def record_attempt_success(self, subject_key: str) -> None:
        """成功即清空窗口：速率闸门只惩罚连续失败，不影响正常操作节奏。"""
        row = self._attempt_row(subject_key)
        if row is None:
            return
        row.fail_count = 0
        row.locked_until = None
        row.last_error = None
        row.last_attempt_at = None
        safe_commit(self.db)

    def export_package(
        self,
        *,
        package_id: str,
        organization_code: str,
        organization_name: str,
        parent_code: str,
        admin_username: str,
        admin_full_name: str,
        target_machine_code: str,
        grants: Dict[str, str],
        password: str,
        issued_by: User,
        valid_days: Optional[int] = None,
        accounts: Optional[List[Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        if not settings.ACCOUNT_PACKAGE_ENABLED:
            raise AccountPackageBusinessError("账号开通包功能未启用", code="AP_DISABLED", status=403)
        try:
            private_key_hex = account_package_keys.local_private_key(create=True)
        except account_package_keys.AccountPackageKeyError as exc:
            raise AccountPackageBusinessError(
                f"本机签发密钥不可用：{exc}", code="AP_SIGNING_MISSING", status=403
            ) from exc
        if not private_key_hex:
            raise AccountPackageBusinessError("本机签发密钥不可用", code="AP_SIGNING_MISSING", status=403)
        if len(password or "") < settings.ACCOUNT_PACKAGE_MIN_PASSWORD:
            raise AccountPackageBusinessError("包口令长度不足", code="AP_PASSWORD_WEAK")
        if not any(ch.isalpha() for ch in password) or not any(ch.isdigit() for ch in password):
            raise AccountPackageBusinessError("包口令必须同时包含字母和数字", code="AP_PASSWORD_WEAK")
        org = self.db.query(Organization).filter(Organization.code == organization_code).first()
        if org is None:
            raise AccountPackageBusinessError("目标组织不存在", code="AP_ORG_NOT_FOUND", status=404)
        grants = _normalize_grants(grants)
        if not grants:
            raise AccountPackageBusinessError(
                "请至少勾选一个页面或功能再签发", code="AP_GRANT_EMPTY"
            )

        # P3：单包可携带多个账号；每个账号独立 128-bit OTP，明文只在本次响应返回。
        raw_accounts = accounts or [
            {
                "username": admin_username,
                "full_name": admin_full_name,
                "role": "admin",
                "data_scope": "org",
            }
        ]
        credentials, items = _build_export_accounts(self.db, raw_accounts, grants)
        manifest = build_manifest(
            package_id=package_id,
            organization_code=organization_code,
            organization_name=organization_name or org.name or organization_code,
            parent_code=parent_code,
            target_machine_code=_normalize_machine(target_machine_code),
            valid_days=valid_days if valid_days is not None else settings.ACCOUNT_PACKAGE_TTL_DAYS,
            grants=grants,
            credential_valid_days=settings.ACCOUNT_PACKAGE_CREDENTIAL_VALID_DAYS,
            items=items,
        )
        raw = _seal_or_fail(manifest, password, private_key_hex)
        issuer_org = None
        if getattr(issued_by, "organization_id", None):
            issuer_org = self.db.query(Organization).filter(
                Organization.id == issued_by.organization_id
            ).first()
        path = self.package_path(package_id)
        existed = path.exists()
        try:
            _write_or_fail(path, raw)
            head = _inspect_or_fail(raw)
            record = AccountPackageExport(
                package_id=package_id,
                format_version=1,
                issuer_org_code=getattr(issuer_org, "code", None) or "",
                issuer_user_id=getattr(issued_by, "id", None),
                target_org_code=organization_code,
                binding_mode="machine",
                target_machine_code=_normalize_machine(target_machine_code),
                kdf_iterations=settings.ACCOUNT_PACKAGE_KDF_ITERATIONS,
                payload_sha256=head["manifest_sha256"],
                expires_at=datetime.fromisoformat(manifest["expires_at"]) if manifest.get("expires_at") else None,
                state="active",
                meta={"item_count": len(items), "grant_count": len(grants), "package_password_set": True},
            )
            _commit_or_fail(self.db, record)
        except Exception:
            # 写文件/自检/台账落库任一步失败都不得留下本次新建的孤儿 .apkg；
            # 若同名包此前已存在则保留（不得误删已有文件）。
            if not existed:
                _discard_package_file_quietly(path)
            raise
        return {
            "package_id": package_id,
            "file_name": path.name,
            "expires_at": manifest["expires_at"],
            # 兼容单账号调用方；多账号以 accounts 为准（OTP 只出现这一次）。
            "one_time_password": credentials[0]["one_time_password"],
            "admin_username": credentials[0]["username"],
            "accounts": credentials,
            "authorization": authorization_summary(grants),
            "download_path": f"/api/v1/account-packages/{package_id}/download",
            "signer_public_key": head.get("signer_public_key") or "",
            "signer_fingerprint": _safe_fingerprint(head.get("signer_public_key")),
        }

    def local_open(
        self,
        *,
        organization_id: int,
        grants: Dict[str, str],
        accounts: Optional[List[Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        """单机版「本机直接开通」：在同一台机器建号并把页面授权写入单位矩阵。

        完全单机的麒麟部署没有第二台机器可导入，而跨机账号包的导入要求“目标组织
        不存在”——同一台机器上目标组织已存在，整条签发/导入链在单机版根本走不通。
        这里复用同一套授权推导（:func:`validate_manifest_grants`）、账号校验与口令
        哈希（``_build_export_accounts``），只跳过加密包、机器码绑定与包口令。
        """
        if not settings.ACCOUNT_PACKAGE_ENABLED:
            raise AccountPackageBusinessError(
                "账号开通包功能未启用", code="AP_DISABLED", status=403
            )
        org = self.db.query(Organization).filter(Organization.id == organization_id).first()
        if org is None:
            raise AccountPackageBusinessError("目标组织不存在", code="AP_ORG_NOT_FOUND", status=404)
        grants = _normalize_grants(grants)
        if not grants:
            raise AccountPackageBusinessError(
                "请至少勾选一个页面或功能再开通", code="AP_GRANT_EMPTY"
            )
        if not accounts:
            raise AccountPackageBusinessError("请至少填写一个待开通账号", code="AP_ACCOUNTS_EMPTY")
        credentials, items = _build_export_accounts(self.db, accounts, grants)
        user_service = UserService(self.db)
        credential_expires_at = utcnow() + timedelta(
            days=settings.ACCOUNT_PACKAGE_CREDENTIAL_VALID_DAYS
        )
        users = []
        for item in items:
            try:
                users.append(
                    user_service.create_user_with_password_hash(
                        item["username"],
                        item["credential_hash"],
                        role=item["role"],
                        organization_id=org.id,
                        data_scope=item["data_scope"],
                        full_name=item.get("full_name"),
                        credential_expires_at=credential_expires_at,
                        allowed_menus=item.get("allowed_menus"),
                        commit=False,
                    )
                )
            except ValueError as exc:
                self.db.rollback()
                raise AccountPackageBusinessError(
                    str(exc), code="AP_USERNAME_TAKEN", status=409
                ) from exc
        # 与「单位授权」同一张表（org_grants）：本页授权即该单位最终生效矩阵（替换语义）。
        self.db.query(OrgGrant).filter(OrgGrant.organization_id == org.id).delete()
        for module_key, level in grants.items():
            self.db.add(OrgGrant(organization_id=org.id, module_key=module_key, level=level))
        org.grant_version = int(org.grant_version or 0) + 1
        try:
            self.db.commit()
        except SQLAlchemyError as exc:
            self.db.rollback()
            logger.error("本机开通账号落库失败", exc_info=True)
            raise AccountPackageBusinessError(
                "账号开通写入数据库失败，请稍后重试或联系管理员",
                code="AP_DB_ERROR",
                status=500,
            ) from exc
        clear_cache()
        return {
            "is_local": True,
            "organization_id": org.id,
            "organization_code": org.code,
            "organization_name": org.name,
            "grant_version": org.grant_version,
            "accounts": credentials,
            "authorization": authorization_summary(grants),
        }

    def preview(
        self,
        raw: bytes,
        *,
        password: str,
        machine_code: str,
        require_trusted_signer: bool = False,
    ) -> Dict[str, Any]:
        _head, signer, signer_trusted, trusted_keys = _signature_trust(raw)
        candidates = ([signer] if signer else []) + trusted_keys
        manifest = open_package(
            raw,
            password=password,
            public_key_hex=candidates or None,
        )
        if not signer:
            # 旧包：只有本机信任公钥能验通，open_package 已证明来源可信。
            signer_trusted = bool(trusted_keys)
        if require_trusted_signer:
            _assert_anonymous_signer_trusted(signer_trusted)
        if _normalize_machine(manifest.get("target_machine_code")) != _normalize_machine(machine_code):
            raise AccountPackageBusinessError("账号包与当前机器不匹配", code="AP_MACHINE_MISMATCH", status=403)
        grants = _normalize_grants(manifest.get("grants"))
        accounts = _validated_accounts(manifest, grants)
        org = self.db.query(Organization).filter(
            Organization.code == manifest.get("organization_code")
        ).first()
        if org is None and not manifest.get("organization_name"):
            raise AccountPackageBusinessError("包内缺少组织名称", code="AP_ORG_NOT_FOUND", status=404)
        return {
            "package_id": manifest.get("package_id"),
            "organization_code": manifest.get("organization_code"),
            "organization_name": manifest.get("organization_name"),
            "parent_code": manifest.get("parent_code"),
            "expires_at": manifest.get("expires_at"),
            "admin": _safe_name(accounts[0]),
            "accounts": [_safe_name(item) for item in accounts],
            "grants": grants,
            "authorization": authorization_summary(grants),
            "organization_exists": org is not None,
            "signer_public_key": signer,
            "signer_fingerprint": account_package_keys.key_fingerprint(signer) if signer else "",
            "signer_trusted": signer_trusted,
            "trust_required": bool(signer) and not signer_trusted,
        }

    def confirm(
        self,
        raw: bytes,
        *,
        password: str,
        machine_code: str,
        confirmed_fingerprint: Optional[str] = None,
        require_trusted_signer: bool = False,
    ) -> Dict[str, Any]:
        _head, signer, signer_trusted, trusted_keys = _signature_trust(raw)
        if require_trusted_signer:
            # 登录页匿名导入：签发机必须在信任范围内，不得用指纹确认现场扩权。
            if signer:
                _assert_anonymous_signer_trusted(signer_trusted)
        else:
            _assert_signer_trusted(signer, signer_trusted, confirmed_fingerprint)
        candidates = ([signer] if signer else []) + trusted_keys
        manifest = open_package(
            raw,
            password=password,
            public_key_hex=candidates or None,
        )
        if not signer:
            signer_trusted = bool(trusted_keys)
        if require_trusted_signer:
            _assert_anonymous_signer_trusted(signer_trusted)
        if _normalize_machine(manifest.get("target_machine_code")) != _normalize_machine(machine_code):
            raise AccountPackageBusinessError("账号包与当前机器不匹配", code="AP_MACHINE_MISMATCH", status=403)
        package_id = str(manifest.get("package_id") or "")
        if self.db.query(AccountPackageReceipt.id).filter(
            AccountPackageReceipt.package_id == package_id
        ).first() is not None:
            raise AccountPackageBusinessError("该账号包已在本机导入", code="AP_ALREADY_IMPORTED", status=409)
        grants = _normalize_grants(manifest.get("grants"))
        accounts = _validated_accounts(manifest, grants)
        valid_days = _credential_valid_days(manifest)

        # 本机用户名冲突必须在建组织之前拒绝：此前拖到建号时才抛 ValueError，
        # 已 flush 的组织/前序账号会被失败记录 committed，形成半成品。
        _assert_no_username_conflict(self.db, accounts)

        code = str(manifest.get("organization_code") or "")
        org, created_organization = _ensure_target_organization(self.db, manifest, code)
        code = org.code or code

        users = []
        user_service = UserService(self.db)
        credential_expires_at = utcnow() + timedelta(days=valid_days)
        for item in accounts:
            try:
                users.append(user_service.create_user_with_password_hash(
                    item["username"],
                    item["credential_hash"],
                    role=item["role"],
                    organization_id=org.id,
                    data_scope=item["data_scope"],
                    full_name=item.get("full_name"),
                    credential_expires_at=credential_expires_at,
                    allowed_menus=item.get("allowed_menus"),
                    commit=False,
                ))
            except ValueError as exc:
                self.db.rollback()
                raise AccountPackageBusinessError(str(exc), code="AP_USERNAME_TAKEN", status=409) from exc

        if created_organization:
            # 只有包内授权非空才激活矩阵；空 grants 绝不能把组织切到“仅授权矩阵可见”。
            for module_key, level in grants.items():
                self.db.add(OrgGrant(organization_id=org.id, module_key=module_key, level=level))
            org.grant_version = 1 if grants else 0
        else:
            _merge_org_grants(self.db, org, grants)

        receipt = AccountPackageReceipt(
            package_id=package_id,
            machine_code=_normalize_machine(machine_code),
            issuer_org_code=manifest.get("parent_code"),
            target_org_code=code,
            activated_org_id=org.id,
            activated_user_id=getattr(users[0], "id", None) if users else None,
            state="used",
        )
        self.db.add(receipt)
        try:
            self.db.commit()
        except IntegrityError as exc:  # 唯一索引兜底并发 confirm
            self.db.rollback()
            raise AccountPackageBusinessError(
                "该账号包已在本机导入或写入冲突", code="AP_ALREADY_IMPORTED", status=409
            ) from exc
        except SQLAlchemyError as exc:
            # 磁盘满 / 数据库锁 / NOT NULL 等真实故障不能伪装成“已导入”，
            # 否则现场会反复重试同一个包而不去处理底层故障。
            self.db.rollback()
            logger.error("账号包导入落库失败", exc_info=True)
            raise AccountPackageBusinessError(
                "账号包写入数据库失败，请稍后重试或联系管理员",
                code="AP_DB_ERROR",
                status=500,
            ) from exc
        clear_cache()
        # 来源信任一旦由人工核对确认，就持久化到本机信任列表：后续同一签发机的包
        # 不再要求重复核对。持久化失败不影响本次已落库的导入，下次会再次要求核对。
        signer_trusted = _persist_signer_trust(signer, signer_trusted)
        return {
            "package_id": package_id,
            "organization_id": org.id,
            "organization_code": org.code,
            "organization_created": created_organization,
            "authorization": authorization_summary(grants),
            "signer_fingerprint": account_package_keys.key_fingerprint(signer) if signer else "",
            "signer_trusted": signer_trusted,
            "users": [
                {
                    "user_id": getattr(user, "id", None),
                    "username": getattr(user, "username", None),
                    "must_change_password": True,
                }
                for user in users
            ],
        }

    def list_exports(self, issuer_org_code: Optional[str], limit: int = 50) -> List[AccountPackageExport]:
        query = self.db.query(AccountPackageExport)
        if issuer_org_code:
            query = query.filter(AccountPackageExport.issuer_org_code == issuer_org_code)
        return query.order_by(AccountPackageExport.id.desc()).limit(limit).all()

    def list_receipts(
        self,
        limit: int = 200,
        offset: int = 0,
        target_org_code: Optional[str] = None,
    ) -> List[AccountPackageReceipt]:
        """回执列表（分页）；默认 200 条，避免台账增长后整表读入内存。

        ``target_org_code`` 非空时仅返回该目标单位的回执（普通管理员越权隔离）；
        ``None`` 表示不过滤（超管全量）。
        """
        query = self.db.query(AccountPackageReceipt)
        if target_org_code is not None:
            query = query.filter(AccountPackageReceipt.target_org_code == target_org_code)
        return (
            query.order_by(AccountPackageReceipt.id.desc())
            .offset(max(0, int(offset)))
            .limit(int(limit))
            .all()
        )

    def count_receipts(self, target_org_code: Optional[str] = None) -> int:
        query = self.db.query(AccountPackageReceipt.id)
        if target_org_code is not None:
            query = query.filter(AccountPackageReceipt.target_org_code == target_org_code)
        return int(query.count() or 0)

    def revoke(self, package_id: str, reason: str) -> AccountPackageExport:
        record = self.db.query(AccountPackageExport).filter(
            AccountPackageExport.package_id == package_id
        ).first()
        if record is None:
            raise AccountPackageBusinessError("账号包不存在", code="AP_NOT_FOUND", status=404)
        if record.state == "revoked":
            # 重复撤销曾覆盖首次撤销时间与原因，审计链被改写成"最后一次操作"。
            raise AccountPackageBusinessError(
                "该账号包已撤销", code="AP_ALREADY_REVOKED", status=409
            )
        record.state = "revoked"
        record.revoked_at = utcnow()
        record.revoke_reason = reason[:500]
        safe_commit(self.db)
        return record
