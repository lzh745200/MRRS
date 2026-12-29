'use strict';

/**
 * 离线瓦片仓路径与一次性种子同步（打包态必需，纯 Node 可单测）。
 *
 * Kylin DEB / 其它只读安装目录的根因：
 *   - 安装包把预置瓦片放进只读安装目录（如 /opt/.../resources/map-tiles）；
 *   - 旧实现把这个目录直接作为 MAP_TILES_DIR，导入接口向其中写 z/x/y.png；
 *   - 普通用户没有写权限，PermissionError 被接口映射为 500。
 *
 * 新布局：打包态把 MAP_TILES_DIR 指向 userData/map-tiles（普通用户可写），
 * 安装包内的瓦片目录只作种子。首次运行或升级时把种子同步到用户目录：
 *   - 同版本只同步一次（.bundled-tiles-version 标记），之后用户导入的瓦片
 *     即使同名也不会被下次启动覆盖；
 *   - 新版本首次运行重新同步，保持旧运行时"升级包内预置瓦片可覆盖同名内置
 *     文件"的语义，同时保留用户额外导入的文件（cpSync 不删除目标中的其它文件）。
 *   - 运维显式设置 MAP_TILES_DIR 时完全尊重其选择，不做任何自动复制。
 */

const fs = require('fs');
const path = require('path');

const TILES_DIR_NAME = 'map-tiles';
const SEED_VERSION_FILE = '.bundled-tiles-version';

/**
 * 解析瓦片仓运行目录与（打包态的）内置种子目录。
 *
 * @param {object} opts
 * @param {boolean} opts.isPackaged Electron app.isPackaged
 * @param {string} opts.resourcesPath process.resourcesPath（打包资源根）
 * @param {string} opts.appRoot Electron 应用根（开发态 __dirname/..）
 * @param {string} opts.userDataPath Electron getUserDataPath()
 * @param {string|undefined} opts.envTilesDir 显式 MAP_TILES_DIR 覆盖
 * @returns {{dir:string, bundledDir:string|null}}
 */
function resolveTilesLayout(opts) {
  const options = opts || {};
  if (options.envTilesDir) {
    return { dir: options.envTilesDir, bundledDir: null };
  }
  if (options.isPackaged) {
    return {
      dir: path.join(options.userDataPath, TILES_DIR_NAME),
      bundledDir: path.join(options.resourcesPath, TILES_DIR_NAME),
    };
  }
  return {
    dir: path.join(options.appRoot, 'resources', TILES_DIR_NAME),
    bundledDir: null,
  };
}

function _samePath(a, b) {
  const left = path.resolve(a);
  const right = path.resolve(b);
  return process.platform === 'win32' ? left.toLowerCase() === right.toLowerCase() : left === right;
}

/**
 * 将打包内置瓦片同步到可写用户瓦片仓（幂等；仅打包态）。
 *
 * @param {{dir:string, bundledDir:string|null}} layout resolveTilesLayout 返回值
 * @param {string} version 当前应用版本（决定何时重新同步）
 * @returns {{copied:boolean, reason:string}}
 */
function syncBundledTiles(layout, version) {
  if (!layout || !layout.bundledDir) return { copied: false, reason: 'not-packaged' };
  if (!version) return { copied: false, reason: 'no-version' };
  if (_samePath(layout.bundledDir, layout.dir)) return { copied: false, reason: 'same-directory' };
  if (!fs.existsSync(layout.bundledDir)) return { copied: false, reason: 'seed-missing' };

  const marker = path.join(layout.dir, SEED_VERSION_FILE);
  try {
    if (fs.readFileSync(marker, 'utf8').trim() === version) {
      return { copied: false, reason: 'up-to-date' };
    }
  } catch (_) {
    // 首次运行或损坏的标记都按"需要从内置种子同步"处理。
  }

  fs.mkdirSync(layout.dir, { recursive: true });
  fs.cpSync(layout.bundledDir, layout.dir, { recursive: true, force: true });
  fs.writeFileSync(marker, `${version}\n`, 'utf8');
  return { copied: true, reason: 'seeded' };
}

module.exports = {
  TILES_DIR_NAME,
  SEED_VERSION_FILE,
  resolveTilesLayout,
  syncBundledTiles,
};
