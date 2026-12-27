"""
PII 字段透明加密（W5-T7 / ADR-0005）

设计要点：
- **确定性加密（AES-SIV, RFC 5297）**：同一明文恒得同一密文，等值查询
  （WHERE phone = :v）经 TypeDecorator 绑定参数加密后可直接命中密文，
  ORM 读写与既有查询零改动。
- **密文标记前缀** `enc.v1:`：迁移回填与读取侧据此识别是否已加密，
  兼容历史明文行（未标记的值解密侧原样返回，不再二次加密）。
- **密钥来源**（与 encryption_service._get_cipher 同优先级语义）：
  1. 显式配置的 ENCRYPTION_KEY（SHA-512 派生 64 字节 AESSIV 密钥）
     —— 多机离线同步部署应配置相同 ENCRYPTION_KEY，密文才可跨机互导；
  2. 运行时密钥存储持久化的 PII_AESSIV_KEY（单机部署自动生成，跨重启保持）。
- 泄漏面：确定性加密暴露等值关系（同号可识别），不暴露明文；
  身份证/电话无范围查询需求，属可接受权衡（见 ADR-0005）。
"""
import base64
import hashlib
import logging
import os
from typing import Optional

logger = logging.getLogger(__name__)

MARKER = "enc.v1:"
_ASSOC_DATA = b"pii-field"
_key_cache: Optional[bytes] = None
_space_key_cache: dict[str, bytes] = {}


def _current_space_id() -> str:
    try:
        from app.core.space_context import get_current_space_id

        return get_current_space_id()
    except Exception:  # noqa: BLE001 - independent callers keep the legacy default  # nosec:swallow - 回退默认空间密钥
        return "default"


def _load_default_key() -> bytes:
    """加载或生成默认空间的 64 字节 AESSIV 密钥（SHA-512 派生，带缓存）"""
    global _key_cache
    if _key_cache is not None:
        return _key_cache

    from app.core.config import settings

    secret = (getattr(settings, "ENCRYPTION_KEY", None) or "").strip()
    if secret:
        logger.info("PII 加密密钥已从 ENCRYPTION_KEY 派生")
    else:
        try:
            from app.utils.runtime_secrets import get_or_create_secret

            secret = get_or_create_secret(
                "PII_AESSIV_KEY",
                generate=lambda: base64.b64encode(os.urandom(64)).decode(),
                require_persisted=True,
            )
            logger.info("PII 加密密钥已从运行时密钥存储加载")
        except Exception as e:
            raise RuntimeError(
                "PII 加密密钥初始化失败：既无显式 ENCRYPTION_KEY，也无法读写 runtime_secrets.json。"
                "请检查文件权限和磁盘空间。"
            ) from e

    _key_cache = hashlib.sha512(secret.encode("utf-8")).digest()  # 512-bit → AESSIV-512
    return _key_cache


def _load_key() -> bytes:
    """Resolve the key for the active space without ever using the default key
    as a fallback for a restored space."""
    space_id = _current_space_id()
    if space_id == "default":
        return _load_default_key()
    cached = _space_key_cache.get(space_id)
    if cached is not None:
        return cached
    # A space with no pinned metadata is corrupt/unavailable, not implicitly
    # encrypted with the default space's key.
    from app.core.control_db import control_session
    from app.models.control import SpacePiiKey
    from app.utils.paths import get_space_paths

    try:
        with control_session() as db:
            row = db.query(SpacePiiKey).filter(SpacePiiKey.space_id == space_id).first()
        if row is None:
            raise RuntimeError("数据空间未配置 PII 密钥")
        path = get_space_paths(space_id).pii_key.resolve()
        expected = get_space_paths(space_id).root.resolve()
        path.relative_to(expected)
        secret = path.read_text(encoding="utf-8").strip()
        if not secret:
            raise RuntimeError("数据空间 PII 密钥为空")
        if _fingerprint_of(secret) != row.key_fingerprint:
            raise RuntimeError("数据空间 PII 密钥指纹不匹配")
    except RuntimeError:
        raise
    except Exception as exc:  # noqa: BLE001 - fail closed without exposing paths
        raise RuntimeError("数据空间 PII 密钥不可用") from exc
    derived = hashlib.sha512(secret.encode("utf-8")).digest()
    _space_key_cache[space_id] = derived
    return derived


def export_secret() -> Optional[str]:
    """返回当前生效的 PII 密钥原始 secret（供备份携带）；无法取得时返回 None。"""
    space_id = _current_space_id()
    try:
        if space_id != "default":
            from app.utils.paths import get_space_paths

            return get_space_paths(space_id).pii_key.read_text(encoding="utf-8").strip() or None
        from app.core.config import settings

        secret = (getattr(settings, "ENCRYPTION_KEY", None) or "").strip()
        if secret:
            return secret
        from app.utils.runtime_secrets import get_or_create_secret

        return get_or_create_secret(
            "PII_AESSIV_KEY",
            generate=lambda: base64.b64encode(os.urandom(64)).decode(),
            require_persisted=True,
        )
    except Exception as exc:  # noqa: BLE001 - 备份不带密钥时恢复端走原有指纹校验
        logger.warning("导出 PII 密钥失败（备份不携带密钥）: %s", exc)
        return None


def _fingerprint_of(secret: str) -> str:
    """按 :func:`key_fingerprint` 同一口径计算**任意** secret 的指纹。

    与 ``key_fingerprint`` 的区别：后者读当前生效密钥（走 ``_load_key`` 缓存），
    本函数对给定 secret 现算，不触碰缓存 —— 留档旧密钥时旧密钥已经不在缓存里，
    必须能在不改变运行时状态的前提下算出它的指纹。
    """
    return hashlib.sha256(hashlib.sha512(secret.encode("utf-8")).digest()).hexdigest()[:16]


def adopt_secret(secret: str) -> str:
    """接管备份包携带的 PII 密钥：先留档本机旧密钥，再写入运行时密钥存储并清缓存。

    仅当本机没有用 ENCRYPTION_KEY 环境变量固定为另一把密钥时允许；
    否则抛 RuntimeError（环境变量优先级高于运行时密钥文件，写入也不会生效）。

    覆盖不可逆：``set_secret`` 会直接顶掉本机旧密钥，旧密钥一旦丢失，本机既有密文
    （备份之后新录入的 PII、本机其它备份/数据包）就永久不可解。因此**生效密钥确实
    要变**时必须先留档；留档失败宁可抛错中止（调用方按 409 处理，此时生产库尚未被
    覆盖），也不让旧密钥无声消失。
    """
    if _current_space_id() != "default":
        raise RuntimeError("数据空间密钥只能由恢复流程在隔离目录内配置，禁止全局接管")
    value = (secret or "").strip()
    if not value:
        raise RuntimeError("备份包携带的 PII 密钥为空")
    from app.core.config import settings

    env_secret = (getattr(settings, "ENCRYPTION_KEY", None) or "").strip()
    if env_secret and env_secret != value:
        raise RuntimeError(
            "本机通过 ENCRYPTION_KEY 环境变量指定了不同的 PII 密钥，无法自动接管备份密钥；"
            "桌面安装版该变量由 Electron 从用户数据目录的 secrets.json 注入"
            "（每次启动都会重新注入，仅改后端 .env 无效）。请先停止恢复并保护原 secrets.json 与当前数据库，"
            "在「系统管理→运维与监控→运行环境」核对本机指纹，向源机管理员确认并取得该备份实际使用的 "
            "ENCRYPTION_KEY；将本机 secrets.json 的 ENCRYPTION_KEY 更新为相同值后重启，再重试恢复。"
            "不要删除 secrets.json 或仅删除该字段：Electron 会重新生成随机密钥，导致原有 PII 密文无法解密"
        )
    from app.utils.runtime_secrets import archive_secret, get_secret, set_secret

    # 只读当前密钥（get_secret 绝不创建新密钥）；env 生效时以 env 为准。
    current = env_secret or get_secret("PII_AESSIV_KEY")
    if current and current != value:
        archive_secret("PII_AESSIV_KEY", current, fingerprint=_fingerprint_of(current))

    set_secret("PII_AESSIV_KEY", value)
    reset_key_cache()
    return key_fingerprint()


def _aessiv():
    from cryptography.hazmat.primitives.ciphers.aead import AESSIV

    return AESSIV(_load_key())


def is_encrypted(value: Optional[str]) -> bool:
    return isinstance(value, str) and value.startswith(MARKER)


def encrypt_pii(value: Optional[str]) -> Optional[str]:
    """明文 → 标记密文；None 与已加密值原样返回"""
    if value is None or is_encrypted(value):
        return value
    ct = _aessiv().encrypt(value.encode("utf-8"), [_ASSOC_DATA])
    return MARKER + base64.b64encode(ct).decode("ascii")


#: W18-offline P1-1：解密失败的可观测信号。原实现只写一条 error 日志就原样
#: 返回密文 —— 换机/重装（密钥漂移）后用户在 UI 看到 "enc.v1:..." 却不知所以，
#: 继续编辑保存会把密文固化成永久损坏。这里累计失败次数与首末时间，诊断包
#: （/system/diagnostics）据此能说出「当前密钥解不开 N 个字段」这一事实。
#:
#: 2026-12-16 补两处可观测性缺陷（现场日志 `GET /messages/unread-count` 触发）：
#:
#: 1. **日志风暴**：`get_current_user` 每请求用 ORM 加载 User 实体，而 `User.phone`
#:    是 `EncryptedText` → 密钥漂移时**每个请求**都失败一次，每个请求刷一条 ERROR。
#:    实测 5 次请求 = 5 条 ERROR；前端轮询未读数时按请求数线性暴涨，真正有用的
#:    信号被淹没。改为「同一密文只在首次失败时打 ERROR，重复值降级 DEBUG」。
#:
#: 2. **计数语义失真**：``count`` 是**失败调用次数**，不是受影响的字段数。密钥漂移
#:    时它反映的是"请求量"而非"数据损坏面"，运维看到几万次却判断不出实际影响。
#:    新增 ``distinct_values``：按密文指纹去重的受影响值数量（确定性加密下，同一
#:    明文恒得同一密文，故去重密文数 ≈ 去重明文数），这才是「解不开多少个字段」。
#:    指纹用 SHA-256 前 16 位、只驻进程内存不落盘（不存密文本体，无新增泄漏面），
#:    并设上界防内存增长；超上界后置 ``distinct_capped`` 标记，避免把截断值误读成全量。
#:
#: 3. **达上限后的二次日志风暴**（2026-12-17）：去重集合满后原实现仍对每个**新**
#:    指纹打 ERROR —— 密钥漂移时新值越多 ERROR 越多，每请求 ERROR 风暴只是换了
#:    入口。改为达上限时只打一条 transition ERROR，其后新值降级 DEBUG（``count``
#:    与 ``distinct_capped`` 照常维护）。
_DECRYPT_FAILURE_CAP = 1000


def _new_decrypt_stats() -> dict:
    """新的解密失败统计桶（按数据空间隔离）。"""
    return {
        "count": 0,
        "first_seen": None,
        "last_seen": None,
        "distinct_values": 0,
        "distinct_capped": False,
    }


#: 默认空间的统计对象（保留模块级变量名以兼容既有诊断/测试引用）。
_decrypt_failures: dict = _new_decrypt_stats()
#: 已见过的失败密文指纹（SHA-256 前 16 位）。仅驻内存，上界 ``_DECRYPT_FAILURE_CAP``。
_seen_failure_fingerprints: set = set()
#: 非默认空间各自的统计桶、指纹集合与已告警标记（避免恢复出的空间污染默认空间状态卡）。
_space_decrypt_failures: dict = {"default": _decrypt_failures}
_space_seen_failure_fingerprints: dict = {"default": _seen_failure_fingerprints}
_space_decrypt_cap_alerted: dict = {"default": False}


def _decrypt_state_for_space(space_id: str) -> tuple:
    """取得（或懒创建）指定空间的失败统计状态。"""
    if space_id not in _space_decrypt_failures:
        _space_decrypt_failures[space_id] = _new_decrypt_stats()
        _space_seen_failure_fingerprints[space_id] = set()
        _space_decrypt_cap_alerted[space_id] = False
    return (
        _space_decrypt_failures[space_id],
        _space_seen_failure_fingerprints[space_id],
    )


def decrypt_failure_stats(space_id: Optional[str] = None) -> dict:
    """解密失败累计统计（只读快照，供诊断包/状态卡消费；默认读当前数据空间）。

    字段：
    - ``count``：解密失败的**调用次数**（含同一值重复失败）。
    - ``distinct_values``：受影响的不同密文数（去重），即"解不开多少个字段值"。
    - ``distinct_capped``：去重数已达上界，``distinct_values`` 为截断值而非全量。
    - ``first_seen`` / ``last_seen``：首次/末次失败的 UTC 时间（ISO-8601）。
    """
    sid = _current_space_id() if space_id is None else space_id
    return dict(_space_decrypt_failures.get(sid) or _new_decrypt_stats())


def reset_decrypt_failure_stats(space_id: Optional[str] = None) -> None:
    """清零当前（或指定）数据空间的统计（测试用 / 密钥修复后由运维动作调用）。"""
    sid = _current_space_id() if space_id is None else space_id
    if sid == "default":
        _decrypt_failures.update(_new_decrypt_stats())
        _seen_failure_fingerprints.clear()
    else:
        _space_decrypt_failures.pop(sid, None)
        _space_seen_failure_fingerprints.pop(sid, None)
    _space_decrypt_cap_alerted[sid] = False


def decrypt_pii(value: Optional[str]) -> Optional[str]:
    """标记密文 → 明文；未标记（历史明文/异常数据）原样返回；解密失败记日志后原样返回。

    W18-offline P1-1：解密失败不再只是静默 —— 除日志外累计失败计数与时间，
    供诊断包/预检暴露「密钥漂移」这一现场事实。

    2026-12-16：失败日志按密文去重降噪（同一值只在首次打 ERROR），并累计去重后的
    受影响值数量。2026-12-17：去重集合达上限后只再打一条「已截断」ERROR，之后
    新值降级 DEBUG（见模块级 ``_decrypt_failures`` 注释）。
    """
    # 先排除 None：mypy 无法从 is_encrypted 收窄 Optional，且 None 本就该原样返回
    if value is None or not is_encrypted(value):
        return value
    try:
        raw = base64.b64decode(value[len(MARKER):])
        return _aessiv().decrypt(raw, [_ASSOC_DATA]).decode("utf-8")
    except Exception as e:
        from datetime import datetime, timezone

        # 异常类型名必须带上：cryptography 的 InvalidTag 的 str() 是空串，
        # 只写 %s 会让日志只剩固定文案，运维看不出是"密钥不匹配"还是"密文损坏"。
        reason = "%s: %s" % (type(e).__name__, e) if str(e) else type(e).__name__

        space_id = _current_space_id()
        _stats, _seen = _decrypt_state_for_space(space_id)
        _stats["count"] += 1
        _now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if _stats["first_seen"] is None:
            _stats["first_seen"] = _now
        _stats["last_seen"] = _now

        # 指纹只取密文的 SHA-256 前 16 位：不存密文本体，不可逆，仅驻内存。
        fingerprint = hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]
        if fingerprint in _seen:
            # 同一值重复失败（最常见于每次请求都加载 User.phone）：降级 DEBUG，
            # 否则日志按请求数线性暴涨，把真正有用的信号淹没。
            logger.debug("PII 字段解密失败（该值此前已告警，降噪）: %s", reason)
        elif len(_seen) < _DECRYPT_FAILURE_CAP:
            _seen.add(fingerprint)
            _stats["distinct_values"] = len(_seen)
            logger.error("PII 字段解密失败（密钥不匹配或数据损坏）: %s", reason)
        else:
            # 已达上界：不再增长内存，标记截断。只在上限**首次**被突破时打一条
            # ERROR 说明后续新值不再逐个告警；其后新值降级 DEBUG，避免换个入口
            # 继续每请求刷 ERROR。count 仍如实累计。
            _stats["distinct_capped"] = True
            if _space_decrypt_cap_alerted.get(space_id, False):
                logger.debug("PII 字段解密失败（去重已满，新值降噪）: %s", reason)
            else:
                _space_decrypt_cap_alerted[space_id] = True
                logger.error(
                    "PII 字段解密失败去重已达上限 %d，后续新值不再逐个告警（仍计入 count）: %s",
                    _DECRYPT_FAILURE_CAP,
                    reason,
                )
        return value


def reset_key_cache() -> None:
    """重置密钥缓存（测试用）"""
    global _key_cache
    _key_cache = None
    _space_key_cache.clear()


def key_fingerprint() -> str:
    """当前 PII 密钥的指纹（SHA-256 前 16 位十六进制）。

    W18-B：换机/重装后「库里的密文还能不能解」取决于密钥是否同一把，
    但密钥本身不能出机器。指纹只用于**比对**：两台机器、或备份清单与当前
    机器指纹不一致，就说明密钥漂移了，无需暴露密钥内容。
    """
    return hashlib.sha256(_load_key()).hexdigest()[:16]


def self_check(probe: str = "pii-self-check") -> None:
    """自检：当前密钥必须能完成一次「加密 → 解密」往返。

    为什么需要：轮换密钥/重启换环境后，`decrypt_pii` 的失败是**逐字段静默降级**
    （原样返回密文，页面显示 enc.v1:…），运维看到的是"数据变成乱码"而不是"密钥错了"。
    在危险操作（密钥轮换）后跑一次往返，能把「成功但不可用」变成**当场可见的失败**。
    """
    cipher = encrypt_pii(probe)
    if not cipher or not is_encrypted(cipher):
        raise RuntimeError("PII 自检失败：加密结果没有密文标记，当前密钥不可用于写入")
    back = decrypt_pii(cipher)
    if back != probe:
        raise RuntimeError("PII 自检失败：解密往返不一致，当前密钥与写入密钥不匹配")
