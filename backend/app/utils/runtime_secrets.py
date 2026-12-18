"""
运行时密钥管理模块

确保 SECRET_KEY / CSRF_SECRET_KEY 可用，支持自动生成和持久化。
用于开发环境或安装包异常启动时的密钥兜底。
"""

import json
import logging
import os
import secrets
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from app.utils.paths import get_data_path

_logger = logging.getLogger(__name__)

# 密钥最小长度（env 与文件两条来源共用同一强度口径）
_MIN_KEY_LENGTH = 32

#: 留档指纹允许的字符（十六进制小写）。留档文件名由 key + 指纹拼成，
#: 限制字符集可杜绝未来调用方传入含路径分隔符的值把文件写到目录外。
_HEX_CHARS = frozenset("0123456789abcdef")


def _validated_file_key(loaded: dict, key: str) -> str:
    """读取文件来源的密钥并复用同一强度口径（≥32 字符）。

    此前只有 os.environ 来源做长度校验，文件来源直接注入环境变量，
    校验目标被绕过（深审 LIVE #6）。不达标的密钥按无效处理并告警，
    由调用方重新生成（与弱环境变量同样的一次性代价）。
    """
    raw = loaded.get(key)
    value = str(raw).strip() if raw else ""
    if value and len(value) < 32:
        _logger.warning(
            "运行时密钥文件中的 %s 长度不足（%d < 32），将被忽略并重新生成",
            key, len(value),
        )
        return ""
    return value


def _strip_weak_env_key(env_name: str) -> str:
    """读取环境变量并在长度不足时告警清空（弱密钥视为无效）。"""
    value = os.environ.get(env_name, "").strip()
    if value and len(value) < _MIN_KEY_LENGTH:
        _logger.warning(
            "环境变量 %s 长度不足（%d < %d），将被忽略并重新生成",
            env_name, len(value), _MIN_KEY_LENGTH,
        )
        return ""
    return value


def _load_secrets_file(secrets_file: str | Path) -> tuple[dict, bool]:
    """读取运行时密钥文件。

    Returns:
        (loaded, file_usable)：file_usable=False 表示**不得覆写**磁盘文件
        （损坏/无权限/非对象顶层），否则会抹掉其它已持久化密钥。
    """
    try:
        with open(secrets_file, "r", encoding="utf-8") as f:
            raw_loaded = json.load(f)
    except FileNotFoundError:
        return {}, True
    except json.JSONDecodeError as exc:
        # 损坏的文件绝不能被随后的落盘覆盖：一旦覆写，会把 ENCRYPTION_FERNET_KEY
        # 等其它已持久化密钥一并抹掉（深审 LIVE #5）。保留原文件待人工修复。
        _logger.error(
            "运行时密钥文件 JSON 格式损坏，拒绝覆写，请人工修复或删除 %s: %s",
            secrets_file, exc,
        )
        return {}, False
    except PermissionError as exc:
        _logger.warning("运行时密钥文件无读取权限，将使用进程内密钥: %s", exc)
        return {}, False
    except Exception as exc:
        _logger.warning("读取运行时密钥文件失败，将重新生成: %s", exc)
        return {}, False

    # "abc"/123/[...] 是真值但非对象：此前 loaded 直接变成非 dict，
    # 下游 loaded.get 抛 AttributeError 打崩启动（深审 LIVE #5）。
    if isinstance(raw_loaded, dict):
        return raw_loaded, True
    _logger.error(
        "运行时密钥文件顶层不是 JSON 对象（%s），拒绝覆写: %s",
        type(raw_loaded).__name__,
        secrets_file,
    )
    return {}, False


def _persist_runtime_secrets(
    secrets_file: str | Path, loaded: dict, secret_key: str, csrf_secret_key: str
) -> None:
    """合并写回运行时密钥文件（以磁盘现有内容为基线，绝不抹掉其它密钥）。"""
    merged = dict(loaded)
    merged["SECRET_KEY"] = secret_key
    merged["CSRF_SECRET_KEY"] = csrf_secret_key
    try:
        _atomic_write_json(secrets_file, merged)
        _logger.info("已初始化运行时密钥文件: %s", secrets_file)
    except PermissionError as exc:
        _logger.warning("运行时密钥落盘失败（无写入权限），将仅使用进程内密钥: %s", exc)
    except Exception as exc:
        _logger.warning("运行时密钥落盘失败，将仅使用进程内密钥: %s", exc)


def ensure_runtime_secrets() -> None:
    """
    确保 SECRET_KEY 和 CSRF_SECRET_KEY 可用。

    策略：
    1. 若环境变量已提供，直接使用；
    2. 否则读取 runtime_secrets.json；
    3. 仍不存在则生成并原子落盘，随后注入到环境变量。
    """
    # 验证已存在的密钥强度（至少 32 字符），弱密钥视为无效需重新生成
    secret_key = _strip_weak_env_key("SECRET_KEY")
    csrf_secret_key = _strip_weak_env_key("CSRF_SECRET_KEY")

    if secret_key and csrf_secret_key:
        return

    secrets_file = _resolve_secrets_file()
    loaded, file_usable = _load_secrets_file(secrets_file)

    secret_key = secret_key or _validated_file_key(loaded, "SECRET_KEY")
    csrf_secret_key = csrf_secret_key or _validated_file_key(loaded, "CSRF_SECRET_KEY")

    changed = False
    if not secret_key:
        secret_key = secrets.token_urlsafe(48)
        changed = True
    if not csrf_secret_key:
        csrf_secret_key = secrets.token_urlsafe(48)
        changed = True

    os.environ["SECRET_KEY"] = secret_key
    os.environ["CSRF_SECRET_KEY"] = csrf_secret_key

    if not changed:
        return

    if not file_usable:
        _logger.error("运行时密钥文件不可用，本次生成的密钥仅存在于进程内（重启后失效）")
        return

    _persist_runtime_secrets(secrets_file, loaded, secret_key, csrf_secret_key)


def get_or_create_secret(key: str, *, generate=None, require_persisted: bool = False) -> str:
    """获取或创建任意持久化密钥。

    从 runtime_secrets.json 读取指定 key，若不存在则调用 generate()
    生成新值、持久化并返回。

    Args:
        key: 密钥名称（如 "ENCRYPTION_FERNET_KEY"）
        generate: 无参回调函数，返回新密钥字符串。默认为 token_urlsafe(48)
        require_persisted: 为 True 时，读取/写入失败一律抛 RuntimeError，
            绝不用"进程内一次性密钥"顶替。用于**加密静态数据**的密钥：
            落盘失败时静默返回进程内值，会让历史密文在重启后永久无法解密
            （深审 critical）。默认 False 保持既有调用方语义。

    Returns:
        密钥字符串

    Raises:
        RuntimeError: require_persisted=True 且密钥无法读取/持久化。
    """
    if generate is None:
        def _default_generate() -> str:
            return secrets.token_urlsafe(48)
        generate = _default_generate

    secrets_file = _resolve_secrets_file()
    loaded: dict[str, str] = {}

    try:
        with open(secrets_file, "r", encoding="utf-8") as f:
            loaded = json.load(f) or {}
        if not isinstance(loaded, dict):
            # R20：密钥文件被外部破坏为非对象 JSON 时按空处理，与 _load_secrets_file 口径一致
            loaded = {}
    except FileNotFoundError:
        pass
    except (json.JSONDecodeError, PermissionError) as exc:
        if require_persisted:
            # 文件存在却读不出来：若就此重新生成，会把既有密钥覆盖掉，
            # 历史密文同样不可解 —— 必须显式失败。
            raise RuntimeError(f"无法读取运行时密钥文件 {secrets_file}: {exc}") from exc
        _logger.warning("读取运行时密钥文件失败 (%s)，将重新生成 %s", exc, key)

    if key in loaded and loaded[key]:
        return loaded[key]

    new_value = generate()
    loaded[key] = new_value
    try:
        _atomic_write_json(secrets_file, loaded)
        _logger.info("已持久化新密钥 '%s' 到 %s", key, secrets_file)
    except Exception as exc:
        if require_persisted:
            raise RuntimeError(f"无法持久化密钥 {key} 到 {secrets_file}: {exc}") from exc
        _logger.warning("无法持久化密钥 '%s'，将仅使用进程内值: %s", key, exc)
    return new_value


def get_secret(key: str) -> str:
    """只读取指定密钥，不存在或文件不可读时返回空串（绝不创建）。

    与 ``get_or_create_secret`` 的区别：本函数用于"读取可选配置"场景 ——
    例如账号开通包的信任公钥列表，未配置时应返回空而不是顺手生成一个。
    """
    secrets_file = _resolve_secrets_file()
    try:
        with open(secrets_file, "r", encoding="utf-8") as f:
            loaded = json.load(f) or {}
    except FileNotFoundError:
        return ""
    except (json.JSONDecodeError, PermissionError, OSError):
        return ""
    if not isinstance(loaded, dict):
        return ""
    raw = loaded.get(key)
    return str(raw).strip() if raw else ""


def set_secret(key: str, value: str) -> None:
    """覆盖写入指定密钥（用于导入跨机密钥，如 PII_AESSIV_KEY）。

    与 `get_or_create_secret` 的区别：本函数**强制覆盖**既有值，不做"存在即返回"。
    多机离线同步场景下，运维需要把源机密钥原样搬到目标机，覆盖是唯一手段。

    Args:
        key: 密钥名称。
        value: 新密钥值（调用方负责强度校验）。

    Raises:
        RuntimeError: 密钥文件不可读或写入失败（静态数据密钥不能静默降级）。
    """
    secrets_file = _resolve_secrets_file()
    loaded: dict[str, str] = {}
    try:
        with open(secrets_file, "r", encoding="utf-8") as f:
            loaded = json.load(f) or {}
        if not isinstance(loaded, dict):
            loaded = {}
    except FileNotFoundError:
        pass
    except (json.JSONDecodeError, PermissionError) as exc:
        raise RuntimeError(f"无法读取运行时密钥文件 {secrets_file}: {exc}") from exc

    loaded[key] = value
    try:
        _atomic_write_json(secrets_file, loaded)
    except Exception as exc:
        raise RuntimeError(f"无法持久化密钥 {key} 到 {secrets_file}: {exc}") from exc
    _logger.info("已覆盖写入密钥 '%s' 到 %s", key, secrets_file)


def archive_secret(key: str, value: str, *, fingerprint: str) -> Path:
    """把即将被覆盖的密钥留档到 ``pii-key-history/``（原子写 + 0600）。

    为什么需要：``set_secret`` 是**不可逆覆盖** —— 旧密钥一旦被顶掉，本机既有密文
    就再也解不开，且没有任何线索能把它找回来。留档让"覆盖"变成可追溯、可人工回退
    的动作（文件名带指纹，可与界面/备份里显示的指纹直接对应）。

    幂等：同一 ``(key, fingerprint)`` 已留档则直接返回既有路径，不重复堆积
    （指纹由密钥派生，同指纹即同内容）。

    Args:
        key: 密钥名称（如 "PII_AESSIV_KEY"）。
        value: 旧密钥值（写入留档文件）。
        fingerprint: 旧密钥指纹（进文件名；必须是非空十六进制串）。

    Returns:
        留档文件路径。

    Raises:
        ValueError: 指纹为空或含非十六进制字符（拒绝拼出越界路径）。
        RuntimeError: 留档写入失败（底层 OSError）—— 调用方**必须中止覆盖**，
            不得让旧密钥无声消失。
    """
    if not fingerprint or any(ch not in _HEX_CHARS for ch in fingerprint):
        raise ValueError("留档指纹必须是非空十六进制串")

    secrets_file = _resolve_secrets_file()
    target = secrets_file.parent / "pii-key-history" / ("%s-%s.json" % (key, fingerprint))
    if target.exists():
        _logger.info("密钥留档已存在，跳过重复留档: %s", target)
        return target

    payload = {
        "key": key,
        "fingerprint": fingerprint,
        "archived_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "value": value,
    }
    try:
        _atomic_write_json(target, payload)
    except OSError as exc:
        # 只收窄到 OSError：留档失败的现实来源就是建目录/建临时文件/写盘/原子替换
        # （权限、磁盘满、只读文件系统），都是 OSError 子类；其余异常类型照常向上抛，
        # 调用方同样会中止接管，语义不变。
        raise RuntimeError("无法留档密钥 %s 到 %s: %s" % (key, target, exc)) from exc
    _logger.info("已留档密钥 '%s'（指纹 %s）到 %s", key, fingerprint, target)
    return target


def _resolve_secrets_file() -> Path:
    """解析 runtime_secrets.json 文件路径。"""
    if os.environ.get("RUNTIME_SECRETS_FILE"):
        return Path(os.environ["RUNTIME_SECRETS_FILE"])

    return get_data_path("runtime_secrets.json")


def _atomic_write_json(path: str | Path, data: dict) -> None:
    """原子写入 JSON 文件，并在 Unix 系统上限制文件权限为 0o600。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    fd = None
    tmp_path = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            dir=path.parent,
            prefix=path.name + ".",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        fd = None

        os.replace(tmp_path, path)
        tmp_path = None

        if os.name != "nt":  # pragma: no cover - 平台守卫：当前测试运行环境不可达
            os.chmod(path, 0o600)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None and tmp_path.exists():
            try:
                os.remove(tmp_path)
            except OSError:
                pass
