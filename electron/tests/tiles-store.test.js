/**
 * 离线瓦片可写仓回归：
 * 1. 打包态不能再把只读的 <resources>/map-tiles 当作 MAP_TILES_DIR；
 * 2. 首次运行/升级要从内置种子复制到 userData，之后同版本不再覆盖用户导入；
 * 3. 运维显式 MAP_TILES_DIR 必须完全优先，不做自动搬运。
 */

const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');

const {
  SEED_VERSION_FILE,
  resolveTilesLayout,
  syncBundledTiles,
} = require('../tiles-store');

let passed = 0;
let failed = 0;

async function test(name, fn) {
  try {
    await fn();
    console.log(`  PASS: ${name}`);
    passed++;
  } catch (err) {
    console.error(`  FAIL: ${name} — ${err.message}`);
    failed++;
  }
}

async function run() {
  console.log('Tiles Store Tests\n');

  const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'mrrms-tiles-'));
  const resourcesPath = path.join(tmpRoot, 'resources');
  const bundledDir = path.join(resourcesPath, 'map-tiles');
  const userDataPath = path.join(tmpRoot, 'userdata');
  fs.mkdirSync(path.join(bundledDir, '5', '1'), { recursive: true });
  fs.writeFileSync(path.join(bundledDir, 'MANIFEST.json'), '{"tileCount":1}\n');
  fs.writeFileSync(path.join(bundledDir, '5', '1', '2.png'), Buffer.from('bundled-tile'));

  await test('打包态：MAP_TILES_DIR 指向 userData 可写仓，安装包瓦片仅作种子', async () => {
    const layout = resolveTilesLayout({ isPackaged: true, resourcesPath, appRoot: tmpRoot, userDataPath });
    assert.strictEqual(layout.dir, path.join(userDataPath, 'map-tiles'));
    assert.strictEqual(layout.bundledDir, bundledDir);
    assert.notStrictEqual(layout.dir, bundledDir);
  });

  await test('开发态：继续使用仓库 resources/map-tiles 且不搬运种子', async () => {
    const layout = resolveTilesLayout({ isPackaged: false, resourcesPath, appRoot: tmpRoot, userDataPath });
    assert.strictEqual(layout.dir, path.join(tmpRoot, 'resources', 'map-tiles'));
    assert.strictEqual(layout.bundledDir, null);
  });

  await test('显式 MAP_TILES_DIR 原样优先且不启用自动化种子', async () => {
    const nonce = path.join(tmpRoot, 'custom-tiles');
    const layout = resolveTilesLayout({
      isPackaged: true,
      resourcesPath,
      appRoot: tmpRoot,
      userDataPath,
      envTilesDir: nonce,
    });
    assert.strictEqual(layout.dir, nonce);
    assert.strictEqual(layout.bundledDir, null);
    assert.deepStrictEqual(syncBundledTiles(layout, '1.19.18'), { copied: false, reason: 'not-packaged' });
    assert.strictEqual(fs.existsSync(nonce), false);
  });

  const layout = resolveTilesLayout({ isPackaged: true, resourcesPath, appRoot: tmpRoot, userDataPath });

  await test('首次运行：复制内置瓦片、写版本标记', async () => {
    const result = syncBundledTiles(layout, '1.19.18');
    assert.deepStrictEqual(result, { copied: true, reason: 'seeded' });
    assert.deepStrictEqual(
      fs.readFileSync(path.join(layout.dir, '5', '1', '2.png'), 'utf8'),
      'bundled-tile'
    );
    assert.strictEqual(
      fs.readFileSync(path.join(layout.dir, SEED_VERSION_FILE), 'utf8').trim(),
      '1.19.18'
    );
  });

  await test('同版本重启：不覆盖用户在同名路径上导入的新瓦片', async () => {
    fs.writeFileSync(path.join(layout.dir, '5', '1', '2.png'), 'user-imported-tile');
    const result = syncBundledTiles(layout, '1.19.18');
    assert.deepStrictEqual(result, { copied: false, reason: 'up-to-date' });
    assert.strictEqual(
      fs.readFileSync(path.join(layout.dir, '5', '1', '2.png'), 'utf8'),
      'user-imported-tile'
    );
  });

  await test('升级新版本：重新同步内置瓦片并保留用户额外导入的文件', async () => {
    fs.mkdirSync(path.join(layout.dir, '5', '9'), { recursive: true });
    fs.writeFileSync(path.join(layout.dir, '5', '9', '9.png'), 'user-only');
    const result = syncBundledTiles(layout, '1.19.19');
    assert.deepStrictEqual(result, { copied: true, reason: 'seeded' });
    assert.strictEqual(
      fs.readFileSync(path.join(layout.dir, '5', '1', '2.png'), 'utf8'),
      'bundled-tile'
    );
    assert.strictEqual(fs.readFileSync(path.join(layout.dir, '5', '9', '9.png'), 'utf8'), 'user-only');
  });

  await test('没有内置种子目录时安全跳过', async () => {
    const missing = path.join(tmpRoot, 'no-such-bundle');
    const result = syncBundledTiles({ dir: path.join(tmpRoot, 'target-missing-seed'), bundledDir: missing }, '1.19.18');
    assert.deepStrictEqual(result, { copied: false, reason: 'seed-missing' });
  });

  await test('种子与目标同目录时拒绝自复制', async () => {
    const result = syncBundledTiles({ dir: bundledDir, bundledDir }, '1.19.18');
    assert.deepStrictEqual(result, { copied: false, reason: 'same-directory' });
  });

  await test('版本号为空时不做不可判定的覆盖', async () => {
    const result = syncBundledTiles(layout, '');
    assert.deepStrictEqual(result, { copied: false, reason: 'no-version' });
  });

  console.log(`\n${passed} passed, ${failed} failed`);
  if (failed > 0) process.exit(1);
}

run().catch((err) => {
  console.error('Test runner error:', err);
  process.exit(1);
});
