"""麒麟 DEB 地图瓦片可写仓回归（v1.19.18）。

根因：DEB 把预置瓦片装在 root:root 的 /opt/.../resources/map-tiles，
旧部署让 MAP_TILES_DIR 直接指向该只读目录（或未设置，后端回退到同一路径）。
桌面用户/服务用户导入瓦片时 ``_write_tile`` 抛 PermissionError，被接口映射为
500“瓦片包写入失败，请检查瓦片目录写入权限或磁盘空间”。

修复契约：
    - kylin.env 把 MAP_TILES_DIR 指向 /var/lib/.../map-tiles；
    - postinst 从安装包种子初始化可写仓（权限赋给服务用户）；
    - start-kylin.sh 的直启回退也把 MAP_TILES_DIR 指向可写 $DATA_DIR；
    - 同步辅助脚本的幂等/升级/保留用户瓦片语义与 Electron 版本一致。
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
KYLIN_ENV = ROOT / "deploy" / "kylin" / "config" / "kylin.env"
POSTINST = ROOT / "deploy" / "kylin" / "DEBIAN" / "postinst"
START_SCRIPT = ROOT / "deploy" / "kylin" / "scripts" / "start-kylin.sh"
SYNC_SCRIPT = ROOT / "deploy" / "kylin" / "scripts" / "sync-map-tiles.sh"
DOCKERFILE = ROOT / "docker" / "Dockerfile.kylin-standalone"


def _bash() -> str | None:
    """返回可真实执行的 bash（Windows system32 的 bash.exe 可能是失效 WSL 桩）。"""
    candidates = [
        os.environ.get("GIT_BASH", ""),
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files\Git\usr\bin\bash.exe",
        shutil.which("bash") or "",
    ]
    for candidate in candidates:
        if not candidate or not Path(candidate).is_file():
            continue
        probe = subprocess.run(
            [candidate, "--version"], capture_output=True, timeout=10, check=False
        )
        if probe.returncode == 0:
            return candidate
    return None


def test_kylin_env_map_tiles_dir_is_writable_data_dir():
    src = KYLIN_ENV.read_text(encoding="utf-8")
    assert "MAP_TILES_DIR=/var/lib/assistance-management-system/map-tiles" in src
    assert "MAP_TILES_DIR=/opt/" not in src
    assert "MAP_TILES_DIR=${INSTALL_DIR}" not in src


def test_postinst_copies_tiles_to_data_dir_before_chown():
    src = POSTINST.read_text(encoding="utf-8")
    assert 'TILE_SRC="${INSTALL_DIR}/backend/_internal/resources/map-tiles"' in src
    assert 'TILE_DIR="${DATA_DIR}/map-tiles"' in src
    assert 'sync-map-tiles.sh" \\\n            "${TILE_SRC}" "${TILE_DIR}" "${TILE_SEED_VERSION}"' in src
    assert src.index("sync-map-tiles.sh") < src.index('chown -R ${APP_NAME}:${APP_NAME} "${DATA_DIR}"')
    # 包内包含并赋权新脚本；否则 postinst 调不到同步器。
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    assert "COPY deploy/kylin/scripts/sync-map-tiles.sh ./opt/assistance-management-system/scripts/" in dockerfile
    chmod_block = dockerfile.split("chmod 755 DEBIAN/postinst", 1)[1]
    assert "opt/assistance-management-system/scripts/sync-map-tiles.sh" in chmod_block.split("|| true", 1)[0]


def test_start_kylin_direct_fallback_exports_writable_tiles_and_seeds():
    src = START_SCRIPT.read_text(encoding="utf-8")
    direct = src[src.index("_direct_start()") : src.index("# ── 1. 启动 systemd 服务")]
    assert 'local DATA_DIR=/var/lib/assistance-management-system' in direct
    assert 'export MAP_TILES_DIR="$DATA_DIR/map-tiles"' in direct
    assert direct.index('export MAP_TILES_DIR="$DATA_DIR/map-tiles"') > direct.index("local DATA_DIR=")
    assert direct.index('export MAP_TILES_DIR="$DATA_DIR/map-tiles"') < direct.index('exec "$BACKEND"')
    assert 'local TILE_SEED="/opt/assistance-management-system/backend/_internal/resources/map-tiles"' in direct
    assert 'sync-map-tiles.sh' in direct
    assert '[ ! -f "$MAP_TILES_DIR/MANIFEST.json" ]' in direct
    assert 'export MAP_TILES_DIR="/opt/' not in src


def test_map_tile_sync_helper_scripts_are_lf_and_syntax_valid():
    for path in (POSTINST, START_SCRIPT, SYNC_SCRIPT):
        raw = path.read_bytes()
        assert raw.startswith(b"#!/bin/bash\n")
        assert b"\r\n" not in raw and b"\r" not in raw
    bash = _bash()
    if bash is not None:
        for path in (POSTINST, START_SCRIPT, SYNC_SCRIPT):
            proc = subprocess.run(
                [bash, "-n", str(path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )
            assert proc.returncode == 0, proc.stderr


def test_sync_helper_first_seed_same_version_and_upgrade(tmp_path):
    bash = _bash()
    assert bash is not None
    seed = tmp_path / "seed"
    target = tmp_path / "user" / "map-tiles"
    (seed / "5" / "1").mkdir(parents=True)
    (seed / "MANIFEST.json").write_text("manifest", encoding="utf-8")
    (seed / "5" / "1" / "2.png").write_text("builtin-v1", encoding="utf-8")
    (target / "5" / "9").mkdir(parents=True)
    (target / "5" / "9" / "9.png").write_text("user-only", encoding="utf-8")

    first = subprocess.run([bash, str(SYNC_SCRIPT), str(seed), str(target), "1.19.18"], check=False)
    assert first.returncode == 0
    assert (target / "5" / "1" / "2.png").read_text(encoding="utf-8") == "builtin-v1"
    assert (target / "5" / "9" / "9.png").read_text(encoding="utf-8") == "user-only"
    assert (target / ".bundled-tiles-version").read_text(encoding="utf-8").strip() == "1.19.18"
    assert (seed / "5" / "1" / "2.png").read_text(encoding="utf-8") == "builtin-v1"

    # 同版本重启：不得覆盖用户后来导入的同坐标瓦片。
    (target / "5" / "1" / "2.png").write_text("user-override", encoding="utf-8")
    again = subprocess.run([bash, str(SYNC_SCRIPT), str(seed), str(target), "1.19.18"], check=False)
    assert again.returncode == 0
    assert (target / "5" / "1" / "2.png").read_text(encoding="utf-8") == "user-override"

    # 新版本：覆盖同名内置文件、保留用户额外文件。
    (seed / "5" / "1" / "2.png").write_text("builtin-v2", encoding="utf-8")
    upgraded = subprocess.run([bash, str(SYNC_SCRIPT), str(seed), str(target), "1.19.19"], check=False)
    assert upgraded.returncode == 0
    assert (target / "5" / "1" / "2.png").read_text(encoding="utf-8") == "builtin-v2"
    assert (target / "5" / "9" / "9.png").read_text(encoding="utf-8") == "user-only"


def test_sync_helper_versionless_only_seeds_missing_manifest(tmp_path):
    bash = _bash()
    assert bash is not None
    seed = tmp_path / "seed"
    target = tmp_path / "target"
    (seed / "5" / "1").mkdir(parents=True)
    (seed / "MANIFEST.json").write_text("manifest", encoding="utf-8")
    (seed / "5" / "1" / "2.png").write_text("builtin", encoding="utf-8")

    first = subprocess.run([bash, str(SYNC_SCRIPT), str(seed), str(target)], check=False)
    assert first.returncode == 0
    assert (target / "5" / "1" / "2.png").read_text(encoding="utf-8") == "builtin"

    (target / "5" / "1" / "2.png").write_text("user-override", encoding="utf-8")
    again = subprocess.run([bash, str(SYNC_SCRIPT), str(seed), str(target)], check=False)
    assert again.returncode == 0
    assert (target / "5" / "1" / "2.png").read_text(encoding="utf-8") == "user-override"


def test_sync_helper_rejects_missing_arguments_and_noop_without_seed(tmp_path):
    bash = _bash()
    assert bash is not None
    missing_args = subprocess.run([bash, str(SYNC_SCRIPT)], check=False)
    assert missing_args.returncode == 2
    target = tmp_path / "target"
    no_seed = subprocess.run(
        [bash, str(SYNC_SCRIPT), str(tmp_path / "no-seed"), str(target), "1.19.18"], check=False
    )
    assert no_seed.returncode == 0
    assert not target.exists()
