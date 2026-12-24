"""v1.19.12 麒麟离线重置部署载荷契约（包装脚本/清理脚本/systemd/DEB 管道）。

CLI 行为本身由 ``test_assistance_reset_admin_password.py`` 与
``test_reset_notice_r11912.py`` 覆盖；本文件锁定部署侧安全合同：
root 包装的停启/降权/原子安装/失败回滚、清理脚本的严格匹配与固定路径、
systemd 单元的最小权限、postinst/prerm/postrm 安装与卸载、Dockerfile/
build-arm64/verify_deb_smoke 的载荷断言。
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
RESET_WRAPPER = ROOT / "deploy" / "kylin" / "scripts" / "reset-admin-password.sh"
CLEAR_SCRIPT = ROOT / "deploy" / "kylin" / "scripts" / "clear-reset-notice.sh"
POSTINST = ROOT / "deploy" / "kylin" / "DEBIAN" / "postinst"
PRERM = ROOT / "deploy" / "kylin" / "DEBIAN" / "prerm"
POSTRM = ROOT / "deploy" / "kylin" / "DEBIAN" / "postrm"
MAIN_SERVICE = ROOT / "deploy" / "kylin" / "systemd" / "assistance-management-system.service"
CLEANUP_PATH = ROOT / "deploy" / "kylin" / "systemd" / "assistance-reset-notice-cleanup.path"
CLEANUP_SERVICE = ROOT / "deploy" / "kylin" / "systemd" / "assistance-reset-notice-cleanup.service"
KYLIN_ENV = ROOT / "deploy" / "kylin" / "config" / "kylin.env"
DOCKERFILE = ROOT / "docker" / "Dockerfile.kylin-standalone"
VERIFY_SMOKE = ROOT / "scripts" / "verify_deb_smoke.sh"
BUILD_ARM64 = ROOT / ".github" / "workflows" / "build-arm64.yml"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _raw(path: Path) -> bytes:
    return path.read_bytes()


def _parse_unit(path: Path) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current = ""
    for line in _text(path).splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            current = stripped[1:-1]
            sections.setdefault(current, [])
            continue
        sections.setdefault(current, []).append(stripped)
    return sections


def _bash_for_syntax() -> str | None:
    """优先使用真实可运行的 bash（Windows 的 C:\\Windows\\System32\\bash.exe 是 WSL 桩）。"""
    candidates = [
        os.environ.get("GIT_BASH", ""),
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files\Git\usr\bin\bash.exe",
        shutil.which("bash") or "",
    ]
    for candidate in candidates:
        if not candidate or not Path(candidate).is_file():
            continue
        try:
            probe = subprocess.run(
                [candidate, "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if probe.returncode == 0:
            return candidate
    return None


def test_deploy_shell_scripts_are_lf_and_syntax_valid():
    shell_files = [RESET_WRAPPER, CLEAR_SCRIPT, POSTINST, PRERM, POSTRM]
    for path in shell_files:
        raw = _raw(path)
        assert raw.startswith(b"#!/bin/bash\n"), f"{path} 缺少 bash shebang"
        assert b"\r\n" not in raw and b"\r" not in raw, f"{path} 含 CRLF"
    bash = _bash_for_syntax()
    if bash is not None:
        for path in shell_files:
            proc = subprocess.run(
                [bash, "-n", str(path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )
            assert proc.returncode == 0, f"{path} bash -n 失败: {proc.stderr}"


def test_reset_wrapper_root_gates_service_and_privilege_drop():
    text = _text(RESET_WRAPPER)
    assert 'MODE="standalone"' in text and 'MODE="electron"' in text
    assert 'INSTALL_DIR="/opt/${APP_NAME}"' in text
    assert 'STANDALONE_ENV="${INSTALL_DIR}/config/kylin.env"' in text
    assert '[ "$(id -u)" -ne 0 ]' in text
    assert "runuser" in text and 'runuser -u "$SERVICE_USER"' in text
    assert "WAS_ACTIVE=0" in text and "systemctl is-active --quiet" in text
    assert 'systemctl stop "$SERVICE_NAME"' in text
    assert 'systemctl start "$SERVICE_NAME"' in text
    assert "trap on_exit EXIT" in text
    # CLI 参数白名单只允许 --username，不接受命令行密码
    assert "--password" not in text
    assert 'CLI_ARGS=(--username "$2")' in text
    # 降权执行时显式注入数据目录/HOME，避免 root 属主 SQLite
    assert 'HOME="$DATA_DIR"' in text
    assert 'BUMOFU_DATA_DIR="$BUMOFU_DATA_DIR"' in text
    assert 'DATABASE_URL="$DATABASE_URL"' in text
    assert 'CONTROL_DATABASE_URL="$CONTROL_DATABASE_URL"' in text
    assert 'SPACES_DIR="$SPACES_DIR"' in text
    assert 'RESET_PASSWORD_STAGING_FILE="$STAGING_FILE"' in text
    assert '"$BACKEND" --reset-admin-password "${CLI_ARGS[@]}" --notice-staging "$STAGING_FILE"' in text


def test_reset_wrapper_staging_validation_and_atomic_install():
    text = _text(RESET_WRAPPER)
    assert 'STAGING_MODE=$(stat -c \'%a\' "$STAGING_FILE"' in text
    assert 'STAGING_OWNER=$(stat -c \'%U\' "$STAGING_FILE"' in text
    assert '[ "$STAGING_MODE" != "600" ]' in text
    assert '[ "$STAGING_OWNER" != "$SERVICE_USER" ]' in text
    assert '[ -L "$STAGING_FILE" ]' in text
    # 暂存格式字段校验
    for field in ("schema", "space_id", "user_id", "username", "nonce", "issued_at", "password"):
        assert f"ST_{field.upper()}=$(get_staging_value {field})" in text
    assert '[ "$ST_SCHEMA" != "1" ]' in text
    assert '[ "$ST_SPACE_ID" != "default" ]' in text
    assert 'case "$ST_USER_ID" in' in text and "*[!0-9]*)" in text
    assert 'case "$ST_NONCE" in' in text
    # 通知与 meta 权限/属主/原子替换
    assert 'chown "root:${SERVICE_GROUP}" "$NOTICE_TMP"' in text
    assert 'chmod 0640 "$NOTICE_TMP"' in text
    assert 'chown "root:${SERVICE_GROUP}" "$META_TMP"' in text
    assert 'chmod 0644 "$META_TMP"' in text
    meta_line = (
        'printf \'{"schema":1,"space_id":"default","user_id":%s,"username":"%s",'
        '"nonce":"%s","issued_at":"%s"}\\n\''
    )
    assert meta_line in text
    assert 'mv -f -- "$META_TMP" "$META_FILE"' in text
    assert 'mv -f -- "$NOTICE_TMP" "$NOTICE_FILE"' in text
    assert 'rm -f -- "$CONSUMED_FILE" 2>/dev/null || true' in text
    assert 'rm -f -- "$STAGING_FILE" 2>/dev/null || true' in text
    # 失败回滚恢复旧通知/meta；成功才打印密码
    assert "OWN_NOTICE_INSTALLED" in text and "OWN_META_INSTALLED" in text
    assert "NOTICE_BACKUP" in text and "META_BACKUP" in text
    assert 'echo "  临时密码: ${ST_PASSWORD}"' in text
    assert "首次登录必须修改该密码" in text
    assert "exit 0" in text


def test_clear_notice_script_fixed_paths_strict_validation_and_delete_order():
    text = _text(CLEAR_SCRIPT)
    assert 'INSTALL_DIR="/opt/assistance-management-system"' in text
    assert 'DATA_DIR="/var/lib/assistance-management-system"' in text
    assert 'NOTICE_FILE="${INSTALL_DIR}/reset-password.txt"' in text
    assert 'META_FILE="${INSTALL_DIR}/reset-password.meta"' in text
    assert 'CONSUMED_FILE="${DATA_DIR}/reset-password.consumed"' in text
    # 不接受外部参数或环境路径覆盖（路径均为脚本内固定字面量）
    assert "INSTALL_DIR:-" not in text and "DATA_DIR:-" not in text
    assert "$@" not in text and "getopts" not in text
    assert '[ "$(id -u)" -ne 0 ]' in text
    # 严格 JSON（UTF-8 / 重复键 / 顶层对象）与三文件属主权限校验
    assert "def reject_duplicates(pairs):" in text and "duplicate" in text
    assert "os.lstat(path)" in text and "stat.S_ISREG(st.st_mode)" in text
    assert 'require_file(NOTICE_FILE, "通知文件", 0, service_gid, 0o640)' in text
    assert 'require_file(META_FILE, "meta 文件", 0, service_gid, 0o644)' in text
    assert 'require_file(CONSUMED_FILE, "consumed 文件", service_uid, service_gid, 0o600)' in text
    # 字段一致性与默认空间限定
    assert 'meta.get("schema") != 1' in text
    assert 'meta.get("space_id") != "default"' in text
    assert 'consumed.get("space_id") != "default"' in text
    for field in ("user_id", "username", "nonce"):
        assert f'consumed.get("{field}") != meta_{field}' in text
    assert 'consumed.get("changed_at")' in text
    # 只有全部匹配（MATCH）后才精确删除三文件；失败路径保留并退出 1
    match_tail = text.split('if [ "$VALIDATION" != "MATCH" ]; then', 1)[1]
    assert 'rm -f -- "$NOTICE_FILE"' in match_tail
    assert 'rm -f -- "$META_FILE"' in match_tail
    assert 'rm -f -- "$CONSUMED_FILE"' in match_tail
    assert "log_journal" in match_tail
    assert "exit 1" in text.split('if [ "$VALIDATION" != "MATCH" ]; then', 1)[0]
    assert "logger -t" in text


def test_systemd_units_keep_main_full_protection_and_cleanup_minimal():
    main = _parse_unit(MAIN_SERVICE)
    main_service = main["Service"]
    assert "ProtectSystem=full" in main_service
    assert "ProtectSystem=strict" not in main_service
    assert "User=assistance-management-system" in main_service
    assert "ReadWritePaths=/opt" not in " ".join(main_service)

    path_unit = _parse_unit(CLEANUP_PATH)
    assert path_unit["Path"] == [
        "PathExists=/var/lib/assistance-management-system/reset-password.consumed",
        "Unit=assistance-reset-notice-cleanup.service",
    ]
    assert "WantedBy=multi-user.target" in path_unit["Install"]

    cleanup = _parse_unit(CLEANUP_SERVICE)["Service"]
    assert "Type=oneshot" in cleanup
    assert "User=root" in cleanup
    assert (
        "ExecStart=/opt/assistance-management-system/scripts/clear-reset-notice.sh" in cleanup
    )
    assert "NoNewPrivileges=true" in cleanup
    assert "ProtectSystem=strict" in cleanup
    assert (
        "ReadWritePaths=/opt/assistance-management-system /var/lib/assistance-management-system"
        in cleanup
    )


def test_kylin_env_multi_space_and_reset_notice_paths():
    env = _text(KYLIN_ENV)
    assert "BUMOFU_DATA_DIR=/var/lib/assistance-management-system" in env
    assert "DATABASE_URL=sqlite:////var/lib/assistance-management-system/database/" in env
    assert "CONTROL_DATABASE_URL=sqlite:////var/lib/assistance-management-system/control/control.db" in env
    assert "SPACES_DIR=/var/lib/assistance-management-system/spaces" in env
    assert "PII_IMPORT_TMP_DIR=/var/lib/assistance-management-system/control/import-tmp" in env
    assert "RESET_PASSWORD_NOTICE_FILE=/opt/assistance-management-system/reset-password.txt" in env
    assert "RESET_PASSWORD_NOTICE_META=/opt/assistance-management-system/reset-password.meta" in env
    assert (
        "RESET_PASSWORD_CONSUMED_MARKER=/var/lib/assistance-management-system/reset-password.consumed"
        in env
    )
    assert (
        "RESET_PASSWORD_STAGING_FILE=/var/lib/assistance-management-system/reset-password.staging"
        in env
    )


def test_postinst_prerm_postrm_install_and_remove_payload():
    postinst = _text(POSTINST)
    assert 'chmod 755 "${INSTALL_DIR}/scripts/reset-admin-password.sh"' in postinst
    assert 'chmod 755 "${INSTALL_DIR}/scripts/clear-reset-notice.sh"' in postinst
    assert (
        'cp "${INSTALL_DIR}/systemd/assistance-reset-notice-cleanup.path" '
        "/etc/systemd/system/assistance-reset-notice-cleanup.path"
    ) in postinst
    assert (
        'cp "${INSTALL_DIR}/systemd/assistance-reset-notice-cleanup.service" '
        "/etc/systemd/system/assistance-reset-notice-cleanup.service"
    ) in postinst
    assert "systemctl enable --now assistance-reset-notice-cleanup.path" in postinst
    assert (
        'ln -sfn "${INSTALL_DIR}/scripts/reset-admin-password.sh" '
        "/usr/bin/assistance-reset-admin-password"
    ) in postinst
    # 过期提示修正：不再让用户从 journalctl 找密码
    assert "grep 密码" not in postinst
    assert "sudo assistance-reset-admin-password" in postinst
    assert "首次登录会强制修改密码" in postinst
    assert "重置通知清理单元已安装并启用" in postinst

    prerm = _text(PRERM)
    assert "systemctl disable --now assistance-reset-notice-cleanup.path" in prerm
    assert "systemctl stop assistance-reset-notice-cleanup.service" in prerm

    postrm = _text(POSTRM)
    assert "systemctl disable --now assistance-reset-notice-cleanup.path" in postrm
    assert "systemctl stop assistance-reset-notice-cleanup.service" in postrm
    assert "/etc/systemd/system/assistance-reset-notice-cleanup.path" in postrm
    assert "/etc/systemd/system/assistance-reset-notice-cleanup.service" in postrm
    assert "rm -f /usr/bin/assistance-reset-admin-password" in postrm


def test_dockerfile_build_workflow_and_smoke_check_new_payload():
    dockerfile = _text(DOCKERFILE)
    for fragment in (
        "COPY deploy/kylin/config/kylin.env ./opt/assistance-management-system/config/",
        "COPY deploy/kylin/scripts/reset-admin-password.sh ./opt/assistance-management-system/scripts/",
        "COPY deploy/kylin/scripts/clear-reset-notice.sh ./opt/assistance-management-system/scripts/",
        "COPY deploy/kylin/systemd/assistance-reset-notice-cleanup.path ./opt/assistance-management-system/systemd/",
        "COPY deploy/kylin/systemd/assistance-reset-notice-cleanup.service ./opt/assistance-management-system/systemd/",
        "ln -snf /opt/assistance-management-system/scripts/reset-admin-password.sh "
        "usr/bin/assistance-reset-admin-password",
        "test -L usr/bin/assistance-reset-admin-password",
        "clear-reset-notice.sh",
        "assistance-reset-notice-cleanup.path",
        "assistance-reset-notice-cleanup.service",
    ):
        assert fragment in dockerfile, f"Dockerfile 缺少: {fragment}"
    # 保留 ARM64 构建的 tail 截断策略（防止日志洪泛）
    assert "| tail -" in dockerfile

    smoke = _text(VERIFY_SMOKE)
    for fragment in (
        "assistance-reset-admin-password",
        "clear-reset-notice.sh",
        "assistance-reset-notice-cleanup.path",
        "assistance-reset-notice-cleanup.service",
        "ProtectSystem=full",
        "CONTROL_DATABASE_URL",
        "RESET_PASSWORD_STAGING_FILE",
    ):
        assert fragment in smoke, f"verify_deb_smoke 缺少: {fragment}"

    workflow = _text(BUILD_ARM64)
    for fragment in (
        "deploy/kylin/scripts/reset-admin-password.sh",
        "scripts/reset-admin-password.sh",
        "usr/bin/assistance-reset-admin-password",
        "bash -n",
    ):
        assert fragment in workflow, f"build-arm64 缺少: {fragment}"
    # 独立 DEB 发布物必须包含离线重置入口
    assert "dist/deb/output/assistance-reset-admin-password" in workflow
    assert "assistance-reset-admin-password" in workflow.split("--require-assets", 1)[1]
