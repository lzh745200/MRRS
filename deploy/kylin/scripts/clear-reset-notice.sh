#!/bin/bash
# ═══════════════════════════════════════════════════════════════
#  帮扶管理信息系统 - 重置通知自动清理脚本 (root, 由 path 单元触发)
#
#  固定读取并严格校验：
#    /opt/assistance-management-system/reset-password.txt   (root:服务组 0640)
#    /opt/assistance-management-system/reset-password.meta  (root:服务组 0644 JSON)
#    /var/lib/assistance-management-system/reset-password.consumed
#                                                            (服务用户:服务组 0600)
#  仅当 JSON 合法、space_id=="default"、user_id/username/nonce 完全一致、
#  属主/权限均符合预期时才精确删除这三个文件；任何不匹配/异常均保留文件、
#  记录 journal 错误并非零退出。脚本不接受任何外部参数或环境路径覆盖。
# ═══════════════════════════════════════════════════════════════
set -u

INSTALL_DIR="/opt/assistance-management-system"
DATA_DIR="/var/lib/assistance-management-system"
NOTICE_FILE="${INSTALL_DIR}/reset-password.txt"
META_FILE="${INSTALL_DIR}/reset-password.meta"
CONSUMED_FILE="${DATA_DIR}/reset-password.consumed"

log_journal() {
    if command -v logger >/dev/null 2>&1; then
        logger -t "assistance-reset-notice-cleanup" -- "$1" 2>/dev/null || true
    fi
}

fail() {
    log_journal "ERROR: $1"
    printf '[assistance-reset-notice-cleanup] ERROR: %s\n' "$1" >&2
    exit 1
}

if [ "$(id -u)" -ne 0 ]; then
    fail "必须以 root 运行清理脚本"
fi

PYTHON_BIN="$(command -v python3 2>/dev/null || command -v python 2>/dev/null || true)"
if [ -z "$PYTHON_BIN" ]; then
    fail "缺少可用的 Python 解释器，无法严格校验 JSON，保留通知文件"
fi

VALIDATION=""
if ! VALIDATION=$("$PYTHON_BIN" - 2>&1 <<'PY'
import grp
import json
import os
import pwd
import stat
import sys

INSTALL_DIR = "/opt/assistance-management-system"
DATA_DIR = "/var/lib/assistance-management-system"
NOTICE_FILE = INSTALL_DIR + "/reset-password.txt"
META_FILE = INSTALL_DIR + "/reset-password.meta"
CONSUMED_FILE = DATA_DIR + "/reset-password.consumed"
SERVICE_USER = "assistance-management-system"
SERVICE_GROUP = "assistance-management-system"
MAX_BYTES = 65536


def reject(reason: str) -> None:
    sys.stdout.write(reason + "\n")
    raise SystemExit(1)


try:
    service_uid = pwd.getpwnam(SERVICE_USER).pw_uid
    service_gid = grp.getgrnam(SERVICE_GROUP).gr_gid
except KeyError:
    reject("缺少服务用户或服务组")


def require_file(path: str, label: str, expected_uid: int, expected_gid: int, expected_mode: int) -> bytes:
    try:
        st = os.lstat(path)
    except OSError:
        reject(f"{label} 不存在或无法读取")
    if not stat.S_ISREG(st.st_mode):
        reject(f"{label} 不是普通文件")
    if st.st_uid != expected_uid or st.st_gid != expected_gid:
        reject(f"{label} 属主不符合预期")
    if stat.S_IMODE(st.st_mode) != expected_mode:
        reject(f"{label} 权限不符合预期")
    if st.st_size <= 0 or st.st_size > MAX_BYTES:
        reject(f"{label} 大小异常")
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError:
        reject(f"{label} 无法读取")


def strict_loads(raw: bytes, label: str) -> dict:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        reject(f"{label} 不是合法 UTF-8")
    duplicate = False

    def reject_duplicates(pairs):
        nonlocal duplicate
        seen = set()
        for key, _value in pairs:
            if key in seen:
                duplicate = True
            seen.add(key)
        return dict(pairs)

    try:
        data = json.loads(text, object_pairs_hook=reject_duplicates)
    except (ValueError, TypeError):
        reject(f"{label} 不是合法 JSON")
    if duplicate:
        reject(f"{label} 含重复键")
    if not isinstance(data, dict):
        reject(f"{label} 顶层不是 JSON 对象")
    return data


notice = require_file(NOTICE_FILE, "通知文件", 0, service_gid, 0o640)
if not notice.strip():
    reject("通知文件内容异常")
meta = strict_loads(require_file(META_FILE, "meta 文件", 0, service_gid, 0o644), "meta 文件")
consumed = strict_loads(
    require_file(CONSUMED_FILE, "consumed 文件", service_uid, service_gid, 0o600),
    "consumed 文件",
)

if type(meta.get("schema")) is not int or meta.get("schema") != 1:
    reject("meta schema 非法")
if meta.get("space_id") != "default":
    reject("meta space_id 非默认空间")
meta_user_id = meta.get("user_id")
meta_username = meta.get("username")
meta_nonce = meta.get("nonce")
meta_issued_at = meta.get("issued_at")
if type(meta_user_id) is not int or meta_user_id <= 0:
    reject("meta user_id 非法")
if not isinstance(meta_username, str) or not meta_username.strip():
    reject("meta username 非法")
if not isinstance(meta_nonce, str) or not meta_nonce.strip():
    reject("meta nonce 非法")
if not isinstance(meta_issued_at, str) or not meta_issued_at.strip():
    reject("meta issued_at 非法")

if consumed.get("space_id") != "default":
    reject("consumed space_id 非默认空间")
if type(consumed.get("user_id")) is not int or consumed.get("user_id") != meta_user_id:
    reject("consumed user_id 与 meta 不一致")
if not isinstance(consumed.get("username"), str) or consumed.get("username") != meta_username:
    reject("consumed username 与 meta 不一致")
if not isinstance(consumed.get("nonce"), str) or consumed.get("nonce") != meta_nonce:
    reject("consumed nonce 与 meta 不一致")
if not isinstance(consumed.get("changed_at"), str) or not consumed.get("changed_at").strip():
    reject("consumed changed_at 非法")

sys.stdout.write("MATCH\n")
PY
); then
    log_journal "ERROR: 通知清理校验未通过，保留文件: ${VALIDATION}"
    printf '[assistance-reset-notice-cleanup] ERROR: 校验未通过: %s\n' "$VALIDATION" >&2
    exit 1
fi
if [ "$VALIDATION" != "MATCH" ]; then
    fail "校验输出异常，保留通知文件"
fi

rm -f -- "$NOTICE_FILE" || fail "删除通知文件失败"
rm -f -- "$META_FILE" || fail "删除 meta 文件失败"
rm -f -- "$CONSUMED_FILE" || fail "删除 consumed 标记失败"
log_journal "默认空间重置通知已验证匹配并删除"
exit 0
