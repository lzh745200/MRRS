#!/bin/bash
# 离线地图瓦片种子同步（Electron tiles-store.js 的 shell 等价语义）。
# 用法: sync-map-tiles.sh <seed-dir> <target-dir> [version]
# - 显式 version：同版本跳过；新版本覆盖同名内置文件并保留用户额外导入；
# - 无 version（start-kylin.sh 降级直启）：仅当目标尚无 MANIFEST.json 时初始化。
set -u

SEED_DIR="${1:-}"
TARGET_DIR="${2:-}"
VERSION="${3:-}"

if [ -z "${SEED_DIR}" ] || [ -z "${TARGET_DIR}" ]; then
    echo "用法: sync-map-tiles.sh <seed-dir> <target-dir> [version]" >&2
    exit 2
fi
if [ ! -d "${SEED_DIR}" ]; then
    exit 0
fi

MARKER="${TARGET_DIR}/.bundled-tiles-version"
if [ -n "${VERSION}" ] && [ "$(cat "${MARKER}" 2>/dev/null || true)" = "${VERSION}" ]; then
    exit 0
fi
if [ -z "${VERSION}" ] && [ -f "${TARGET_DIR}/MANIFEST.json" ]; then
    exit 0
fi

mkdir -p "${TARGET_DIR}" || exit 1
cp -a "${SEED_DIR}/." "${TARGET_DIR}/" || exit 1
if [ -n "${VERSION}" ]; then
    printf '%s\n' "${VERSION}" > "${MARKER}" || exit 1
fi
exit 0
