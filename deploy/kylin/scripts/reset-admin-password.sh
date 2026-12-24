#!/bin/bash
# ═══════════════════════════════════════════════════════════════
#  帮扶管理信息系统 - 麒麟离线超级管理员密码重置入口 (root 包装)
#
#  用法（独立服务版 DEB）：
#    sudo assistance-reset-admin-password [--username 用户名]
#
#  流程（实施一期 §5.2）：
#    1. 仅 root 可执行；加载 /opt/assistance-management-system/config/kylin.env；
#    2. 记录服务状态，若运行中先停止，退出时按原状态恢复（trap）；
#    3. runuser 降权为服务用户执行冻结后端 --reset-admin-password，
#       默认只操作默认数据空间，不产生 root 属主 SQLite 文件；
#    4. 成功后由 root 原子安装 /opt/.../reset-password.txt (root:服务组 0640)
#       与 reset-password.meta (0644 JSON)，删除旧 consumed 标记与暂存文件；
#    5. 终端打印新密码与首次登录必须改密提示；任何失败保留 0600 暂存、
#       不覆盖既有通知、不打印密码、退出非 0。
#
#  兼容 Electron 版 DEB（无 systemd 服务）：以桌面用户降权执行同一 CLI，
#  暂存文件放在该用户数据目录并仅打印重置结果。
# ═══════════════════════════════════════════════════════════════
set -u

APP_NAME="assistance-management-system"
SERVICE_NAME="${APP_NAME}.service"
SERVICE_USER="${APP_NAME}"
SERVICE_GROUP="${APP_NAME}"
INSTALL_DIR="/opt/${APP_NAME}"
STANDALONE_BACKEND="${INSTALL_DIR}/backend/assistance-management-backend"
STANDALONE_ENV="${INSTALL_DIR}/config/kylin.env"
ELECTRON_ROOTS=("/opt/${APP_NAME}" "/opt/帮扶管理系统")
DATA_DIR="/var/lib/${APP_NAME}"
STAGING_FILE="${DATA_DIR}/reset-password.staging"
NOTICE_FILE="${INSTALL_DIR}/reset-password.txt"
META_FILE="${INSTALL_DIR}/reset-password.meta"
CONSUMED_FILE="${DATA_DIR}/reset-password.consumed"

err() { printf '[assistance-reset-admin-password] %s\n' "$*" >&2; }
die() { err "$*"; exit 1; }

MODE=""
BACKEND=""
find_backend() {
    local dir
    if [ -x "$STANDALONE_BACKEND" ] && [ -f "$STANDALONE_ENV" ]; then
        MODE="standalone"
        BACKEND="$STANDALONE_BACKEND"
        return 0
    fi
    for dir in "${ELECTRON_ROOTS[@]}"; do
        if [ -x "$dir/resources/backend/assistance-backend/assistance-backend" ]; then
            MODE="electron"
            BACKEND="$dir/resources/backend/assistance-backend/assistance-backend"
            return 0
        fi
    done
    return 1
}

if ! find_backend; then
    die "未找到已安装的后端程序。请先安装麒麟版 DEB 安装包，或确认安装目录为 /opt/${APP_NAME}。"
fi

# 帮助信息不修改任何数据：允许普通用户查看。
if [ "${1:-}" = "--help" ] || [ "${1:-}" = "-h" ]; then
    exec "$BACKEND" --reset-admin-password "$@"
fi

if [ "$(id -u)" -ne 0 ]; then
    die "必须以 root 运行：请使用 sudo assistance-reset-admin-password [--username 用户名]。"
fi

# 只接受可选的 --username，拒绝透传其他参数（不接收命令行密码）。
CLI_ARGS=()
if [ "$#" -gt 0 ]; then
    if [ "$#" -eq 1 ]; then
        case "$1" in
            --username=*)
                CLI_ARGS=("$1")
                ;;
            *)
                die "用法: sudo assistance-reset-admin-password [--username 用户名]"
                ;;
        esac
    elif [ "$#" -eq 2 ] && [ "$1" = "--username" ] && [ -n "$2" ]; then
        CLI_ARGS=(--username "$2")
    else
        die "用法: sudo assistance-reset-admin-password [--username 用户名]"
    fi
fi

# ── 独立服务版（DEB + systemd）────────────────────────────────────────────
if [ "$MODE" = "standalone" ]; then
    [ -d "$DATA_DIR" ] || die "数据目录不存在: ${DATA_DIR}"
    set -a
    # shellcheck disable=SC1090
    . "$STANDALONE_ENV" || { set +a; die "无法读取环境配置: ${STANDALONE_ENV}"; }
    set +a
    export HOME="$DATA_DIR"
    export BUMOFU_DATA_DIR="${BUMOFU_DATA_DIR:-$DATA_DIR}"
    export DATABASE_URL="${DATABASE_URL:-sqlite:///$DATA_DIR/database/rural_revitalization.db}"
    export CONTROL_DATABASE_URL="${CONTROL_DATABASE_URL:-sqlite:///$DATA_DIR/control/control.db}"
    export SPACES_DIR="${SPACES_DIR:-$DATA_DIR/spaces}"
    export PII_IMPORT_TMP_DIR="${PII_IMPORT_TMP_DIR:-$DATA_DIR/control/import-tmp}"
    export RESET_PASSWORD_STAGING_FILE="$STAGING_FILE"
    export RESET_PASSWORD_NOTICE_FILE="$NOTICE_FILE"
    export RESET_PASSWORD_NOTICE_META="$META_FILE"
    export RESET_PASSWORD_CONSUMED_MARKER="$CONSUMED_FILE"

    command -v runuser >/dev/null 2>&1 || die "系统缺少 runuser（util-linux），无法安全降权执行后端。"

    WAS_ACTIVE=0
    if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet "$SERVICE_NAME" 2>/dev/null; then
        WAS_ACTIVE=1
    fi

    NOTICE_TMP=""
    META_TMP=""
    NOTICE_BACKUP=""
    META_BACKUP=""
    OWN_NOTICE_INSTALLED=0
    OWN_META_INSTALLED=0
    SERVICE_RESTARTED=0
    on_exit() {
        local rc=$?
        if [ "$rc" -ne 0 ] && { [ "$OWN_NOTICE_INSTALLED" = "1" ] || [ "$OWN_META_INSTALLED" = "1" ]; }; then
            # 安装过程中失败：尽量恢复旧通知，避免出现半安装状态。
            if [ "$OWN_NOTICE_INSTALLED" = "1" ]; then
                if [ -n "$NOTICE_BACKUP" ] && [ -f "$NOTICE_BACKUP" ]; then
                    mv -f -- "$NOTICE_BACKUP" "$NOTICE_FILE" 2>/dev/null || rm -f -- "$NOTICE_FILE" 2>/dev/null || true
                    NOTICE_BACKUP=""
                else
                    rm -f -- "$NOTICE_FILE" 2>/dev/null || true
                fi
            fi
            if [ "$OWN_META_INSTALLED" = "1" ]; then
                if [ -n "$META_BACKUP" ] && [ -f "$META_BACKUP" ]; then
                    mv -f -- "$META_BACKUP" "$META_FILE" 2>/dev/null || rm -f -- "$META_FILE" 2>/dev/null || true
                    META_BACKUP=""
                else
                    rm -f -- "$META_FILE" 2>/dev/null || true
                fi
            fi
        fi
        [ -n "$NOTICE_TMP" ] && rm -f -- "$NOTICE_TMP" 2>/dev/null || true
        [ -n "$META_TMP" ] && rm -f -- "$META_TMP" 2>/dev/null || true
        [ -n "$NOTICE_BACKUP" ] && rm -f -- "$NOTICE_BACKUP" 2>/dev/null || true
        [ -n "$META_BACKUP" ] && rm -f -- "$META_BACKUP" 2>/dev/null || true
        if [ "$WAS_ACTIVE" = "1" ] && [ "$SERVICE_RESTARTED" = "0" ]; then
            if systemctl start "$SERVICE_NAME" >/dev/null 2>&1; then
                SERVICE_RESTARTED=1
            else
                err "警告: 服务未能恢复启动，请手动执行: sudo systemctl start ${SERVICE_NAME}"
            fi
        fi
        exit "$rc"
    }
    trap on_exit EXIT

    if [ "$WAS_ACTIVE" = "1" ]; then
        if ! systemctl stop "$SERVICE_NAME" >/dev/null 2>&1; then
            die "无法停止 ${SERVICE_NAME}，已中止重置且未修改任何密码。"
        fi
    fi

    if ! runuser -u "$SERVICE_USER" -- env \
        HOME="$DATA_DIR" \
        BUMOFU_DATA_DIR="$BUMOFU_DATA_DIR" \
        DATABASE_URL="$DATABASE_URL" \
        CONTROL_DATABASE_URL="$CONTROL_DATABASE_URL" \
        SPACES_DIR="$SPACES_DIR" \
        PII_IMPORT_TMP_DIR="$PII_IMPORT_TMP_DIR" \
        RESET_PASSWORD_STAGING_FILE="$STAGING_FILE" \
        "$BACKEND" --reset-admin-password "${CLI_ARGS[@]}" --notice-staging "$STAGING_FILE"; then
        die "密码重置失败，原密码与既有通知保持不变。"
    fi

    # 严格校验 CLI 写出的 0600 暂存文件。
    if [ ! -f "$STAGING_FILE" ] || [ -L "$STAGING_FILE" ]; then
        die "未找到合法的重置暂存文件，无法安装登录通知。"
    fi
    STAGING_MODE=$(stat -c '%a' "$STAGING_FILE" 2>/dev/null || true)
    STAGING_OWNER=$(stat -c '%U' "$STAGING_FILE" 2>/dev/null || true)
    if [ "$STAGING_MODE" != "600" ] || [ "$STAGING_OWNER" != "$SERVICE_USER" ]; then
        die "暂存文件属主或权限不符合要求（须为 ${SERVICE_USER} 且 0600）。"
    fi
    get_staging_value() {
        sed -n "s/^$1=//p" "$STAGING_FILE" | head -n 1
    }
    ST_SCHEMA=$(get_staging_value schema)
    ST_SPACE_ID=$(get_staging_value space_id)
    ST_USER_ID=$(get_staging_value user_id)
    ST_USERNAME=$(get_staging_value username)
    ST_NONCE=$(get_staging_value nonce)
    ST_ISSUED_AT=$(get_staging_value issued_at)
    ST_PASSWORD=$(get_staging_value password)
    case "$ST_USER_ID" in
        ''|*[!0-9]*) die "暂存文件格式异常：用户标识非法。" ;;
    esac
    case "$ST_NONCE" in
        ''|*[!A-Za-z0-9]*) die "暂存文件格式异常：nonce 非法。" ;;
    esac
    case "$ST_USERNAME" in
        ''|*\"*|*\\*|*'
'*) die "暂存文件格式异常：用户名非法。" ;;
    esac
    if [ "$ST_SCHEMA" != "1" ] || [ "$ST_SPACE_ID" != "default" ] || [ -z "$ST_ISSUED_AT" ] || [ -z "$ST_PASSWORD" ]; then
        die "暂存文件格式异常：必要字段缺失。"
    fi

    # 预生成通知与 meta 临时文件（先写临时文件，成功后再原子替换）。
    NOTICE_TMP=$(mktemp "${INSTALL_DIR}/.reset-password.txt.XXXXXX") || die "无法创建通知临时文件，暂存文件已保留。"
    META_TMP=$(mktemp "${INSTALL_DIR}/.reset-password.meta.XXXXXX") || die "无法创建 meta 临时文件，暂存文件已保留。"
    {
        printf '帮扶管理信息系统 - 离线超级管理员密码重置\n'
        printf '数据空间: default\n'
        printf '用户名: %s\n' "$ST_USERNAME"
        printf '临时密码: %s\n' "$ST_PASSWORD"
        printf '签发时间(UTC): %s\n' "$ST_ISSUED_AT"
        printf '首次登录后系统会强制要求修改密码；本通知会在改密成功后自动清理。\n'
    } > "$NOTICE_TMP" || die "写入通知临时文件失败，暂存文件已保留。"
    printf '{"schema":1,"space_id":"default","user_id":%s,"username":"%s","nonce":"%s","issued_at":"%s"}\n' \
        "$ST_USER_ID" "$ST_USERNAME" "$ST_NONCE" "$ST_ISSUED_AT" > "$META_TMP" \
        || die "写入 meta 临时文件失败，暂存文件已保留。"
    chown "root:${SERVICE_GROUP}" "$NOTICE_TMP" 2>/dev/null || die "设置通知文件属主失败，暂存文件已保留。"
    chmod 0640 "$NOTICE_TMP" || die "设置通知文件权限失败，暂存文件已保留。"
    chown "root:${SERVICE_GROUP}" "$META_TMP" 2>/dev/null || die "设置 meta 文件属主失败，暂存文件已保留。"
    chmod 0644 "$META_TMP" || die "设置 meta 文件权限失败，暂存文件已保留。"

    if [ -f "$NOTICE_FILE" ]; then
        NOTICE_BACKUP=$(mktemp "${INSTALL_DIR}/.reset-password.txt.bak.XXXXXX") || die "无法备份旧通知，暂存文件已保留。"
        cp -p -- "$NOTICE_FILE" "$NOTICE_BACKUP" || die "备份旧通知失败，暂存文件已保留。"
    fi
    if [ -f "$META_FILE" ]; then
        META_BACKUP=$(mktemp "${INSTALL_DIR}/.reset-password.meta.bak.XXXXXX") || die "无法备份旧 meta，暂存文件已保留。"
        cp -p -- "$META_FILE" "$META_BACKUP" || die "备份旧 meta 失败，暂存文件已保留。"
    fi

    OWN_META_INSTALLED=1
    if ! mv -f -- "$META_TMP" "$META_FILE"; then
        OWN_META_INSTALLED=0
        die "安装 meta 文件失败，暂存文件已保留。"
    fi
    META_TMP=""
    OWN_NOTICE_INSTALLED=1
    if ! mv -f -- "$NOTICE_TMP" "$NOTICE_FILE"; then
        OWN_NOTICE_INSTALLED=0
        die "安装通知文件失败，暂存文件已保留。"
    fi
    NOTICE_TMP=""

    # 恢复旧文件仅用于安装失败回滚；成功路径删除备份。
    if [ -n "$NOTICE_BACKUP" ]; then
        rm -f -- "$NOTICE_BACKUP" 2>/dev/null || true
        NOTICE_BACKUP=""
    fi
    if [ -n "$META_BACKUP" ]; then
        rm -f -- "$META_BACKUP" 2>/dev/null || true
        META_BACKUP=""
    fi
    chown "root:${SERVICE_GROUP}" "$NOTICE_FILE" 2>/dev/null || true
    chmod 0640 "$NOTICE_FILE" 2>/dev/null || true
    chown "root:${SERVICE_GROUP}" "$META_FILE" 2>/dev/null || true
    chmod 0644 "$META_FILE" 2>/dev/null || true

    # 覆盖前次通知后清除旧 consumed 标记，避免旧确认误删新通知。
    rm -f -- "$CONSUMED_FILE" 2>/dev/null || true
    rm -f -- "$STAGING_FILE" 2>/dev/null || true

    echo "================================================================"
    echo "超级管理员密码重置成功（离线）"
    echo "  数据空间: default"
    echo "  用户名:   ${ST_USERNAME}"
    echo "  临时密码: ${ST_PASSWORD}"
    echo "  请立即登录；首次登录必须修改该密码，旧令牌已全部失效。"
    echo "  通知文件: ${NOTICE_FILE}（改密成功后由清理单元自动删除）"
    echo "================================================================"
    exit 0
fi

# ── Electron 版：无 systemd 服务，由桌面用户身份执行同一默认空间 CLI ──────
TARGET_USER="${ASSISTANCE_RESET_ADMIN_USER:-${SUDO_USER:-}}"
if [ -z "$TARGET_USER" ] || [ "$TARGET_USER" = "root" ]; then
    die "Electron 版须以桌面登录用户通过 sudo 运行（或显式指定 sudo ASSISTANCE_RESET_ADMIN_USER=<用户名> assistance-reset-admin-password）。"
fi
if ! id "$TARGET_USER" >/dev/null 2>&1; then
    die "目标桌面用户不存在: ${TARGET_USER}"
fi
TARGET_HOME="$(getent passwd "$TARGET_USER" 2>/dev/null | cut -d: -f6)"
if [ -z "$TARGET_HOME" ] || [ ! -d "$TARGET_HOME" ]; then
    die "无法确定用户 ${TARGET_USER} 的主目录。"
fi
ELECTRON_DATA_ROOT="${ASSISTANCE_RESET_ADMIN_USER_DATA_DIR:-$TARGET_HOME/.local/share/bumofu}"
ELECTRON_STAGING="${ELECTRON_DATA_ROOT}/reset-password.staging"
mkdir -p "$ELECTRON_DATA_ROOT" 2>/dev/null || true
chown "$TARGET_USER:$TARGET_USER" "$ELECTRON_DATA_ROOT" 2>/dev/null || true
command -v runuser >/dev/null 2>&1 || die "系统缺少 runuser（util-linux），无法安全降权执行后端。"

if ! runuser -u "$TARGET_USER" -- env -u BUMOFU_DATA_DIR -u XDG_DATA_HOME \
    HOME="$TARGET_HOME" \
    DATABASE_URL="sqlite:///$TARGET_HOME/.bumofu/data/rural_revitalization.db" \
    CONTROL_DATABASE_URL="sqlite:///$ELECTRON_DATA_ROOT/control/control.db" \
    SPACES_DIR="$ELECTRON_DATA_ROOT/spaces" \
    RESET_PASSWORD_STAGING_FILE="$ELECTRON_STAGING" \
    "$BACKEND" --reset-admin-password "${CLI_ARGS[@]}" --notice-staging "$ELECTRON_STAGING"; then
    die "密码重置失败，原密码保持不变。"
fi
if [ ! -f "$ELECTRON_STAGING" ] || [ -L "$ELECTRON_STAGING" ]; then
    die "未找到合法的重置暂存文件。"
fi
E_USERNAME=$(sed -n 's/^username=//p' "$ELECTRON_STAGING" | head -n 1)
E_PASSWORD=$(sed -n 's/^password=//p' "$ELECTRON_STAGING" | head -n 1)
if [ -z "$E_PASSWORD" ]; then
    rm -f -- "$ELECTRON_STAGING" 2>/dev/null || true
    die "暂存文件格式异常。"
fi
rm -f -- "$ELECTRON_STAGING" 2>/dev/null || true
echo "================================================================"
echo "超级管理员密码重置成功（离线）"
echo "  用户名:   ${E_USERNAME}"
echo "  临时密码: ${E_PASSWORD}"
echo "  请立即登录；首次登录必须修改该密码，旧令牌已全部失效。"
echo "================================================================"
exit 0
