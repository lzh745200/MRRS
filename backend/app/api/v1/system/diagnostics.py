# -*- coding: utf-8 -*-
"""诊断包导出 API（P0-7，2026-10-17）。

现场排障时，运维需要把「版本 / 迁移状态 / 数据库健康 / 日志尾部 / 资源快照」
一次性带回，而不是隔着电话逐个问用户要。本模块提供两个端点（**均仅管理员**）：

* ``GET /api/v1/system/diagnostics/summary`` —— 结构化诊断摘要（JSON）；
* ``GET /api/v1/system/diagnostics/bundle`` —— 诊断包 ZIP 下载（含 SHA256 校验单）。

安全边界（硬要求，改动时不得放宽）：

1. **仅管理员**：两个端点第一行 ``require_admin``；
2. **不携带任何凭据**：不输出配置项（``Settings`` 只取版本号这一个白名单字段），
   自然不包括 SECRET_KEY / ENCRYPTION_KEY / DATABASE_URL 等；
3. **日志与文本出站前脱敏**：手机号 / 身份证号 / 口令类键值对打码 ——
   日志里出现过 SQL 原文与用户输入，直接打包会把 PII 带出机器；
4. **异常只出境类名**（``type(exc).__name__``），不出原文：
   无认证的 ``/health`` 系列早已按此收敛，本模块沿用同一口径；
5. **导出动作写审计**（``write_work_log``），写审计失败也不阻断导出（但留日志）。

为什么端点是 **同步 ``def``**：``psutil.cpu_percent(interval>0)`` 是阻塞采样
（内部 sleep），在 ``async def`` 里直接调用会冻结事件循环；同步端点由 FastAPI
丢进线程池执行，阻塞是安全的（与 2026-09-03 工单的结论一致）。
"""

import hashlib
import io
import json
import logging
import os
import platform
import re
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.permission_utils import require_admin
from app.core.response import success_response
from app.core.security import get_current_user
from app.services.work_log_service import write_work_log
from app.utils import paths

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/diagnostics", tags=["系统诊断"])

# 日志尾部行数上限（诊断包体积与信息量的折中：500 行 ≈ 100KB 级）
TAIL_LINES = 500
# 表行数清单的表数上限（防御性：正常部署远小于 300 张表）
MAX_TABLES = 300

# ── 脱敏规则 ────────────────────────────────────────────────────────────────
# 手机号：保留前 3 位（运营商可辨），其余打码。
# 用 (?<!\d)/(?!\d) 而不是 \b —— 中文日志里 "电话13812345678" 的中文与数字
# 都算 \w，\b 在它们之间不成立，实测会漏脱敏（2026-10-17 单测抓到）。
_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d)\d{8}(?!\d)")
# 身份证号（18 位，末位可为 X）
_ID_CARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
# 口令/令牌类键值对：`password=xxx` / `"token": "xxx"` / `Authorization: Bearer xxx`
# 值取 1~2 个 token：`Authorization: Bearer <jwt>` 两段都要盖住。
#
# S0 加固（2026-12-27）：原正则用 ``\b`` 做整词边界，**在下划线复合键上不成立**
# （``_`` 属于 \w，``pii_key_secret`` 里 ``secret`` 两侧没有 \b），实测下列全部漏脱敏：
#   SECRET_KEY=… / PII_ENCRYPTION_KEY: … / "pii_key_secret": "…" /
#   fernet_key=… / BACKUP_ENCRYPTION_KEY = '…' / encryption_key=… / DATABASE_URL=…
# 备份包 backup_info 恰好携带 pii_key_secret / fernet_key 字段，一旦进日志即随包外发。
# 因此键名改为「标识符子串」匹配：允许键名前后带任意标识符片段，
# 只要其中出现敏感词即命中；同时把键名清单扩展到 20 类。
_SECRET_KEY_WORDS = (
    "password",
    "passwd",
    "pwd",
    "token",
    "secret",
    "access[_-]?key",
    "api[_-]?key",
    "auth[_-]?key",
    "authorization",
    "encryption[_-]?key",
    "private[_-]?key",
    "fernet[_-]?key",
    "pii[_-]?key",
    "backup[_-]?key",
    "credential",
    "cookie",
    "session[_-]?id",
    "jwt",
    "bearer",
    "database[_-]?url",
)
_SECRET_KV_RE = re.compile(
    r"(?i)"
    r"([A-Za-z0-9_.\-]*(?:" + "|".join(_SECRET_KEY_WORDS) + r")[A-Za-z0-9_.\-]*)"
    r"(\s*[\"']?\s*[:=]\s*[\"']?)"
    r"([^\s\"',]+(?:\s+[^\s\"',]+)?)"
)
# 兜底：即使没有键名，高熵凭据也不得出站。
# Fernet token（gAAAAA 开头）/ JWT（三段点分）/ 长 base64（≥40 且大小写数字齐全）。
_FERNET_TOKEN_RE = re.compile(r"gAAAAA[A-Za-z0-9+/=_\-]{16,}")
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")
_LONG_B64_RE = re.compile(r"(?<![A-Za-z0-9+/=_\-])[A-Za-z0-9+/=_\-]{40,}(?![A-Za-z0-9+/=_\-])")


def _looks_high_entropy(token: str) -> bool:
    """长串是否像凭据（大小写 + 数字齐全）。

    纯小写十六进制（sha256/md5 校验值）不算凭据，避免把校验单与哈希打码。
    """
    has_upper = any(c.isupper() for c in token)
    has_lower = any(c.islower() for c in token)
    has_digit = any(c.isdigit() for c in token)
    return has_upper and has_lower and has_digit


def redact_text(raw: str) -> str:
    """诊断出站文本脱敏：口令类键值对 / 裸凭据 / 手机号 / 身份证号。

    顺序：先按键值对盖（保留键名便于定位），再盖裸凭据，最后盖手机号与
    身份证（它们的值可能已被前两步替换，避免二次误伤）。
    """
    masked = _SECRET_KV_RE.sub(lambda m: m.group(1) + m.group(2) + "***", raw)
    masked = _FERNET_TOKEN_RE.sub("***", masked)
    masked = _JWT_RE.sub("***", masked)
    masked = _LONG_B64_RE.sub(
        lambda m: "***" if _looks_high_entropy(m.group(0)) else m.group(0), masked
    )
    masked = _PHONE_RE.sub(lambda m: m.group(1) + "*" * 8, masked)
    masked = _ID_CARD_RE.sub("*" * 18, masked)
    return masked


def redact_path(path: Optional[Path]) -> Optional[str]:
    """路径脱敏：只保留末两级，避免单位名与用户名随诊断包外泄。"""
    if path is None:
        return None
    parts = [part for part in Path(path).parts if part not in ("\\", "/")]
    if not parts:
        return None
    tail = parts[-2:] if len(parts) >= 2 else parts
    return "/".join(tail)


# ── 禁词闸门（S0）：打包前扫描最终产物，命中即拒绝导出（fail-closed） ────────
# 宁可让管理员重试，也不得把密钥/口令随包外发。
_MIN_KNOWN_SECRET_LEN = 8
_MIN_PATTERN_VALUE_LEN = 16
# 键名与 redact_text 同口径（标识符子串），否则 `SECRET_KEY=…` 这类
# 复合键（敏感词后还有 `_KEY`）会漏过闸门 —— 闸门必须比脱敏更严，不能更松。
_FORBIDDEN_KV_RE = re.compile(
    r"(?i)"
    r"[A-Za-z0-9_.\-]*(?:secret|password|passwd|pwd|token|fernet|pii[_-]?key"
    r"|encryption[_-]?key|private[_-]?key|credential|database[_-]?url)[A-Za-z0-9_.\-]*"
    r"\s*[\"']?\s*[:=]\s*[\"']?"
    r"(?!\*)"  # 已被脱敏为 *** 的不算
    r"([^\s\"',]{%d,})" % _MIN_PATTERN_VALUE_LEN
)


class DiagnosticsSecretLeak(RuntimeError):
    """诊断包内出现疑似未脱敏凭据（禁词闸门命中），拒绝导出。"""


def _collect_known_secret_values() -> list:
    """收集本机运行时密钥原文（best-effort，读取失败静默跳过）。

    只用于**比对是否出现在出站文本里**，绝不写入诊断包。
    """
    values = []
    # 只取 Settings 已声明的字段：pydantic v2 对未声明字段的 getattr 会抛
    # ValueError（不是 AttributeError），裸 getattr 会把闸门自己打崩。
    # BACKUP_ENCRYPTION_KEY 不在 Settings 上，只从运行时密钥文件读（见下）。
    candidates = [
        getattr(settings, "SECRET_KEY", None),
        getattr(settings, "ENCRYPTION_KEY", None),
    ]
    try:
        from app.utils.runtime_secrets import get_secret

        candidates.extend(
            [
                get_secret("PII_AESSIV_KEY"),
                get_secret("ENCRYPTION_FERNET_KEY"),
                get_secret("BACKUP_ENCRYPTION_KEY"),
            ]
        )
    except Exception as exc:  # noqa: BLE001 - 闸门取密钥失败只降级为模式匹配  # nosec:swallow
        logger.debug("禁词闸门读取运行时密钥失败（降级为模式匹配）: %s", type(exc).__name__)
    for candidate in candidates:
        if isinstance(candidate, str) and len(candidate.strip()) >= _MIN_KNOWN_SECRET_LEN:
            values.append(candidate.strip())
    return values


def assert_no_secret_leak(text: str) -> None:
    """扫描出站文本，命中疑似凭据即抛 :class:`DiagnosticsSecretLeak`。

    两层判据：
    1. **精确比对**：本机运行时密钥原文出现在文本里（零误报）；
    2. **模式兜底**：敏感键名后跟长度 ≥16 的未打码值。

    命中时**不重试、不降级**，直接中止导出。
    """
    for secret in _collect_known_secret_values():
        if secret in text:
            raise DiagnosticsSecretLeak("出站文本包含本机运行时密钥原文")
    for match in _FORBIDDEN_KV_RE.finditer(text):
        value = match.group(1)
        if value.isdigit():
            continue
        raise DiagnosticsSecretLeak("疑似未脱敏凭据（敏感键名后跟长值）")


def _safe_size(path: Optional[Path]) -> Optional[int]:
    """文件大小（不存在/不可读 → None，绝不抛）。"""
    if path is None:
        return None
    try:
        return path.stat().st_size
    except OSError:
        return None


def _resolve_log_file() -> Optional[Path]:
    """定位当前日志文件：Settings.LOG_FILE 优先，其次运行时日志目录。

    两者都可能为 None/不存在（打包环境路径由 Electron 注入），
    故返回 Optional 交给调用方降级。
    """
    candidates = [Path(settings.LOG_FILE), paths.get_log_path("app.log")]
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:  # pragma: no cover - 极端非法路径（长度/权限）
            continue
    return None


def _tail_lines(path: Path, limit: int) -> list:
    """读文件尾部若干行（errors=replace：日志可能是混合编码）。"""
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        lines = handle.readlines()
    return lines[-limit:]


def _runtime_db_path() -> Optional[Path]:
    """运行时数据库路径（以 DATABASE_URL 解析链为准，见 utils/paths.py）。"""
    try:
        return paths.get_database_path()
    except Exception as exc:  # noqa: BLE001 - 诊断不允许因路径解析失败而整体失败
        logger.warning("诊断：解析数据库路径失败（%s）", type(exc).__name__)
        return None


def _build_snapshot() -> dict:
    """构建信息（版本/git hash/构建时间/构建者）。"""
    try:
        from app.core.build_info import get_build_info

        info = get_build_info() or {}
    except Exception as exc:  # noqa: BLE001 - 体检单项失败降级为 error_type 返回，不中断整轮体检
        return {"error_type": type(exc).__name__}
    return {key: info.get(key) for key in ("version", "git_hash", "build_time", "builder")}


def _platform_snapshot() -> dict:
    """运行环境（不含主机名 —— 主机名可反查单位，诊断包要外发，不采集）。"""
    return {
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "python_version": sys.version.split()[0],
        "frozen": bool(getattr(sys, "frozen", False)),
    }


def _migration_snapshot() -> dict:
    """Alembic 迁移状态（复用 main 的模块级状态，不重复跑迁移）。"""
    try:
        from app.main import _migration_status
    except Exception as exc:  # noqa: BLE001 - 体检单项失败降级为 error_type 返回，不中断整轮体检
        return {"error_type": type(exc).__name__}
    return {
        "at_head": _migration_status.get("at_head"),
        "head": _migration_status.get("head"),
        "error_type": _migration_status.get("error_type"),
    }


def _database_snapshot(db: Session, db_path: Optional[Path]) -> dict:
    """数据库健康：文件大小 / 完整性检查 / 各表行数（截断）。"""
    snapshot: dict = {
        # S0：诊断包要外发，绝对路径会带出单位名/用户名，只保留末两级
        "path": redact_path(db_path),
        "exists": bool(db_path is not None and db_path.is_file()),
        "size_bytes": _safe_size(db_path),
    }
    try:
        snapshot["integrity_check"] = str(db.execute(text("PRAGMA integrity_check")).scalar())
    except Exception as exc:  # noqa: BLE001 - 体检单项失败降级为 error_type 返回，不中断整轮体检
        snapshot["integrity_check"] = None
        snapshot["integrity_error_type"] = type(exc).__name__

    try:
        bind = db.get_bind()
        preparer = bind.dialect.identifier_preparer
        names = sorted(sa_inspect(bind).get_table_names())
        snapshot["table_count"] = len(names)
        snapshot["tables_truncated"] = len(names) > MAX_TABLES
        counts = {}
        for name in names[:MAX_TABLES]:
            # 表名取自 sqlite_master（不是用户输入），再经 dialect 的标识符引号器转义。
            # nosec 必须与 bandit 报出的**同一行**，写在上一行会被忽略并照旧报 B608
            # （2026-10-17 本地 bandit -ll 实测抓到）。
            quoted = preparer.quote(name)
            count_sql = text(f"SELECT COUNT(*) FROM {quoted}")  # nosec B608 - sqlite_master 表名 + dialect 引号器
            counts[name] = int(db.execute(count_sql).scalar() or 0)
        snapshot["tables"] = counts
    except Exception as exc:  # noqa: BLE001 - 体检单项失败降级为 error_type 返回，不中断整轮体检
        snapshot["tables"] = {}
        snapshot["tables_error_type"] = type(exc).__name__
    return snapshot


def _log_snapshot(log_file: Optional[Path]) -> dict:
    """日志文件概况。"""
    if log_file is None:
        return {"available": False}
    try:
        modified_at = datetime.fromtimestamp(log_file.stat().st_mtime, tz=timezone.utc).isoformat(
            timespec="seconds"
        )
    except OSError:
        modified_at = None
    return {
        "available": True,
        # S0：同上，路径脱敏
        "file": redact_path(log_file),
        "size_bytes": _safe_size(log_file),
        "modified_at": modified_at,
    }


def _resource_snapshot() -> dict:
    """资源快照（读不到就降级为 error_type，不拖垮整份诊断）。"""
    snapshot: dict = {"cpu_percent": None, "memory_percent": None, "disk_percent": None}
    try:
        import psutil

        snapshot["cpu_percent"] = psutil.cpu_percent(interval=0.2)
        snapshot["memory_percent"] = psutil.virtual_memory().percent
        # 跨平台取根分区：Windows 取系统盘（SystemDrive），Linux/麒麟取 "/"
        # （硬编码 "C:\\" 回退在麒麟上会直接 FileNotFoundError，2026-09-03 工单已收敛）
        root = os.environ.get("SystemDrive") or os.path.abspath(os.sep)
        snapshot["disk_percent"] = psutil.disk_usage(root).percent
    except Exception as exc:  # noqa: BLE001 - 体检单项失败降级为 error_type 返回，不中断整轮体检
        snapshot["error_type"] = type(exc).__name__
    return snapshot


def _business_snapshot(db: Session) -> dict:
    """业务运行状态（W18 P1-3）：备份 / 调度器 / 失败任务 / 数据包占用。

    原诊断包只有基础设施快照（版本/平台/迁移/数据库/日志/资源），现场最常问的
    三句答不出来：「昨晚备份成功了吗」「提醒为什么没发」「导入为什么失败」。
    本段补齐业务侧状态，并沿用既有的脱敏边界：只出**数量/时间/类型/类名**，
    不出异常原文、数据库路径与文件名。
    """
    business: dict = {}

    # ── 备份：最近一次时间 + 数量（失败与否看 last_backup_status）──
    try:
        from app.services.backup_service import BackupService

        backups = BackupService(db).list_backups()
        last = backups[0] if backups else None
        business["backup"] = {
            "count": len(backups),
            "last_backup_at": str(last.created_at) if last is not None else None,
            "last_backup_size_bytes": getattr(last, "file_size", None),
            "last_backup_type": getattr(last, "backup_type", None),
        }
    except Exception as exc:  # noqa: BLE001 - 诊断不允许因单段失败而整体失败
        business["backup"] = {"error_type": type(exc).__name__}

    # ── 调度器：是否在跑 + 已登记的周期任务 ──
    try:
        from app.services import backup_scheduler as sched

        timers = list(getattr(sched, "_timers", []))
        business["scheduler"] = {
            "started": bool(getattr(sched, "_scheduler_started", False)),
            "job_count": len(timers),
            "alive_count": sum(1 for t in timers if hasattr(t, "is_alive") and t.is_alive()),
            "jobs": sorted({t.name for t in timers if getattr(t, "name", None)}),
        }
    except Exception as exc:  # noqa: BLE001 - 体检单项失败降级为 error_type 返回，不中断整轮体检
        business["scheduler"] = {"error_type": type(exc).__name__}

    # ── 后台任务：失败数量与最近失败类型 ──
    try:
        from app.api.v1.system.tasks import get_tasks_diagnostics

        business["tasks"] = get_tasks_diagnostics()
    except Exception as exc:  # noqa: BLE001 - 体检单项失败降级为 error_type 返回，不中断整轮体检
        business["tasks"] = {"error_type": type(exc).__name__}

    # ── 数据包占用：导出目录体积（P1-6 保留策略的可见化）──
    try:
        from app.services.data_package_service import DataPackageService

        svc = DataPackageService(db)
        business["data_packages"] = {
            "export_dir_size_mb": round(svc.get_upload_dir_size() / (1024 * 1024), 2),
        }
    except Exception as exc:  # noqa: BLE001 - 体检单项失败降级为 error_type 返回，不中断整轮体检
        business["data_packages"] = {"error_type": type(exc).__name__}

    # ── PII 加密：密钥指纹 + 存量密文可解性 ──
    # 换机/重装后最典型的事故是"能登录、能看列表，但身份证号全是乱码"。
    # 指纹用于比对（不泄露密钥），可解性用启动预检的同一判据，避免两套口径。
    try:
        from app.core.pii_crypto import decrypt_failure_stats, key_fingerprint
        from app.startup.preflight import _check_encryption_key

        business["pii_encryption"] = {
            "key_fingerprint": key_fingerprint(),
            **_check_encryption_key(),
            # W18-offline P1-1：运行期解密失败累计（换机/重装后密钥漂移的事实证据）。
            # 注意区分两个数：count 是失败**调用次数**（随请求量增长），distinct_values
            # 才是去重后「解不开多少个字段值」—— 判断数据损坏面要看后者。
            "decrypt_failures": decrypt_failure_stats(),
        }
    except Exception as exc:  # noqa: BLE001 - 体检单项失败降级为 error_type 返回，不中断整轮体检
        business["pii_encryption"] = {"error_type": type(exc).__name__}

    return business


def collect_diagnostics(db: Session) -> dict:
    """汇总一份完整诊断（summary 端点与 bundle 包共用同一份数据）。"""
    db_path = _runtime_db_path()
    log_file = _resolve_log_file()
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "version": settings.PROJECT_VERSION,
        "build": _build_snapshot(),
        "platform": _platform_snapshot(),
        "database": _database_snapshot(db, db_path),
        "migration": _migration_snapshot(),
        "logs": _log_snapshot(log_file),
        "resources": _resource_snapshot(),
        "business": _business_snapshot(db),
    }


_BUNDLE_README = """帮扶管理信息系统 —— 诊断包

用途：交给技术支持远程排查问题。

本包内容
  summary.json      系统状态（版本/迁移/数据库健康/日志概况/资源/业务状态）
  app.log.tail      最近 %(tail)d 行日志（已脱敏）
  checksums.txt     各文件 SHA-256（可用 `sha256sum -c checksums.txt` 校验）

本包不含（硬性保证）
  × 任何密钥、口令、令牌（键值对与高熵串均已打码为 ***）
  × 身份证号、手机号（已打码）
  × 数据库与日志的绝对路径（只保留末两级目录名）

如需核对文件未被改动，请用 checksums.txt 校验。
生成时间：%(generated_at)s
"""


def _build_bundle_zip(summary: dict) -> bytes:
    """把诊断摘要 + 日志尾部打包为 ZIP（含 `sha256sum -c` 兼容的校验单）。

    S0：打包前跑禁词闸门 :func:`assert_no_secret_leak`——命中即抛
    :class:`DiagnosticsSecretLeak`，**不产出 ZIP**（fail-closed）。
    """
    summary_text = json.dumps(summary, ensure_ascii=False, indent=2)
    files = {"summary.json": summary_text.encode("utf-8")}
    log_file = _resolve_log_file()
    if log_file is None:
        files["app.log.tail.missing"] = "未找到日志文件（LOG_FILE/LOG_DIR 可能未配置）".encode("utf-8")
    else:
        try:
            redacted = "".join(redact_text(line) for line in _tail_lines(log_file, TAIL_LINES))
            files["app.log.tail"] = redacted.encode("utf-8", errors="replace")
        except OSError as exc:
            files["app.log.tail.unreadable"] = type(exc).__name__.encode("utf-8")

    files["README.txt"] = (
        _BUNDLE_README
        % {
            "tail": TAIL_LINES,
            "generated_at": summary.get("generated_at", ""),
        }
    ).encode("utf-8")

    # 禁词闸门：逐个出站文本扫描，命中即中止（宁可失败也不外发凭据）
    # 注：files 内全部成员在入表前已 encode 为 bytes（含 README），此处直接 decode 扫描
    for name, data in files.items():
        try:
            assert_no_secret_leak(data.decode("utf-8", errors="replace"))
        except DiagnosticsSecretLeak:
            logger.error("诊断包禁词闸门命中，已中止导出（文件=%s）", name)
            raise

    checksums = "".join(
        "%s  %s\n" % (hashlib.sha256(data).hexdigest(), name) for name, data in sorted(files.items())
    )
    files["checksums.txt"] = checksums.encode("utf-8")

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _audit_export(db: Session, current_user, blocked: bool = False) -> None:
    """导出动作写审计（失败不阻断导出，但必须留痕）。

    ``blocked=True`` 用于禁词闸门命中（未产出文件）：被拦下这件事本身也要留痕，
    否则"反复触发闸门"在审计里看不见。
    """
    try:
        write_work_log(
            db,
            "system",
            "export",
            0,
            "diagnostics-bundle",
            user_id=getattr(current_user, "id", None),
            username=getattr(current_user, "username", ""),
            detail="诊断包导出被禁词闸门拦截（未产出文件）" if blocked else "导出系统诊断包",
        )
    except Exception as exc:  # noqa: BLE001 - 体检单项失败降级为 error_type 返回，不中断整轮体检
        logger.error("诊断包导出审计写入失败: %s", type(exc).__name__, exc_info=True)


@router.get("/summary", summary="诊断摘要（仅管理员）")
def diagnostics_summary(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """返回结构化诊断摘要（版本/迁移/数据库/日志/资源）。"""
    require_admin(current_user)
    return success_response(data=collect_diagnostics(db))


@router.get("/bundle", summary="诊断包下载（仅管理员）")
def diagnostics_bundle(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """返回诊断包 ZIP（summary.json + 脱敏日志尾部 + README + SHA256 校验单）。

    S0：禁词闸门命中时返回 409，**不产出文件**（fail-closed，且不提供重试建议，
    避免反复触发）。
    """
    require_admin(current_user)
    try:
        payload = _build_bundle_zip(collect_diagnostics(db))
    except DiagnosticsSecretLeak as exc:
        # 被拦下也要留痕（失败不阻断 409 返回）
        _audit_export(db, current_user, blocked=True)
        raise HTTPException(
            status_code=409,
            detail=(
                "诊断包生成失败：为避免泄露密钥，系统中止了导出（日志中出现了密钥类内容）。"
                "这通常说明日志里记录了不该记录的信息。"
                "下一步：请把这条提示截图发给技术支持，不要反复重试。"
                "求助：技术支持。回退：无需回退，未导出任何文件。"
            ),
        ) from exc
    _audit_export(db, current_user)
    filename = "diagnostics-%s.zip" % datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return Response(
        content=payload,
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="%s"' % filename,
            # 与 checksums.txt 内的校验值同源：前端"点击复制"直接读它，不必重算
            "X-Bundle-Sha256": hashlib.sha256(payload).hexdigest(),
        },
    )
