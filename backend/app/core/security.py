"""
安全模块

提供:
- JWT token 生成与验证
- 密码哈希与校验
- FastAPI 认证依赖
- 安全中间件
- 密码策略
"""

import logging
from contextlib import ExitStack
import os
import re
import secrets
import string
import sys
from datetime import datetime, timedelta, timezone
from typing import Optional

logger = logging.getLogger(__name__)

# ── passlib + bcrypt 兼容性补丁 ──
# bcrypt 4.1+ 对 >72 字节密码抛出 ValueError，passlib 1.7.4 的 bug 检测代码未适配
# bcrypt 5.x 移除了 __about__ 模块，导致 passlib 无法读取版本号而回退到纯 Python
# 实现（验证密码耗时 20-60 秒），见: https://github.com/pyca/bcrypt/issues/684
# 注意：bcrypt>=4.2.0 已在 requirements.txt 中声明，以下补丁在 4.1+ 上为活代码。
# 2026-12-14：bcrypt 的 C 扩展是 **PyO3 模块，同一解释器进程内只能初始化一次**。
# 一旦 `sys.modules` 中的 `bcrypt` / `bcrypt._bcrypt` 被清除（模块热重载、测试隔离、
# 部分打包环境的导入器实现），后续任何 `import bcrypt` 都会抛
# `ImportError: PyO3 modules compiled for CPython 3.8 or older may only be
# initialized once per interpreter process`。
# 旧实现把这个异常吞掉，随后 `_hash_bcrypt`/`_verify_bcrypt` 在**函数体内再次
# `import bcrypt`**，必然二次初始化失败 → 账号包签发、登录校验、改密全部返回
# 500「服务器内部错误」，页面只显示"服务器错误"，管理员无从下手。
#
# 修复：首次成功导入后把模块对象**钉在 builtins 上**（不随 sys.modules 清除而失效），
# 本模块被重新导入时直接复用该对象，永不触发二次初始化。
_BCRYPT_CACHE_KEY = "_mrrs_bcrypt_module"
_bcrypt_import_error = None
try:
    import bcrypt as _bcrypt

    import builtins as _builtins

    if getattr(_builtins, _BCRYPT_CACHE_KEY, None) is None:
        setattr(_builtins, _BCRYPT_CACHE_KEY, _bcrypt)

    # bcrypt 5.x: 注入缺失的 __about__ 让 passlib 正常识别版本并加载 C 扩展。
    # 用 setattr/getattr 而不是属性赋值：__about__ 是运行时注入的动态属性，
    # 直接写 `_bcrypt.__about__ = ...` 会让 mypy 报 attr-defined（模块里压根没声明它）。
    if not hasattr(_bcrypt, '__about__'):
        import types as _types

        _about = _types.ModuleType('__about__')
        setattr(_about, '__version__', getattr(_bcrypt, '__version__', '0.0'))
        setattr(_bcrypt, '__about__', _about)

    # 使用元组比较避免字符串比较的字典序问题（如 '4.10' < '4.2'）
    _bcrypt_version = tuple(
        int(x) for x in str(getattr(_bcrypt, '__version__', '0.0')).split('.')[:2] if x.isdigit()
    )
    if _bcrypt_version >= (4, 1):
        import passlib.handlers.bcrypt as _pb
        _orig_finalize = _pb._BcryptCommon._finalize_backend_mixin.__func__

        def _patched_finalize(cls, name, dryrun):
            try:
                return _orig_finalize(cls, name, dryrun)
            except Exception as exc:  # noqa: BLE001 - 任何后端检测失败都跳过（原 (ValueError, Exception) 冗余）
                logger.warning('_patched_finalize 兜底失败（已降级）: %s', exc, exc_info=True)
                return True  # 跳过 passlib 的 bcrypt wrap-bug 检测

        _pb._BcryptCommon._finalize_backend_mixin = classmethod(_patched_finalize)
except ValueError:
    logger.debug("bcrypt版本兼容检测跳过（版本不匹配），不影响正常使用")
except Exception as e:  # noqa: BLE001 - 兜底：任何异常都不得让安全模块导入失败
    _bcrypt_import_error = e
    logger.error("安全模块bcrypt兼容补丁异常: %s", e, exc_info=True)

from fastapi import Depends, HTTPException, Request, status  # noqa: E402
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer  # noqa: E402
import jwt  # noqa: E402  # PyJWT（替代 python-jose，CVE-2024-33663/33664 修复）
from jwt import InvalidTokenError as JWTError  # noqa: E402  # 兼容别名
from passlib.context import CryptContext  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from app.core.database import get_db  # noqa: E402
from app.utils.env_utils import parse_env_int  # noqa: E402


# ── 常量 ──
# 永远不应在生产中硬编码密钥。如果 SECRET_KEY 仍为空（理论上不应发生，
# 因为 config.py 会在模块加载时调用 ensure_runtime_secrets），
# 则生成一个进程内随机密钥并记录严重错误。
def _ensure_secret_key() -> str:
    """确保证书签名密钥可用 — 终极回退。"""
    import secrets as _secrets
    # config.py 已通过 ensure_runtime_secrets() 处理了正常路径。
    # 到达这里意味着配置系统未初始化 — 生成临时密钥 + 错误日志。
    key = os.environ.get("JWT_SECRET_KEY", "") or os.environ.get("SECRET_KEY", "")
    if not key:
        key = _secrets.token_hex(32)
        logger.critical(
            "所有密钥来源均已耗尽，生成了临时会话密钥 — "
            "服务重启后所有 JWT Token 将失效。请检查 runtime_secrets.json 是否存在且权限正确。"
        )
    return key


# 使用统一的 settings.SECRET_KEY，确保与 token_manager 等模块一致
try:
    from app.core.config import settings as _settings
    SECRET_KEY = _settings.SECRET_KEY or _ensure_secret_key()
    ALGORITHM = getattr(_settings, "ALGORITHM", "HS256")
except Exception as _settings_err:  # pragma: no cover - 模块导入期 config 导入失败才可达（论证见下方注释）
    # 不可达防御：仅在模块导入期 app.core.config 导入失败时执行。
    # 运行/测试进程中 config 恒可导入；强制触发需 reload 本模块，
    # 会替换 get_current_user 单例身份（全 app 依赖与 dependency_overrides
    # 均按对象身份绑定），风险高于收益，故声明豁免。
    logger.warning("Failed to load settings for SECRET_KEY, falling back to env vars: %s", _settings_err)
    SECRET_KEY = _ensure_secret_key()
    ALGORITHM = "HS256"
# 令牌有效期：环境变量非数字时回退默认并记 warning。此处是**模块导入期**执行，
# 裸 int() 会让一处笔误（如 ACCESS_TOKEN_EXPIRE_MINUTES=8h）直接以 ImportError
# 让整个后端无法启动，且报错形态与真实原因严重脱节。
ACCESS_TOKEN_EXPIRE_MINUTES = parse_env_int("ACCESS_TOKEN_EXPIRE_MINUTES", 480)
# 与 config.REFRESH_TOKEN_EXPIRE_DAYS 保持同一默认值（30 天长期会话）；
# 本常量供 create_refresh_token 使用，禁止再出现 7/30 双默认值。
REFRESH_TOKEN_EXPIRE_DAYS = parse_env_int("REFRESH_TOKEN_EXPIRE_DAYS", 30)

# 角色常量（4 个实用角色；历史角色值统一通过 constants.py normalize_role() 归一化）
ROLE_SUPER_ADMIN = "super_admin"
ROLE_ADMIN = "admin"
ROLE_USER = "user"
ROLE_VIEWER = "viewer"

ALL_ROLES = [
    ROLE_SUPER_ADMIN,
    ROLE_ADMIN,
    ROLE_USER,
    ROLE_VIEWER,
]

ADMIN_ROLES = {ROLE_SUPER_ADMIN, ROLE_ADMIN}

# ── 密码上下文 ──
from app.core.config import settings as _config  # noqa: E402

# 哈希轮数由 settings.BCRYPT_ROUNDS 提供（此前该配置零消费，R28 低危项）；
# 默认 12 与 passlib bcrypt 默认一致，故默认配置下哈希产物与既有库完全兼容
# （bcrypt 哈希自带 cost 前缀，校验时按哈希内 cost 进行，调高只影响新哈希）。
# 兼容保留：内部已改用 bcrypt 直连（见 _hash_bcrypt / _verify_bcrypt）。
# 保留该对象是为了不打断任何外部/测试引用，**新增代码请勿再依赖它**。
pwd_context = CryptContext(
    schemes=["bcrypt"],
    deprecated="auto",
    bcrypt__rounds=_config.BCRYPT_ROUNDS,
)

# ── Bearer token 提取 ──
security_scheme = HTTPBearer(auto_error=False)

# ── bcrypt 密码长度限制 ──
_BCRYPT_MAX_BYTES = 72


# ══════════════════════════════════════════════════════════════
#  密码操作
# ══════════════════════════════════════════════════════════════


def _truncate_password(password: str) -> str:
    """截断密码到 bcrypt 最大长度（72 字节），防止 bcrypt 5.x 抛出 ValueError"""
    encoded = password.encode("utf-8")
    if len(encoded) > _BCRYPT_MAX_BYTES:
        return encoded[:_BCRYPT_MAX_BYTES].decode("utf-8", errors="ignore")
    return password


def _bcrypt_impl():
    """取 bcrypt 模块：**优先复用模块级已导入对象**，仅在缺失时才真导入。

    2026-12-14 修复（麒麟现场「签发账户包提示服务器错误」的根因之一）：
    旧实现在每个函数体内 `import bcrypt as _bcrypt_impl`。bcrypt 的 C 扩展是
    PyO3 模块，**同一解释器进程内只能初始化一次**；一旦 `sys.modules` 中的
    `bcrypt` / `bcrypt._bcrypt` 被清除（测试隔离、模块热重载、部分打包环境
    的导入器实现都会这样做），函数内的再次 import 会重新初始化 PyO3 扩展并抛
    `ImportError: PyO3 modules compiled for CPython 3.8 or older may only be
    initialized once per interpreter process`。

    该 ImportError 冒泡后，账号包签发（`get_password_hash` 为每个账号生成初始口令
    哈希）、登录校验、改密等**全部密码操作**都会返回 500「服务器内部错误」，
    页面只显示"服务器错误"，管理员无从下手。

    现改为复用模块级对象（模块级导入只发生一次），彻底规避二次初始化。
    """
    # ① 模块级已导入对象（正常路径）
    module = globals().get("_bcrypt")
    if module is not None:
        return module
    # ② builtins 上的进程级缓存：本模块被重新导入、且 sys.modules 已清除 bcrypt 时，
    #    复用首次导入的对象，避免 PyO3 二次初始化。
    import builtins

    module = getattr(builtins, _BCRYPT_CACHE_KEY, None)
    if module is not None:
        return module
    # ③ sys.modules 中仍有
    module = sys.modules.get("bcrypt")
    if module is not None:
        return module
    # ④ 全部缺失：此时再 import 会重新初始化 PyO3 扩展并抛 ImportError，
    #    这里主动拦截并给出**可诊断**的错误，而不是让 500 冒泡到页面。
    raise RuntimeError(
        "bcrypt 模块不可用（"
        + (f"模块级导入失败: {type(_bcrypt_import_error).__name__}: {_bcrypt_import_error}"
           if _bcrypt_import_error is not None else "sys.modules 中不存在且无法重新导入")
        + "）。密码学依赖缺失或被重复初始化，请检查 bcrypt 安装与运行环境"
    )


def _hash_bcrypt(password: str) -> str:
    """bcrypt 直连哈希（替代 passlib，规避其后端版本探测的不稳定性）。

    产物格式与 passlib 完全一致（`$2b$<cost>$`），历史哈希无需迁移。
    """
    impl = _bcrypt_impl()

    encoded = _truncate_password(password).encode("utf-8")
    return impl.hashpw(encoded, impl.gensalt(rounds=_config.BCRYPT_ROUNDS)).decode("ascii")


def _verify_bcrypt(plain_password: str, hashed_password: str) -> bool:
    """bcrypt 直连校验；哈希格式非法时抛 ValueError（由调用方转成 False）。"""
    impl = _bcrypt_impl()

    encoded = _truncate_password(plain_password).encode("utf-8")
    return impl.checkpw(encoded, hashed_password.encode("utf-8"))


def get_password_hash(password: str) -> str:
    """生成密码哈希"""
    return _hash_bcrypt(password)


def hash_password(password: str) -> str:
    """生成密码哈希（别名）"""
    return get_password_hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """校验密码"""
    try:
        return _verify_bcrypt(plain_password, hashed_password)
    except ValueError:
        return False  # 哈希格式不匹配（非 bcrypt 产物 / 空串 / 非 ASCII）
    except Exception as e:
        logger.critical("密码验证模块故障，可能影响所有用户登录: %s", e, exc_info=True)
        raise


def generate_password(length: int = 12, exclude_ambiguous: bool = False) -> str:
    """生成随机密码。

    长度收敛到 8..128：下限是口令强度要求，上限防止调用方传入极大值导致
    生成循环长时间占用 CPU（历史上无上限）。
    """
    length = max(8, min(int(length), 128))
    if exclude_ambiguous:
        alphabet = "abcdefghijkmnpqrstuvwxyzACDEFGHJKLMNPQRSTUVWXYZ23456789!@#$%"
    else:
        alphabet = string.ascii_letters + string.digits + "!@#$%"
    while True:
        password = "".join(secrets.choice(alphabet) for _ in range(length))
        # 强制包含大写、小写、数字、特殊字符
        has_special = any(not c.isalnum() for c in password)
        if (
            any(c.isupper() for c in password)
            and any(c.islower() for c in password)
            and any(c.isdigit() for c in password)
            and has_special
        ):
            return password


# 向后兼容别名
generate_temp_password = generate_password


# ══════════════════════════════════════════════════════════════
#  敏感字段与日志脱敏
# ══════════════════════════════════════════════════════════════

SENSITIVE_FIELDS = {
    "password", "secret", "token", "key", "authorization",
    "credit_card", "ssn", "id_card", "phone", "email",
}


def sanitize_log_data(data: dict) -> dict:
    """清理日志数据中的敏感信息。

    Args:
        data: 原始数据字典

    Returns:
        已脱敏的数据字典
    """
    import copy

    sanitized = copy.deepcopy(data)
    for key in sanitized:
        key_lower = key.lower()
        if any(s in key_lower for s in SENSITIVE_FIELDS):
            sanitized[key] = "[REDACTED]"
    return sanitized


# ══════════════════════════════════════════════════════════════
#  JWT Token 操作
# ══════════════════════════════════════════════════════════════


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """创建 JWT access token"""
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    to_encode.update({"exp": expire, "type": "access"})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def create_refresh_token(data: dict) -> str:
    """创建 JWT refresh token"""
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)
    to_encode.update({"exp": expire, "type": "refresh"})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def decode_token(token: str) -> Optional[dict]:
    """解码 JWT token"""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return payload
    except JWTError as e:
        logger.debug(f"JWT 解码失败: {e}")
        return None


def build_auth_claims(user) -> dict:
    """构造 access/refresh 令牌的身份附加声明（token_version + role/uid）。

    W24 viewer 只读决策（2026-10-19）：中间件层必须在**不查数据库**的前提下
    判定当前令牌是否 viewer。历史令牌只含 sub/token_version，角色只存在于
    数据库 —— 中间件早于依赖解析（get_current_user 的 DB 查询在其后），
    因此把身份写成非保留声明随令牌下发。

    - role / uid / is_superuser：供 middleware.viewer_readonly 做只读判定；
    - token_version：既有强制下线（W1-T5）语义保持不变。

    旧令牌（升级前签发）没有 role 声明 → 中间件 fail-open 放行、由端点鉴权兜底；
    access token 8 小时自然过期、refresh 轮换后自动带新声明。
    """
    from app.core.constants import normalize_role

    return {
        "token_version": getattr(user, "token_version_safe", 0) or 0,
        "role": normalize_role(getattr(user, "role", None)),
        "uid": getattr(user, "id", None),
        "is_superuser": bool(getattr(user, "is_superuser", False)),
    }


# ══════════════════════════════════════════════════════════════
#  FastAPI 认证依赖
# ══════════════════════════════════════════════════════════════


# 首登强制改密期间仍放行的端点。
# 与前端 `router/guards.ts` 的 `changePasswordWhitelist` 对应，并补上
# 「完成改密所必需」的接口 —— 否则改密链路自己会被拦住（死锁）。
_MUST_CHANGE_PASSWORD_ALLOWED_PATH = re.compile(
    r"^/api/v1/(auth/(me|logout|refresh|csrf-token)|users/me|menus/accessible)$"
)
# 改密端点：仅放行「改自己」的那一个 id（管理员改他人密码同样要先完成首登改密）
_MUST_CHANGE_PASSWORD_OWN_PASSWORD_PATH = re.compile(r"^/api/v1/users/(\d+)/password$")


def _must_change_password_request_allowed(
    method: str, path: str, user_id: Optional[int] = None
) -> bool:
    """强制改密期间是否放行该请求。

    fail-closed：无法判定路径（``request`` 缺失，即非 HTTP 内部直调）时一并拦截。
    预检请求（OPTIONS）必须放行，否则跨域预检失败会让改密页自己发不出请求。
    """
    if method == "OPTIONS":
        return True
    if _MUST_CHANGE_PASSWORD_ALLOWED_PATH.match(path):
        return True
    matched = _MUST_CHANGE_PASSWORD_OWN_PASSWORD_PATH.match(path)
    return bool(matched and user_id is not None and matched.group(1) == str(user_id))


def enforce_credential_not_expired(user, now, request: Optional[Request] = None) -> None:
    """P3：账号开通包初始凭据过期即拒绝登录，并写登录失败审计。"""
    from datetime import datetime as _datetime

    from app.utils.audit_logger import AuditLogger
    from app.utils.time_utils import as_utc

    expires = getattr(user, "credential_expires_at", None)
    if not isinstance(expires, _datetime):
        return
    expires_utc = as_utc(expires)
    if expires_utc is None or expires_utc >= now:
        return
    AuditLogger.log_login(
        user_id=getattr(user, "id", 0),
        username=getattr(user, "username", ""),
        success=False,
        ip_address=None,
        user_agent=getattr(request, "headers", {}).get("user-agent") if request else None,
        failure_reason="初始凭据已过期",
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="初始凭据已过期：请联系管理员重置密码（重置后即可恢复登录）",
    )


def _enforce_must_change_password(user, request: Optional[Request]) -> None:
    """首登强制改密的服务端兜底（未通过则抛 403）。

    独立成函数是为了把判定分支从 ``get_current_user`` 里摘出去 —— 后者已承担
    令牌解码/黑名单/类型/版本等校验，内联本判定会让其 C901 复杂度越过 CI 门禁
    阈值（max-complexity=16）。
    """
    if not getattr(user, "must_change_password", False):
        return
    method = request.method if request is not None else ""
    path = request.url.path if request is not None else ""
    if not _must_change_password_request_allowed(method, path, getattr(user, "id", None)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="检测到初始密码未修改，请先完成修改密码后再使用系统",
        )


def _reject_inactive_user(user) -> None:
    """禁用账号立即失效（2026-10-29 审计，Important）。

    历史缺陷：is_active 只在 get_current_active_user 里校验，而全仓绝大多数端点
    依赖的是 get_current_user（后者使用面远大于前者）—— 管理员禁用账号后，
    该用户未过期的 access token 在有效期内仍可调用全部业务端点。

    把「账户停用」提升到与 token_version 同级：一经禁用，下一次请求即 403。
    独立成函数是为了不抬高 get_current_user 的圈复杂度（避免新增 C901）。
    """
    if hasattr(user, "is_active") and not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="账户已禁用，请联系管理员",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _resolve_token_space_id(payload: dict) -> str:
    """校验令牌声明的数据空间与当前请求空间一致且可服务。"""
    from app.core.space_context import InvalidSpaceId, get_current_space_id, token_space_id

    try:
        token_space = token_space_id(payload)
    except InvalidSpaceId:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="令牌空间标识非法，请重新登录",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if token_space != get_current_space_id():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="令牌空间不匹配，请重新登录",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if token_space != "default":
        from app.core.space_registry import get_space

        space = get_space(token_space)
        if space is None or space.status != "active":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="数据空间当前不可用",
                headers={"WWW-Authenticate": "Bearer"},
            )
    return token_space


def _reject_invalid_token_state(payload: dict, token_space: str) -> None:
    """认证唯一出口收口：吊销、令牌类型与 2FA 中间态校验（W1-T5 / 2026-09-06）。

    独立成函数以保持 ``get_current_user`` 的圈复杂度（flake8 C901 ≤16）；
    校验顺序与错误文案与历史行为逐字一致。
    """
    # W1-T5（ADR-0001）：认证唯一出口收口——吊销与类型校验。
    # 历史缺陷：本链路不查黑名单，登出/强制下线后的 token 直到自然过期前仍可用。
    _jti = payload.get("jti")
    if _jti:
        from app.core.token_blacklist import is_blacklisted

        # 默认空间保持旧的单参数调用形态（兼容既有测试替身与第三方 monkeypatch）。
        if token_space == "default":
            revoked = is_blacklisted(_jti)
        else:
            revoked = is_blacklisted(_jti, space_id=token_space)
        if revoked:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="令牌已被吊销，请重新登录",
                headers={"WWW-Authenticate": "Bearer"},
            )
    _token_type = payload.get("type")
    if _token_type is not None and _token_type != "access":
        # refresh 等其他类型令牌不得充当 access（无 type 的历史令牌放行兼容）
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="令牌类型不匹配",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # 2FA 中间态令牌不得充当 access（2026-09-06）。
    # 历史缺陷：`/auth/login` 在 2FA 挑战分支用 create_token_pair 签发 temp_token，
    # 其 `type` 仍是 "access"、且被当作普通 Bearer 令牌下发；而本链路只校验黑名单与
    # type，因此"只知道密码、拿不到 TOTP"的攻击者可直接拿 temp_token 调全部业务端点
    # 读写数据，甚至 POST /two-factor/disable 永久关掉二次验证——2FA 形同虚设。
    # 该令牌只允许喂给 /auth/two-factor/verify-login（那条链路走 decode_token，
    # 不经本依赖）。
    if payload.get("two_factor_pending"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="二次验证未完成，请先完成双因素认证",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security_scheme),
    db: Session = Depends(get_db),
    request: Request = None,
) -> Optional[object]:
    """
    获取当前登录用户（FastAPI 依赖）。

    从 Authorization: Bearer <token> 提取 JWT，解码后查询数据库。

    P1-2 性能优化：复用 ``get_db`` 注入的 Session，不再自建连接。FastAPI 的依赖
    缓存使本依赖与业务端点的 ``Depends(get_db)`` 解析为同一 Session（每请求 1 个
    DB 连接，而非原来的 2 个），且用户对象始终附着于该 Session，避免 detached
    语义。Session 生命周期统一由 ``get_db`` 管理（请求结束时关闭）。
    """
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="未提供认证凭证",
            headers={"WWW-Authenticate": "Bearer"},
        )

    payload = decode_token(credentials.credentials)
    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="无效或过期的令牌",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token_space = _resolve_token_space_id(payload)
    _reject_invalid_token_state(payload, token_space)

    raw_username = payload.get("sub")
    if not isinstance(raw_username, str) or not raw_username:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="无效的令牌内容",
        )
    username: str = raw_username

    # 延迟导入避免循环依赖
    from app.models.user import User

    # 会话获取（P1-2 性能优化 + 直接调用兼容）：
    # - FastAPI 依赖注入路径：``get_db`` 注入真实 Session，本依赖与业务端点复用同一
    #   Session（依赖缓存），无需自建连接，也无需在此关闭（生命周期归 ``get_db``）。
    # - 直接调用路径（如 ``app/api/v1/system/backup.py`` 的内部通道
    #   ``_jwt_user_from_request``、单元测试直调）：不会发生注入，``db`` 保持为
    #   ``Depends(get_db)`` 默认哨兵对象（非 Session 实例）。此时必须自建短生命周期
    #   会话并在结束时关闭，否则 ``db.query`` 抛
    #   ``AttributeError: 'Depends' object has no attribute 'query'``（历史缺陷）。
    _owns_session = not isinstance(db, Session)
    stack = ExitStack()
    try:
        if _owns_session:
            from app.core.space_registry import space_session

            db = stack.enter_context(space_session(token_space))
        user = db.query(User).filter(User.username == username).first()
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="用户不存在",
            )
        # 验证 token_version：支持强制下线所有会话
        # W1-T5 fail-closed：用户版本 >0 而 token 缺版本声明（旧版遗留/伪造）
        # 时拒绝，防止版本吊销机制被无声明令牌绕过
        current_version = getattr(user, "token_version_safe", 0) or 0
        token_version = payload.get("token_version")
        if token_version is None:
            if current_version > 0:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="令牌已失效（缺少版本声明），请重新登录",
                    headers={"WWW-Authenticate": "Bearer"},
                )
        elif int(token_version) != current_version:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="令牌已失效（版本不匹配），请重新登录",
                headers={"WWW-Authenticate": "Bearer"},
            )
        # 禁用账号必须立即失效（2026-10-29 审计，Important）—— 抽成独立函数
        # 以保持 get_current_user 的圈复杂度（flake8 C901 ≤16）。
        _reject_inactive_user(user)

        # 审计归因：将当前用户 ID 写入 ContextVar，供 SQLAlchemy 事件级审计
        # （audit_event_handler）在 commit/flush 时读取，实现写操作可追责到人。
        # ContextVar 为请求任务级隔离，请求结束后自动复位为默认值 None。
        try:
            from app.middleware.audit_context import set_current_user

            set_current_user(getattr(user, "id", None))
        except Exception as exc:  # noqa: BLE001 - 兜底但必须留痕
            logger.warning('get_current_user 兜底失败（已降级）: %s', exc, exc_info=True)
            # 审计归因不应阻断主流程
            pass

        # 首登强制改密的服务端强制（2026-10-06）。
        # 历史缺陷：`must_change_password` 只在登录响应里回传，改密拦截**仅由前端
        # router/guards.ts 收口** —— 直接 curl/脚本登录即可以最高权限调用全部业务
        # 端点，出厂口令「首登强制改密」形同虚设（该口令本身也是公开常识值）。
        _enforce_must_change_password(user, request)
        # B4：新主体的兼容期访问边界（旧账号无 principal_type，直接放行）
        from app.core.compat_boundary import enforce_compat_boundary_for_request

        enforce_compat_boundary_for_request(user, request)
        return user
    finally:
        # 仅关闭本依赖自建的会话；注入的会话由 get_db 统一关闭，避免误关共享连接
        stack.close()


async def get_current_active_user(
    current_user=Depends(get_current_user),
):
    """获取当前活跃用户（未禁用）"""
    if current_user is None:
        raise HTTPException(status_code=401, detail="未认证")
    if hasattr(current_user, "is_active") and not current_user.is_active:
        raise HTTPException(status_code=403, detail="账户已禁用")
    return current_user


def require_admin():
    """
    要求管理员权限（FastAPI 依赖工厂）。

    用法: Depends(require_admin()) — 注意有括号，返回依赖函数。
    """

    async def _admin_checker(
        current_user=Depends(get_current_active_user),
    ):
        if current_user is None:
            raise HTTPException(status_code=401, detail="未认证")
        role = getattr(current_user, "role", "")
        is_superuser = getattr(current_user, "is_superuser", False)
        if role not in ADMIN_ROLES and not is_superuser:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="需要管理员权限",
            )
        return current_user

    return _admin_checker


# ══════════════════════════════════════════════════════════════
#  工具函数
# ══════════════════════════════════════════════════════════════


# SQL 注入检测模式
SQL_INJECTION_PATTERNS = [
    r"(?i)(\bUNION\b.*\bSELECT\b)",
    r"(?i)(\bDROP\b\s+\bTABLE\b)",
    r"(?i)(\bALTER\b\s+\bTABLE\b)",
    r"(?i)(\bINSERT\b\s+\bINTO\b)",
    r"(?i)(\bDELETE\b\s+\bFROM\b)",
    r"(?i)(\bUPDATE\b\s+\bSET\b)",
    r"(?i)(\bEXEC\b|\bEXECUTE\b)",
    r"(?i)(--\s)",
    r"(?i)(;)\s*$",
    r"(?i)(\/\*)",
]


def sanitize_input(value: str) -> str:
    """清理用户输入，移除危险字符。

    Args:
        value: 原始输入（非字符串的真值输入会被转为 str 后再净化）

    Returns:
        清理后的字符串（恒为 str 类型）
    """
    if not value:
        return ""
    if not isinstance(value, str):
        # 历史缺陷：非 str 输入经 `value or ""` 原样透传（如 int），
        # 违反返回类型契约；先转 str 再走净化逻辑。
        value = str(value)
    # 移除常见 SQL 注入字符
    sanitized = value.replace("'", "''")
    sanitized = sanitized.replace(";", "")
    sanitized = sanitized.replace("--", "")
    sanitized = sanitized.replace("/*", "")
    sanitized = sanitized.replace("*/", "")
    return sanitized


# ── 内存速率限制器（slowapi 回退） ──
import time  # noqa: E402
import threading  # noqa: E402
from app.core.transaction import safe_commit  # noqa: E402

_rate_limit_store: dict[str, list[float]] = {}
# 每个限流键声明过的最大窗口（秒）。清理器必须按各键自身窗口淘汰，
# 不能用统一的 300s 截止：projects.py 存在 window=3600 的 1 小时配额，
# 固定 300s 清理会在空闲 5 分钟后把 1 小时配额记录删掉，配额被静默重置。
_rate_limit_windows: dict[str, int] = {}
_rate_limit_lock = threading.Lock()
_last_rate_limit_cleanup: float = 0.0
_RATE_LIMIT_DEFAULT_CLEANUP_WINDOW = 300


def _cleanup_expired_rate_keys(now: float, max_window: Optional[int] = None) -> None:
    """清理 _rate_limit_store 中所有已过期的键，防止内存泄漏。

    每个键按其自身记录过的最大窗口（未登记时回退 300s）判断是否全部时间戳
    已过期；显式传入 ``max_window`` 供测试/运维一次性覆盖窗口。
    """
    global _last_rate_limit_cleanup
    # 节流：最多每 60 秒执行一次全局清理
    if now - _last_rate_limit_cleanup < 60:
        return
    _last_rate_limit_cleanup = now
    expired = []
    for k, timestamps in _rate_limit_store.items():
        window = max_window if max_window is not None else _rate_limit_windows.get(
            k, _RATE_LIMIT_DEFAULT_CLEANUP_WINDOW
        )
        cutoff = now - window
        if not timestamps or all(t <= cutoff for t in timestamps):
            expired.append(k)
    for k in expired:
        _rate_limit_store.pop(k, None)
        _rate_limit_windows.pop(k, None)
    # 外部替换/清空 store 时同步回收孤立的窗口元数据，避免元数据无限增长。
    stale_windows = [k for k in _rate_limit_windows if k not in _rate_limit_store]
    for k in stale_windows:
        _rate_limit_windows.pop(k, None)
    if expired:
        logger.debug("速率限制器清理: 移除 %d 个过期键", len(expired))


async def check_rate_limit(
    key: str = None,
    *,
    request=None,
    limit: int = None,
    window: int = None,
) -> bool:
    """速率限制检查。

    内置限制器采用滑动窗口算法，默认 60次/分钟。

    安全约定（fail-closed）：
    - ``key`` 是唯一的首个位置/关键字参数——历史上曾因位置传参绑定到
      ``request`` 形参导致限流静默失效（W1-T1），现已收紧签名防止复发。
    - 缺失 ``key`` 时抛出 ``ValueError`` 拒绝放行，绝不静默允许。
    - 缺失 ``request`` 时同样抛 ``ValueError``（W1-T2, 2026-08-29）：
      request 供来源判定与审计扩展使用，调用方必须显式传入。

    Args:
        key: 速率限制键（通常为 IP 或用户名），必填
        request: FastAPI Request，必填
        limit: 窗口内最大请求数；None 时回退 settings.RATE_LIMIT_PER_MINUTE（M38）
        window: 时间窗口（秒）；None 时回退 60 秒

    Returns:
        bool: True=允许请求，False=速率超限

    Raises:
        ValueError: key 缺失或非字符串、request 缺失
    """
    if not key or not isinstance(key, str):
        raise ValueError("check_rate_limit requires a non-empty string key")
    if request is None:
        raise ValueError("check_rate_limit requires a FastAPI request")

    # M38（R27 排查）：settings.RATE_LIMIT_ENABLED / RATE_LIMIT_PER_MINUTE /
    # RATE_LIMIT_PER_HOUR 历史上全仓零消费——"配了不生效"且无法整体关闭。
    # 此处接线：显式关闭时短路放行（运维应急开关，fail-open 是关闭语义本身）；
    # 调用方未显式传 limit/window 时回退到 settings 的每分钟/每小时额度。
    # 注意与 services/resource_limiter.py 是两套独立实现，互不影响。
    from app.core.config import settings as _rl_settings

    if not getattr(_rl_settings, "RATE_LIMIT_ENABLED", True):
        return True
    # 只有调用方未显式指定 limit/window 时才启用 settings 默认策略（含每小时额度），
    # 避免影响按接口自定义的限流窗口语义。
    use_settings_quota = limit is None and window is None
    if limit is None:
        limit = getattr(_rl_settings, "RATE_LIMIT_PER_MINUTE", 60)
    if window is None:
        window = 60
    hourly_limit = 0
    if use_settings_quota:
        hourly_limit = int(getattr(_rl_settings, "RATE_LIMIT_PER_HOUR", 0) or 0)

    now = time.monotonic()
    with _rate_limit_lock:
        # 周期性清理所有过期键（最多每 60 秒一次）
        _cleanup_expired_rate_keys(now)

        # 记录该键使用过的最大窗口，供后续清理按各自窗口判定过期。
        previous_window = _rate_limit_windows.get(key, 0)
        _rate_limit_windows[key] = max(previous_window, window)

        timestamps = _rate_limit_store.get(key, [])
        # 清理过期时间戳（滑动窗口）
        cutoff = now - window
        timestamps = [t for t in timestamps if t > cutoff]
        if len(timestamps) >= limit:
            _rate_limit_store[key] = timestamps
            return False
        timestamps.append(now)
        _rate_limit_store[key] = timestamps

        # RATE_LIMIT_PER_HOUR 接线（仅默认策略启用）：独立小时桶，按 3600s 滑动窗口计数，
        # 窗口元数据登记 3600 防止被 300s 默认清理误删（否则小时配额会被静默重置）。
        if use_settings_quota and hourly_limit > 0:
            hour_key = f"{key}:hour"
            _rate_limit_windows[hour_key] = max(_rate_limit_windows.get(hour_key, 0), 3600)
            hour_stamps = _rate_limit_store.get(hour_key, [])
            hour_cutoff = now - 3600
            hour_stamps = [t for t in hour_stamps if t > hour_cutoff]
            if len(hour_stamps) >= hourly_limit:
                _rate_limit_store[hour_key] = hour_stamps
                return False
            hour_stamps.append(now)
            _rate_limit_store[hour_key] = hour_stamps
        return True


def get_client_ip(request: Request) -> str:
    """获取客户端来源 IP。

    默认取 TCP 对端地址（request.client.host），不信任 X-Forwarded-For /
    X-Real-IP——离线桌面直连场景下这些头可被客户端任意伪造，用于限流键
    时攻击者可轮换头值绕过限制（与 W1-T3 loopback 门禁同一信任原则）。

    仅当 settings.TRUST_PROXY_HEADERS=True（部署于可信反向代理之后，如
    Kylin 单机版 nginx）时才读取代理头。
    """
    from app.core.config import settings as _settings

    if _settings.TRUST_PROXY_HEADERS:
        forwarded = request.headers.get("X-Forwarded-For")
        if forwarded:
            return forwarded.split(",")[0].strip()
        real_ip = request.headers.get("X-Real-IP")
        if real_ip:
            return real_ip
    return request.client.host if request.client else "unknown"


def is_local_request(request: Request) -> bool:
    """判断是否为本地请求"""
    ip = get_client_ip(request)
    return ip in ("127.0.0.1", "::1", "localhost")


# ══════════════════════════════════════════════════════════════
#  密码策略
# ══════════════════════════════════════════════════════════════


class PasswordPolicy:
    """密码策略验证"""

    MIN_LENGTH = 12
    REQUIRE_UPPER = True
    REQUIRE_LOWER = True
    REQUIRE_DIGIT = True
    REQUIRE_SPECIAL = True
    # 白名单：与前端正则 /[!@#$%^&*()\-_=+\[\]{}|;:,.<>?/ 一致
    SPECIAL_WHITELIST = set("!@#$%^&*()-_=+[]{}|;:,.<>?")
    # 弱密码黑名单
    WEAK_PASSWORD_PREFIXES = ("admin", "root", "123", "password", "qwerty")
    # 密码不能包含用户名
    FORBIDDEN_USERNAME_PARTS: list[str] = []

    @staticmethod
    def validate(password: str, username: str = "") -> tuple:
        """
        验证密码是否符合策略。

        Args:
            password: 密码字符串
            username: 用户名（可选），用于弱密码验证

        Returns:
            (is_valid: bool, error_message: str)
        """
        if not password or len(password) < PasswordPolicy.MIN_LENGTH:
            return False, f"密码长度至少 {PasswordPolicy.MIN_LENGTH} 位"
        if PasswordPolicy.REQUIRE_UPPER and not any(c.isupper() for c in password):
            return False, "密码必须包含大写字母(A-Z)"
        if PasswordPolicy.REQUIRE_LOWER and not any(c.islower() for c in password):
            return False, "密码必须包含小写字母(a-z)"
        if PasswordPolicy.REQUIRE_DIGIT and not any(c.isdigit() for c in password):
            return False, "密码必须包含数字(0-9)"
        if PasswordPolicy.REQUIRE_SPECIAL and not any(c in PasswordPolicy.SPECIAL_WHITELIST for c in password):
            return False, f"密码必须包含特殊字符({', '.join(sorted(PasswordPolicy.SPECIAL_WHITELIST))})"
        if len(password) > 20:
            return False, "密码长度不能超过20位"
        # 弱密码检查
        if any(password.lower().startswith(pf) for pf in PasswordPolicy.WEAK_PASSWORD_PREFIXES):
            return False, "密码太弱，不能以admin/root/123/password/qwerty等开头"
        # 密码不能包含用户名（如果有）
        if username and any(part in password.lower() for part in username.lower().split()):
            return False, "密码不能包含用户名"
        return True, ""

    @staticmethod
    def validate_username(username: str) -> tuple:
        """
        验证用户名格式。

        Returns:
            (is_valid: bool, error_message: str)
        """
        if not username or not isinstance(username, str):
            return False, "用户名不能为空"
        username = username.strip()
        if len(username) < 3:
            return False, "用户名长度至少3个字符"
        if len(username) > 20:
            return False, "用户名长度不能超过20个字符"
        # Allow alphanumeric, underscore, dash, and Chinese characters
        import re
        if not re.match(r'^[\w\-一-龥]+$', username):
            return False, "用户名只能包含字母、数字、下划线、短横线和中文字符"
        return True, ""


# ══════════════════════════════════════════════════════════════
#  安全中间件
# ══════════════════════════════════════════════════════════════


# ── 安全响应头（M35，R27 排查）──
# 单一事实源：SecurityHeadersMiddleware 遍历本常量下发，不再各自硬编码。
# 本轮订正：
# - 删除 X-XSS-Protection：现代浏览器已废弃（旧 XSS Auditor 反而引入绕过面，
#   OWASP 现建议 `0` 或不发送）。
# - 补齐 HSTS / CSP / Permissions-Policy：原常量里有、中间件却没下发。
# - CSP 取保守口径：本应用是完全离线的单机桌面应用，前端产物无内联 <script>、
#   无外部 CDN，瓦片/图片全部同源（resources/frontend/index.html 仅一个 module
#   script）。style-src 保留 'unsafe-inline'——Element Plus 等组件在运行期写内联
#   样式；img-src 放行 data:/blob:（图表与导出预览）。
# - HSTS 对纯 HTTP 部署无副作用（浏览器对 IP/localhost 有豁免），但经 nginx TLS
#   终结的麒麟部署需要它，故始终下发。
SECURITY_HEADERS: dict = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "font-src 'self' data:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'none'"
    ),
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


class SecurityHeadersMiddleware:
    """安全响应头中间件"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                path = scope.get("path", "")
                method = scope.get("method", "")

                headers = list(message.get("headers", []))
                existing = {name.lower() for name, _ in headers}

                # M35（R27 排查）：遍历 SECURITY_HEADERS 单一事实源下发——
                # 此前常量零消费、中间件硬编码 4 项，HSTS/CSP/Permissions-Policy
                # 实际缺失。路由已显式设置的头部一律尊重，不覆盖。
                for header_name, header_value in SECURITY_HEADERS.items():
                    encoded_name = header_name.encode("latin-1")
                    if encoded_name.lower() in existing:
                        continue
                    headers.append((encoded_name, header_value.encode("latin-1")))
                    existing.add(encoded_name.lower())

                # Cache-Control: 静态资源和参考数据可缓存，变更数据不缓存
                if method == "GET" and b"cache-control" not in existing:
                    if any(path.startswith(p) for p in ("/static/", "/assets/", "/frontend/")):
                        headers.append((b"Cache-Control", b"public, max-age=86400"))
                    elif any(path.startswith(p) for p in ("/api/v1/data/", "/api/v1/policy/")):
                        headers.append((b"Cache-Control", b"private, max-age=300"))

                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)


# ══════════════════════════════════════════════════════════════
#  审计日志服务
# ══════════════════════════════════════════════════════════════


class AuditLogService:
    """审计日志服务"""

    def __init__(self, db=None):
        self.db = db

    @staticmethod
    async def log(
        db: Session = None,
        user_id: int = None,
        action: str = "",
        resource: str = "",
        resource_id: str = "",
        details: str = "",
        ip_address: str = "",
        **kwargs,
    ):
        """记录审计日志。

        **必须用独立 Session 写入**（2026-10-29 审计修复，Important）。

        原实现直接在当前 Session 上 db.add + safe_commit，失败时 db.rollback() ——
        那会把调用方**尚未提交的业务写入一并回滚**；而异常又被这里吞掉，端点照样
        返回 200，调用方完全不知道自己的数据没落库。审计是旁路，绝不能决定业务成败。

        入参 db 仅为向后兼容保留，不再使用；username 从 kwargs 取出写入（原实现丢弃，
        导致审计行 username 恒 NULL，无法按人检索）。
        """
        from app.core.space_registry import new_space_session

        own = None
        try:
            from app.models.audit import AuditLog

            # 字段名映射：方法签名用业务友好名，AuditLog 模型用规范列名
            # - resource → resource_type（模型列名）
            # - ip_address → user_ip（模型列名）
            # - details → metadata_（JSON 字段，存储额外详情；模型无 details 列）
            own = new_space_session()
            log_entry = AuditLog(
                user_id=user_id,
                username=kwargs.get("username"),
                action=action,
                resource_type=resource,
                resource_id=str(resource_id) if resource_id else None,
                metadata_={"details": details} if details else None,
                user_ip=ip_address or None,
            )
            own.add(log_entry)
            safe_commit(own)
        except Exception as e:
            logger.warning(f"审计日志写入失败: {e}")
            try:
                if own is not None:
                    own.rollback()
            except Exception as rb_err:
                logger.warning(f"审计日志回滚失败: {rb_err}")
        finally:
            try:
                if own is not None:
                    own.close()
            except Exception as close_err:  # pragma: no cover - 关闭失败不影响业务
                logger.warning(f"审计日志会话关闭失败: {close_err}")


# ══════════════════════════════════════════════════════════════
#  安全常量
# ══════════════════════════════════════════════════════════════


# 敏感数据检测模式（供 sanitize_log_data 使用）
SENSITIVE_PATTERNS: list = [
    (r"\b\d{16}\b", "[CREDIT_CARD]"),
    (r"\b\d{15,19}\b", "[ID_CARD]"),
    (r"\b1[3-9]\d{9}\b", "[PHONE]"),
    (r"password\s*[:=]\s*\S+", "password=[REDACTED]"),
    (r"token\s*[:=]\s*\S+", "token=[REDACTED]"),
    (r"Bearer\s+\S+", "Bearer [REDACTED]"),
]
