'use strict';

const { app, BrowserWindow, dialog, Menu, Tray, shell, ipcMain, safeStorage, session } = require('electron');
const path = require('path');
const { spawn } = require('child_process');
const crypto = require('crypto');
const http = require('http');
const fs = require('fs');
// M50/M49：路径白名单与分块读取收口到可独立测试的模块（主进程与 worker 共用）
const { isPathAllowed } = require('./path-guard');
const { readFileChunk } = require('./file-chunk');
const { resolveTilesLayout, syncBundledTiles } = require('./tiles-store');

// ─── 全局变量 ───
let mainWindow = null;
let backendProcess = null;
let tray = null;
let isQuitting = false;
let backendRestartCount = 0;
let backendRestartTimer = null; // 后端自动重启定时器句柄（退出时清理）
let rendererCrashedOnce = false; // 渲染进程崩溃自动恢复防循环标志
let recoveryLastReason = '';     // 修复引导页触发原因（backend-crash / load-failed）
const MAX_BACKEND_RESTARTS = 3;
// M51（2026-10-14）：重启配额只在后端**稳定存活**满该时长后才重置。原实现在
// waitForBackend() 返回（"就绪"）后立即 backendRestartCount = 0 —— 只要后端能
// 起来一次就重新获得 3 次配额，崩溃-重启循环永不收敛（每 2s 一轮，MAX 形同虚设）。
const BACKEND_STABLE_RESET_MS = 60 * 1000;
let backendStableTimer = null;   // 稳定存活计时器（后端退出/应用退出时清理）
const INTERNAL_BACKUP_KEY = crypto.randomBytes(16).toString('hex');
const INTERNAL_SHUTDOWN_KEY = crypto.randomBytes(16).toString('hex');

const DEFAULT_BACKEND_PORT = 8000;
const MAX_PORT_ATTEMPTS = 11;
let backendPort = DEFAULT_BACKEND_PORT;
const APP_TITLE = '帮扶管理系统';
const BACKEND_READY_TIMEOUT = 300000; // 5分钟——PyInstaller打包exe首次启动需提取文件+杀软扫描+初始化数据库（实测可超3分钟）
const MAX_URL_LOAD_RETRIES = 5;     // 页面加载失败最大重试次数
const URL_LOAD_RETRY_DELAY = 3000;  // 页面加载重试间隔（毫秒，健康检查等待将覆盖此延时）
// 自动备份**轮询**间隔：真正"是否该备份"由后端按 backup_interval_days 判定，
// 主进程只按此频率询问（此前是固定 24h 直接落盘，绕过后端 backup_interval_days
// 策略并使后端 02:00 调度被 last_backup_time 刷新饿死 —— 两套事实源）。
const AUTO_BACKUP_POLL_INTERVAL = 30 * 60 * 1000;
const WINDOW_STATE_FILE = path.join(getUserDataPath(), 'window-state.json');
const SECRETS_FILE = path.join(getUserDataPath(), 'secrets.json');
const CRASH_LOG_FILE = path.join(getUserDataPath(), 'crash.log');

// W18-B：密钥文件"读不出来"时的隔离备份路径。非 null 表示本次启动检测到
// 密钥文件不可用（换机/DPAPI 失效/文件损坏），已另存原始字节并重新生成密钥。
let secretsQuarantinePath = null;

// F3（架构评估 2026-09-12）：版本单一来源 —— app.getVersion() 读取打包
// 元数据（electron-builder 由根 package.json version 注入），开发态回读
// package.json。不再维护硬编码 fallback 字面量，避免与 PROJECT_VERSION 双源漂移。
const appVersion = (() => {
  try { return app.getVersion(); } catch (_) {}
  try {
    const pkgPath = app.isPackaged
      ? path.join(process.resourcesPath, '..', 'package.json')
      : path.join(__dirname, '..', 'package.json');
    const version = JSON.parse(fs.readFileSync(pkgPath, 'utf-8')).version;
    if (version) return version;
  } catch (e) {
    console.warn('[App] 版本号读取失败（PROJECT_VERSION 将缺省）:', e.message);
  }
  console.warn('[App] 版本号不可用，请检查 package.json version 字段');
  return '';
})();

// ─── 路径解析 ───
function getUserDataPath() {
  if (process.env.ELECTRON_USER_DATA_PATH) return process.env.ELECTRON_USER_DATA_PATH;
  if (!app.isPackaged) return path.join(__dirname, '..', 'data');
  return app.getPath('userData');
}

// ─── 允许访问的根目录（单一事实源）───
// 应用数据目录（真实 userData）/ 应用安装目录 / 系统临时目录。
// 主进程 IPC 校验与 worker 注入（workerData.allowedRoots）共用同一份取值，
// 避免两处各拼一套导致"校验通过但 worker 拒绝"（M50 根因）。
function appAllowedRoots() {
  const os = require('os');
  return [getUserDataPath(), app.getAppPath(), os.tmpdir()]
    .filter(Boolean)
    .map((r) => path.resolve(r));
}

function getBackendExePath() {
  const isWin = process.platform === 'win32';
  const exeName = isWin ? 'assistance-backend.exe' : 'assistance-backend';
  // PyInstaller onedir（ADR-0006）：目录布局 <backend>/assistance-backend(.exe) + _internal/
  const onedirPath = app.isPackaged
    ? path.join(process.resourcesPath, 'backend', 'assistance-backend', exeName)
    : path.join(__dirname, '..', 'backend', 'dist', 'assistance-backend', exeName);
  if (fs.existsSync(onedirPath)) return onedirPath;
  // 兼容回退：onefile 旧布局（开发期手工构建的单文件产物仍可直接使用）
  const legacyPath = app.isPackaged
    ? path.join(process.resourcesPath, 'backend', exeName)
    : path.join(__dirname, '..', 'backend', 'dist', exeName);
  return legacyPath;
}

function getFrontendPath() {
  if (app.isPackaged) return path.join(process.resourcesPath, 'frontend');
  return path.join(__dirname, '..', 'frontend', 'dist');
}

/**
 * 离线瓦片仓布局（F 区：安装包预置瓦片 + 离线导入）。
 *
 * 打包态写入 Electron userData/map-tiles（普通用户可写），<resources>/map-tiles
 * 只作为内置种子；否则在 /opt/... 或 Program Files 的只读安装目录里导入会 500。
 * 运维显式 MAP_TILES_DIR 时完全尊重其选择（不自动种子）；开发态继续使用
 * 仓库根 resources/map-tiles。具体同步语义见 tiles-store.js。
 */
function getTilesLayout() {
  return resolveTilesLayout({
    isPackaged: app.isPackaged,
    resourcesPath: process.resourcesPath,
    appRoot: path.join(__dirname, '..'),
    userDataPath: getUserDataPath(),
    envTilesDir: process.env.MAP_TILES_DIR,
  });
}

function getIconPath() {
  // 2026-11-21：安装后窗口/托盘标识白纸的兜底链。优先 extraResources 的 icon.png，
  // 缺失时用 app-circle.ico，最后回退仓库图标；不要让 BrowserWindow 拿到 undefined。
  const candidates = app.isPackaged
    ? [
        path.join(process.resourcesPath, 'icon.png'),
        path.join(process.resourcesPath, 'app-circle.ico'),
      ]
    : [path.join(__dirname, '..', 'resources', 'icons', 'app-circle-256.png')];
  for (const candidate of candidates) {
    try { if (fs.existsSync(candidate)) return candidate; } catch (_) {}
  }
  return candidates[0];
}

// Windows 任务栏分组/通知标识：固定 AppUserModelID，避免快捷方式与进程分到不同图标组。
if (process.platform === 'win32') {
  try { app.setAppUserModelId('com.bumofu.mrrs'); } catch (_) {}
}

// ─── 密钥持久化 ───
/**
 * 把不可用的密钥文件原样另存一份（**绝不丢弃**），供事后恢复。
 *
 * 为什么必须做：secrets.json 里的 ENCRYPTION_KEY 是库里 PII 密文（身份证号/
 * 电话，见 ADR-0005）的唯一解钥。旧实现遇到"文件存在但读不出来"（换机后
 * DPAPI 解不开、文件被改坏、JSON 截断）会直接生成新密钥并覆盖 —— 旧密钥
 * 就此永久消失，历史密文再也解不开，且用户毫无感知。
 *
 * 优先 copy（保留原文件，后续写入仍走原路径）；copy 失败再尝试 rename。
 */
function _quarantineSecretsFile(reason) {
  const stamp = new Date().toISOString().replace(/[:.]/g, '-');
  const bak = `${SECRETS_FILE}.${reason}-${stamp}.bak`;
  try {
    fs.copyFileSync(SECRETS_FILE, bak);
    secretsQuarantinePath = bak;
    return bak;
  } catch (_) { /* 落到 rename */ }
  try {
    fs.renameSync(SECRETS_FILE, bak);
    secretsQuarantinePath = bak;
    return bak;
  } catch (e) {
    console.error('[Secrets] 密钥文件备份失败，原文件将被覆盖:', e.message);
    return null;
  }
}

function getOrCreateSecrets() {
  const canEncrypt = safeStorage.isEncryptionAvailable();
  // 文件存在但不可用的原因；非 null 时写新密钥前必须先隔离备份
  let unusableReason = null;
  try {
    if (fs.existsSync(SECRETS_FILE)) {
      const raw = fs.readFileSync(SECRETS_FILE);
      let data;
      if (canEncrypt) {
        try {
          const decrypted = safeStorage.decryptString(raw);
          data = JSON.parse(decrypted);
        } catch (_) {
          try {
            data = JSON.parse(raw.toString('utf-8'));
            _writeSecrets(data, true);
          } catch (__) { data = {}; unusableReason = 'unreadable'; }
        }
      } else {
        try {
          data = JSON.parse(raw.toString('utf-8'));
        } catch (__) { data = {}; unusableReason = 'unreadable'; }
      }
      if (data.SECRET_KEY && data.CSRF_SECRET_KEY) {
        // 确保旧版本密钥文件也有 ENCRYPTION_KEY
        if (!data.ENCRYPTION_KEY) {
          data.ENCRYPTION_KEY = crypto.randomBytes(32).toString('base64');
          _writeSecrets(data, canEncrypt);
        }
        return data;
      }
      // 能解析但缺关键项（如只剩 ENCRYPTION_KEY）：同样不能覆盖
      if (!unusableReason) unusableReason = 'incomplete';
    }
  } catch (e) {
    console.warn('[Secrets] 读取失败:', e.message);
    unusableReason = 'read-error';
  }
  if (unusableReason) {
    const bak = _quarantineSecretsFile(unusableReason);
    console.error(
      `[Secrets] 密钥文件不可用（${unusableReason}），已重新生成密钥。` +
      (bak ? `原始文件已另存: ${bak}` : '原始文件备份失败，旧密钥可能已丢失。')
    );
  }
  const secrets = {
    SECRET_KEY: crypto.randomBytes(32).toString('hex'),
    CSRF_SECRET_KEY: crypto.randomBytes(32).toString('hex'),
    ENCRYPTION_KEY: crypto.randomBytes(32).toString('base64'),
  };
  _writeSecrets(secrets, canEncrypt);
  return secrets;
}

/** 本次启动是否发生过密钥重建（供启动提示/诊断使用）。 */
function getSecretsQuarantineInfo() {
  return secretsQuarantinePath;
}

function _writeSecrets(secrets, encrypt) {
  try {
    if (encrypt) {
      const encrypted = safeStorage.encryptString(JSON.stringify(secrets));
      fs.writeFileSync(SECRETS_FILE, encrypted);
    } else {
      // Linux 无 keyring 场景的明文回落（W6-T11）：收紧为仅属主可读写，
      // 风险说明见 docs/04-部署文档/02-Linux部署/麒麟V10离线部署完整方案.md
      fs.writeFileSync(SECRETS_FILE, JSON.stringify(secrets), 'utf-8');
      try { fs.chmodSync(SECRETS_FILE, 0o600); } catch (_) { /* Windows 无 POSIX 权限，忽略 */ }
      console.warn('[Secrets] safeStorage 不可用，密钥明文写入（已收紧权限 0600）:', SECRETS_FILE);
    }
  } catch (e) { console.error('[Secrets] 写入失败:', e.message); }
}

// ─── 认证凭据安全存储（Electron safeStorage）───
// 仅存 refresh token / 持久 token / user 的 JSON 值；access token 仍只放渲染进程
// 内存/sessionStorage。文件内每个值单独加密，避免整包 JSON 明文落盘。
function _authVaultFile() {
  return path.join(app.getPath('userData'), 'auth-secure.json');
}

let _authVaultCache = null;

function _readAuthVault() {
  if (_authVaultCache) return _authVaultCache;
  if (!safeStorage.isEncryptionAvailable()) {
    _authVaultCache = {};
    return _authVaultCache;
  }
  try {
    const raw = fs.readFileSync(_authVaultFile(), 'utf-8');
    const stored = JSON.parse(raw);
    const out = {};
    for (const [key, encoded] of Object.entries(stored || {})) {
      try {
        out[key] = safeStorage.decryptString(Buffer.from(String(encoded), 'base64'));
      } catch (_) {
        // 单条损坏只丢弃该条，避免整份会话被一个坏值拖死。
      }
    }
    _authVaultCache = out;
  } catch (_) {
    _authVaultCache = {};
  }
  return _authVaultCache;
}

function _writeAuthVault() {
  if (!safeStorage.isEncryptionAvailable()) return false;
  try {
    const stored = {};
    for (const [key, value] of Object.entries(_authVaultCache || {})) {
      stored[key] = safeStorage.encryptString(String(value)).toString('base64');
    }
    fs.writeFileSync(_authVaultFile(), JSON.stringify(stored), { mode: 0o600 });
    try { fs.chmodSync(_authVaultFile(), 0o600); } catch (_) { /* Windows 无 POSIX 权限 */ }
    return true;
  } catch (e) {
    console.warn('[AuthVault] 写入失败:', e.message);
    return false;
  }
}

function _authVaultGet(key) {
  return _readAuthVault()[String(key)] ?? null;
}

function _authVaultSet(key, value) {
  if (!safeStorage.isEncryptionAvailable()) return false;
  _readAuthVault();
  _authVaultCache[String(key)] = String(value);
  return _writeAuthVault();
}

function _authVaultRemove(key) {
  _readAuthVault();
  delete _authVaultCache[String(key)];
  return _writeAuthVault();
}

function getDatabasePath() {
  let dbDir;
  if (process.platform === 'linux') {
    const homeDir = process.env.HOME || '/root';
    dbDir = path.join(homeDir, '.bumofu', 'data');
  } else {
    dbDir = path.join(getUserDataPath(), 'database');
  }
  if (!fs.existsSync(dbDir)) fs.mkdirSync(dbDir, { recursive: true });
  const dbPath = path.join(dbDir, 'rural_revitalization.db');
  // 不再有"预置数据库"复制分支：仓库内没有 resources/database/（该目录不存在、
  // 也没有任何构建流程产出它），原分支恒为 existsSync=false 的死代码。
  // 数据库由 backend 首次启动时自建（见 backend start.py 的 init_db）。
  return dbPath;
}

// ─── 后端重启配额（M51）───
// 后端"就绪"不等于"稳定"：只有连续存活 BACKEND_STABLE_RESET_MS 才把重启计数清零，
// 否则崩溃循环里的每次短暂就绪都会重新发放 3 次配额。
function scheduleBackendRestartCountReset() {
  if (backendStableTimer) clearTimeout(backendStableTimer);
  backendStableTimer = setTimeout(() => {
    backendStableTimer = null;
    if (backendRestartCount > 0) {
      console.log(`[Backend] 后端稳定存活 ${BACKEND_STABLE_RESET_MS / 1000}s，重置重启计数（原 ${backendRestartCount}）`);
      writeDiagnosticLog(`后端稳定存活 ${BACKEND_STABLE_RESET_MS / 1000}s，重置重启计数（原 ${backendRestartCount}）`);
    }
    backendRestartCount = 0;
  }, BACKEND_STABLE_RESET_MS);
  // 不因该计时器阻止进程退出
  if (typeof backendStableTimer.unref === 'function') backendStableTimer.unref();
}

function cancelBackendRestartCountReset() {
  if (backendStableTimer) { clearTimeout(backendStableTimer); backendStableTimer = null; }
}

// ─── 日志写入 ───
function writeDiagnosticLog(message) {
  try {
    const timestamp = new Date().toISOString();
    fs.appendFileSync(CRASH_LOG_FILE, `[${timestamp}] ${message}\n`);
  } catch (_) {}
}

// ─── 端口检测 ───
function checkPortInUse(port) {
  return new Promise((resolve) => {
    const net = require('net');
    const server = net.createServer();
    server.once('error', (err) => { resolve(err.code === 'EADDRINUSE'); });
    server.once('listening', () => { server.close(); resolve(false); });
    server.listen(port, '127.0.0.1');
  });
}

async function findAvailablePort(startPort, maxAttempts) {
  // 不再强杀端口占用进程（可能误杀同机第三方服务），直接顺移探测备用端口
  for (let i = 0; i < maxAttempts; i++) {
    const port = startPort + i;
    const inUse = await checkPortInUse(port);
    if (!inUse) return port;
    if (i === 0) {
      console.warn(`[Port] 默认端口 ${port} 被占用，尝试备用端口...`);
      writeDiagnosticLog(`默认端口 ${port} 被占用，尝试备用端口`);
    }
  }
  return null;
}

function analyzeStartupError(stderrCapture) {
  const logs = stderrCapture.join('\n').toLowerCase();
  if (logs.includes('vcruntime') || logs.includes('msvcp')) return '缺少 VC++ 运行时库。';
  if (logs.includes('address already in use') || logs.includes('eaddrinuse')) return '端口被占用。';
  if (logs.includes('database') || logs.includes('sqlite')) return '数据库错误。';
  if (logs.includes('permission denied') || logs.includes('eacces')) return '权限不足。';
  if (logs.includes('importerror') || logs.includes('modulenotfounderror')) return 'Python 依赖缺失。';
  if (logs.includes('timeout') || stderrCapture.length === 0) return '启动超时。';
  return '未知错误，请查看日志。';
}

// ─── 后端启动 ───
// isFirstStart: 首次启动时探测端口；后续重启复用已确定的端口，
// 避免端口变化导致前端页面（已加载在旧端口）API 请求失败。
async function startBackend(stderrCapture = null, isFirstStart = false) {
  // 防止重复启动：如果已有后端进程在运行，先终止
  if (backendProcess && !backendProcess.killed) {
    console.log('[Backend] 后端进程已在运行，跳过重复启动');
    return backendProcess;
  }
  const exePath = getBackendExePath();
  console.log('[Backend] 启动路径:', exePath);
  writeDiagnosticLog(`后端路径: ${exePath}`);

  if (!fs.existsSync(exePath)) {
    const msg = `后端程序不存在:\n${exePath}`;
    console.error('[Backend]', msg);
    writeDiagnosticLog(msg);
    dialog.showErrorBox('启动失败', msg);
    app.quit();
    return null;
  }

  try {
    fs.accessSync(exePath, fs.constants.X_OK);
  } catch (_) {
    try { fs.chmodSync(exePath, 0o755); } catch (e) {}
  }

  // 首次启动时探测可用端口；重启时复用已确定的端口（前端页面已加载在该端口）
  if (isFirstStart || !backendPort) {
    const availablePort = await findAvailablePort(DEFAULT_BACKEND_PORT, MAX_PORT_ATTEMPTS);
    if (availablePort === null) {
      const msg = `端口 ${DEFAULT_BACKEND_PORT}-${DEFAULT_BACKEND_PORT + MAX_PORT_ATTEMPTS - 1} 均被占用。`;
      writeDiagnosticLog(msg);
      dialog.showErrorBox('端口冲突', msg);
      app.quit();
      return null;
    }
    backendPort = availablePort;
    if (backendPort !== DEFAULT_BACKEND_PORT) {
      console.log(`[Backend] 使用备用端口 ${backendPort}`);
      writeDiagnosticLog(`备用端口: ${backendPort}`);
    }
  } else {
    console.log(`[Backend] 重启复用端口 ${backendPort}`);
    writeDiagnosticLog(`重启复用端口: ${backendPort}`);
    // 检查复用端口是否仍被占用（旧进程可能未完全释放）
    const stillInUse = await checkPortInUse(backendPort);
    if (stillInUse) {
      // W6-T3: 轮询探测端口释放（每 500ms 一次，上限 10s），
      // 替代原先固定等待 2s（旧进程退出慢时新进程必然绑定失败）
      const deadline = Date.now() + 10000;
      let freed = false;
      while (Date.now() < deadline) {
        await new Promise(r => setTimeout(r, 500));
        if (!(await checkPortInUse(backendPort))) { freed = true; break; }
      }
      if (freed) {
        console.log(`[Backend] 重启: 端口 ${backendPort} 已释放`);
      } else {
        console.warn(`[Backend] 重启: 端口 ${backendPort} 等待 10s 后仍被占用，继续尝试启动`);
        writeDiagnosticLog(`重启端口等待超时: ${backendPort}`);
      }
    }
  }

  const dbPath = getDatabasePath();
  const logsDir = path.join(getUserDataPath(), 'logs');
  const uploadsDir = path.join(getUserDataPath(), 'uploads');
  const cacheDir = path.join(getUserDataPath(), 'cache');
  const exportsDir = path.join(getUserDataPath(), 'exports');
  [logsDir, uploadsDir, cacheDir, exportsDir].forEach(dir => {
    if (!fs.existsSync(dir)) fs.mkdirSync(dir, { recursive: true });
  });

  const tilesLayout = getTilesLayout();
  console.log(`[Tiles] 地图瓦片目录: ${tilesLayout.dir}`);
  writeDiagnosticLog(`地图瓦片目录: ${tilesLayout.dir}`);
  try {
    const tileSeed = syncBundledTiles(tilesLayout, appVersion);
    if (tileSeed.copied) {
      console.log('[Tiles] 已将安装包内置离线瓦片同步到用户可写目录');
      writeDiagnosticLog(`瓦片仓已初始化: ${tileSeed.reason}`);
    }
  } catch (err) {
    console.warn('[Tiles] 初始化用户可写瓦片目录失败:', err.message);
    writeDiagnosticLog(`瓦片仓初始化失败: ${err.message}`);
  }

  const env = {
    ...process.env,
    DATABASE_URL: `sqlite:///${dbPath}`,
    HOST: '127.0.0.1',
    PORT: String(backendPort),
    LOG_FILE: path.join(logsDir, 'app.log'),
    UPLOAD_DIR: uploadsDir,
    CACHE_DIR: cacheDir,
    EXPORT_DIR: exportsDir,
    FRONTEND_DIST_PATH: getFrontendPath(),
    MAP_TILES_DIR: tilesLayout.dir,
    ENVIRONMENT: 'production',
    PROJECT_VERSION: appVersion,
    INTERNAL_BACKUP_KEY,
    INTERNAL_SHUTDOWN_KEY,
    ...getOrCreateSecrets(),
  };

  if (process.platform === 'linux') {
    const libDir = path.join(path.dirname(exePath), '..', 'lib');
    if (fs.existsSync(libDir)) {
      const existing = env.LD_LIBRARY_PATH || '';
      env.LD_LIBRARY_PATH = libDir + (existing ? ':' + existing : '');
    }
  }

  const proc = spawn(exePath, [], {
    cwd: path.dirname(exePath),
    env,
    stdio: ['ignore', 'pipe', 'pipe'],
    windowsHide: process.platform === 'win32',
  });

  proc.stdout.on('data', (data) => {
    console.log('[Backend stdout]', data.toString().trim());
  });

  proc.stderr.on('data', (data) => {
    const text = data.toString().trim();
    if (!text) return;
    console.error('[Backend stderr]', text);
    try {
      fs.appendFileSync(CRASH_LOG_FILE, `[${new Date().toISOString()}] ${text}\n`);
    } catch (_) {}
    if (stderrCapture) {
      stderrCapture.push(text);
      if (stderrCapture.length > 100) stderrCapture.shift();
    }
  });

  proc.on('error', (err) => {
    console.error('[Backend] 启动错误:', err);
    writeDiagnosticLog(`启动错误: ${err.message}`);
    let userMsg = err.message;
    if (err.code === 'ENOENT') userMsg = '后端程序不存在。';
    else if (err.code === 'EACCES') userMsg = '权限不足，请以管理员身份运行。';
    dialog.showErrorBox('后端启动失败', userMsg);
  });

  proc.on('exit', (code) => {
    console.log('[Backend] 退出, code:', code);
    writeDiagnosticLog(`后端退出, code: ${code}`);
    backendProcess = null;
    // 后端退出即重新计时：稳定窗口内的崩溃不发放新配额（M51）
    cancelBackendRestartCountReset();
    if (!isQuitting && code !== 0) {
      if (backendRestartCount < MAX_BACKEND_RESTARTS) {
        backendRestartCount++;
        console.log(`[Backend] 自动重启 (${backendRestartCount}/${MAX_BACKEND_RESTARTS})...`);
        writeDiagnosticLog(`自动重启 ${backendRestartCount}/${MAX_BACKEND_RESTARTS}`);
        // 保存定时器句柄并在 before-quit 时清理，避免退出竞态下残留进程
        backendRestartTimer = setTimeout(async () => {
          backendRestartTimer = null;
          if (isQuitting) { console.log('[Backend] 应用正在退出，取消自动重启'); return; }
          const restartStderr = [];
          // 重启时复用已确定的端口（isFirstStart=false），避免前端连接失效
          backendProcess = await startBackend(restartStderr, false);
          // 等待重启的后端就绪后重新加载页面
          try {
            await waitForBackend(restartStderr);
            // M51：不再"就绪即重置"——就绪只说明这次起来了，崩溃循环里每次
            // 短暂就绪都会重新发放 3 次配额。改为稳定存活满 BACKEND_STABLE_RESET_MS
            // 才清零（scheduleBackendRestartCountReset）。
            scheduleBackendRestartCountReset();
            console.log('[Backend] 重启后端已就绪，重新加载页面');
            writeDiagnosticLog('重启后端已就绪，重新加载页面');
            if (mainWindow && !mainWindow.isDestroyed()) {
              mainWindow.loadURL(`http://127.0.0.1:${backendPort}`).catch((err) => {
                console.error('[Window] 重启后重新加载失败:', err?.message || err);
                writeDiagnosticLog(`重启后重新加载失败: ${err?.message || err}`);
              });
            }
          } catch (restartErr) {
            console.error('[Backend] 重启后端等待就绪失败:', restartErr.message);
            writeDiagnosticLog(`重启后端等待就绪失败: ${restartErr.message}`);
          }
        }, 2000);
      } else {
        // C2（架构评估）：重启配额耗尽后进入修复引导页（自助重启/查日志），
        // 替代原先"错误框后静默放弃"
        showRecoveryPage('backend-crash');
      }
    }
  });

  return proc;
}

function stopBackend() {
  return new Promise((resolve) => {
    if (!backendProcess) { resolve(); return; }
    console.log('[Backend] 停止...');
    const pid = backendProcess.pid;
    let resolved = false;
    let exited = false;
    let graceTimer = null;
    const done = () => { if (!resolved) { resolved = true; resolve(); } };
    const forceKill = () => {
      // 已确认退出则不强杀：防止对已退出（PID 可能被系统复用）的进程
      // 执行 taskkill /f /t 误杀无关进程树（W6-T3）
      if (exited) return;
      try {
        if (process.platform === 'win32') {
          spawn('taskkill', ['/pid', String(pid), '/f', '/t'], { windowsHide: true });
        } else {
          process.kill(pid, 'SIGKILL');
        }
      } catch (_) {}
    };
    const proc = backendProcess;
    let fallbackTimer = null;
    proc.once('exit', () => {
      exited = true;
      if (graceTimer) { clearTimeout(graceTimer); graceTimer = null; }
      if (fallbackTimer) { clearTimeout(fallbackTimer); fallbackTimer = null; }
      // 仅当引用仍是本进程时才清空：否则 5s 兜底回调会把重启后的新进程抹成
      // null，旧进程对象失去引用成为孤儿（每个持完整 FastAPI 运行时）
      if (backendProcess === proc) backendProcess = null;
      done();
    });
    const req = http.request({
      hostname: '127.0.0.1',
      port: backendPort,
      path: '/api/v1/shutdown',
      method: 'POST',
      timeout: 3000,
      headers: { 'X-Internal-Shutdown': INTERNAL_SHUTDOWN_KEY },
    }, () => {
      // 优雅关闭已被受理：给 5s 宽限期等待进程自行退出，仅在仍存活时强杀
      graceTimer = setTimeout(forceKill, 5000);
    });
    req.on('error', forceKill);
    req.on('timeout', () => { req.destroy(); forceKill(); });
    req.end();
    // 5s 兜底：保存句柄以便 exit 路径清理；仅在引用仍是本进程时才置空
    fallbackTimer = setTimeout(() => {
      fallbackTimer = null;
      if (backendProcess === proc) backendProcess = null;
      done();
    }, 5000);
  });
}

function waitForBackend(stderrCapture = []) {
  return new Promise((resolve, reject) => {
    const startTime = Date.now();
    let checkCount = 0;
    let lastLogTime = 0;
    let done = false;  // 防止 resolve 后继续检查
    function check() {
      if (done) return;  // 已完成，不再检查
      const elapsed = Date.now() - startTime;
      checkCount++;
      // 每5秒打印一次进度日志
      if (elapsed - lastLogTime > 5000) {
        console.log(`[Backend] 等待就绪... ${(elapsed / 1000).toFixed(1)}s`);
        lastLogTime = elapsed;
      }
      if (elapsed > BACKEND_READY_TIMEOUT) {
        done = true;
        const recent = stderrCapture.slice(-10).join('\n');
        reject(new Error(`后端启动超时 (${(elapsed / 1000).toFixed(0)}秒)\n日志:\n${recent || '无日志'}`));
        return;
      }
      const req = http.get(`http://127.0.0.1:${backendPort}/health`, (res) => {
        if (done) return;  // 防止重复处理
        if (res.statusCode === 200) {
          done = true;  // 标记完成，阻止后续 check
          console.log(`[Backend] 就绪，耗时 ${(elapsed / 1000).toFixed(1)}s`);
          writeDiagnosticLog(`后端就绪，耗时 ${(elapsed / 1000).toFixed(1)}s`);
          resolve();
        } else if (!done) setTimeout(check, 500);
      });
      req.on('error', () => {
        if (done) return;  // 已完成，忽略错误
        // 前3次和10秒后打印错误日志
        if (checkCount <= 3 || elapsed > 10000) {
          console.log(`[Backend] 健康检查失败 (${(elapsed / 1000).toFixed(1)}s)`);
        }
        setTimeout(check, 500);
      });
      req.setTimeout(3000, () => {
        if (done) return;  // 已完成，不重启检查
        req.destroy();
        setTimeout(check, 500);
      });
    }
    // 首次检查延迟500ms（比原来1s更快开始探测）
    setTimeout(check, 500);
  });
}

// ─── 修复引导页（A3/C2，架构评估 2026-09-12）──
// 后端连崩超限 / 页面加载耗尽重试时，不再只弹错误框后放弃——
// 加载本地引导页：一键重启后端 + 打开日志，给用户自助恢复路径。
function showRecoveryPage(reason) {
  recoveryLastReason = reason;
  writeDiagnosticLog(`显示修复引导页: ${reason}`);
  const recoveryPath = path.join(__dirname, 'recovery.html');
  if (!fs.existsSync(recoveryPath) || !mainWindow || mainWindow.isDestroyed()) {
    // 兜底：引导页缺失或窗口不可用时保留原错误框行为
    dialog.showErrorBox('系统异常',
      `系统未能正常启动（${reason}）。\n诊断日志: ${CRASH_LOG_FILE}`);
    return;
  }
  try {
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.show();
    mainWindow.focus();
    mainWindow.loadFile(recoveryPath, { query: { reason } }).catch((err) => {
      console.error('[Recovery] 引导页加载失败:', err?.message || err);
      writeDiagnosticLog(`引导页加载失败: ${err?.message || err}`);
    });
  } catch (e) {
    console.error('[Recovery] 引导页显示异常:', e);
  }
}

// ─── 页面加载（带重试） ───
// 后端冷启动（PyInstaller 解包 + 杀软扫描）可能长达数分钟，页面重试前
// 先做 /health 健康检查，后端就绪后再加载，避免盲目重试耗尽次数。
function waitForBackendReady(timeoutMs) {
  return new Promise((resolve, reject) => {
    const startTime = Date.now();
    let done = false;  // 防止 resolve 后继续检查
    function probe() {
      if (done) return;
      if (Date.now() - startTime > timeoutMs) {
        done = true;
        reject(new Error('backend not ready'));
        return;
      }
      const req = http.get(`http://127.0.0.1:${backendPort}/health`, (res) => {
        if (done) return;
        if (res.statusCode === 200) {
          done = true;
          resolve();
        } else setTimeout(probe, 1000);
      });
      req.on('error', () => { if (!done) setTimeout(probe, 1000); });
      req.setTimeout(3000, () => { if (!done) { req.destroy(); setTimeout(probe, 1000); } });
    }
    probe();
  });
}

function loadURLWithRetry(win, url, retryCount) {
  if (retryCount >= MAX_URL_LOAD_RETRIES) {
    const msg = `加载页面失败（已重试 ${MAX_URL_LOAD_RETRIES} 次）: ${url}`;
    console.error('[Window]', msg);
    writeDiagnosticLog(msg);
    // A3（架构评估）：最终失败改用修复引导页（含一键重启与日志入口），
    // 不再只弹错误框后让用户面对死屏
    showRecoveryPage('load-failed');
    return;
  }
  if (retryCount > 0) {
    console.log(`[Window] 页面加载重试 ${retryCount}/${MAX_URL_LOAD_RETRIES}: ${url}`);
    writeDiagnosticLog(`页面加载重试 ${retryCount}/${MAX_URL_LOAD_RETRIES}`);
  }
  win.loadURL(url).then(() => {
    console.log('[Window] 页面加载成功');
  }).catch((err) => {
    const errMsg = err?.message || String(err);
    console.error(`[Window] 加载失败 (重试 ${retryCount + 1}/${MAX_URL_LOAD_RETRIES}):`, errMsg);
    writeDiagnosticLog(`页面加载失败 (${retryCount + 1}/${MAX_URL_LOAD_RETRIES}): ${errMsg}`);
    // 后端可能仍在冷启动：先等待健康检查通过（每轮最长 60 秒），就绪后再重试加载
    waitForBackendReady(60000).then(() => {
      if (win && !win.isDestroyed()) {
        console.log(`[Window] 后端已就绪，重新加载页面 (${retryCount + 1}/${MAX_URL_LOAD_RETRIES})`);
        loadURLWithRetry(win, url, retryCount + 1);
      }
    }).catch(() => {
      if (win && !win.isDestroyed()) {
        setTimeout(() => loadURLWithRetry(win, url, retryCount + 1), URL_LOAD_RETRY_DELAY);
      }
    });
  });
}

// ─── 窗口状态 ───
function loadWindowState() {
  try {
    if (fs.existsSync(WINDOW_STATE_FILE)) {
      return JSON.parse(fs.readFileSync(WINDOW_STATE_FILE, 'utf-8'));
    }
  } catch (e) {}
  return null;
}

function saveWindowState() {
  if (!mainWindow) return;
  try {
    const bounds = mainWindow.getBounds();
    const isMaximized = mainWindow.isMaximized();
    fs.writeFileSync(WINDOW_STATE_FILE, JSON.stringify({ bounds, isMaximized }), 'utf-8');
  } catch (e) {}
}

// ─── 窗口管理 ───
function createMainWindow() {
  const iconPath = getIconPath();
  const saved = loadWindowState();
  const winOptions = {
    width: saved?.bounds?.width || 1400,
    height: saved?.bounds?.height || 900,
    x: saved?.bounds?.x,
    y: saved?.bounds?.y,
    minWidth: 1024,
    minHeight: 768,
    title: APP_TITLE,
    icon: fs.existsSync(iconPath) ? iconPath : undefined,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      nodeIntegration: false,
      contextIsolation: true,
      webSecurity: true,
      sandbox: true,
    },
    show: false,
    autoHideMenuBar: true,
  };
  mainWindow = new BrowserWindow(winOptions);
  if (saved?.isMaximized) mainWindow.maximize();

  // ─── 导航安全限制 ───
  const ALLOWED_EXTERNAL_PROTOCOLS = ['https:', 'http:', 'mailto:'];
  // W6-T3: 精确 origin 匹配 + 端口钉扎。原 startsWith('http://127.0.0.1') 前缀
  // 判定可被 http://127.0.0.1.evil.com/ 或 http://127.0.0.1@evil.com/ 绕过
  const isAllowedAppUrl = (url) => {
    try {
      const origin = new URL(url).origin;
      return origin === `http://127.0.0.1:${backendPort}` ||
             origin === `http://localhost:${backendPort}`;
    } catch (_) { return false; }
  };
  // M56（2026-10-14）：file:// 白名单化。原实现 `!url.startsWith('file://')` 把
  // **任意**本地文件导航都放行（被注入/被劫持的页面可跳 file:///C:/... 读取本机
  // 资源，或加载任意本地 HTML 到同一窗口）。只允许应用自身目录（electron/，
  // 即 recovery.html / splash.html 所在目录）下的本地页面。
  const isAllowedLocalFileUrl = (url) => {
    try {
      const parsed = new URL(url);
      if (parsed.protocol !== 'file:') return false;
      const target = path.resolve(require('url').fileURLToPath(parsed));
      const appDir = path.resolve(__dirname);
      return target === appDir || target.startsWith(appDir + path.sep);
    } catch (_) { return false; }
  };
  mainWindow.webContents.on('will-navigate', (event, url) => {
    if (isAllowedAppUrl(url) || isAllowedLocalFileUrl(url)) return;
    event.preventDefault();
    try {
      const proto = new URL(url).protocol;
      if (ALLOWED_EXTERNAL_PROTOCOLS.includes(proto)) {
        shell.openExternal(url);
      } else if (proto === 'file:') {
        console.warn('[Security] 拒绝越界 file:// 导航（仅允许应用自身页面）:', url);
      } else {
        console.warn('[Security] 拒绝非白名单协议导航:', url);
      }
    } catch (_) { /* malformed URL, ignore */ }
  });

  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (isAllowedAppUrl(url)) {
      return { action: 'allow' };
    }
    try {
      const proto = new URL(url).protocol;
      if (ALLOWED_EXTERNAL_PROTOCOLS.includes(proto)) {
        shell.openExternal(url);
      } else {
        console.warn('[Security] 拒绝非白名单协议窗口:', url);
      }
    } catch (_) { /* malformed URL, ignore */ }
    return { action: 'deny' };
  });

  const url = `http://127.0.0.1:${backendPort}`;
  loadURLWithRetry(mainWindow, url, 0);
  mainWindow.once('ready-to-show', () => { mainWindow.show(); mainWindow.focus(); });
  let timer = null;
  mainWindow.on('resize', () => { clearTimeout(timer); timer = setTimeout(saveWindowState, 500); });
  mainWindow.on('move', () => { clearTimeout(timer); timer = setTimeout(saveWindowState, 500); });
  mainWindow.on('close', (e) => {
    saveWindowState();
    if (!isQuitting) {
      const remembered = closeBehaviorStore().get();
      if (remembered === 'quit') { isQuitting = true; return; }
      if (remembered === 'hide') { e.preventDefault(); mainWindow.hide(); return; }
      e.preventDefault();
      // 首次关闭：询问用户（结果经 confirm-close-behavior IPC 处理，此处仅隐藏等待回答）
      mainWindow.hide();
      handleCloseBehaviorPrompt(mainWindow);
    }
  });
  mainWindow.on('closed', () => { mainWindow = null; });
  mainWindow.webContents.on('render-process-gone', (event, details) => {
    console.error('[Renderer] 崩溃:', details.reason);
    // 自动恢复：崩溃后尝试重载页面一次（防循环），失败才提示用户
    if (rendererCrashedOnce) {
      dialog.showErrorBox('页面异常', `渲染进程崩溃 (${details.reason})，请重启程序。`);
      return;
    }
    rendererCrashedOnce = true;
    dialog.showMessageBox({
      type: 'warning',
      title: '页面异常',
      message: `渲染进程崩溃 (${details.reason})，正在尝试自动恢复...`,
    }).catch(() => {});
    setTimeout(() => {
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.loadURL(`http://127.0.0.1:${backendPort}`).catch((err) => {
          console.error('[Window] 崩溃后重载失败:', err?.message || err);
          dialog.showErrorBox('页面异常', '自动恢复失败，请重启程序。');
        });
      }
    }, 1500);
  });
}

/**
 * 系统休眠/锁屏恢复处理：探测后端健康后重载页面，
 * 修复睡眠恢复后页面状态（路由/定时器/WebSocket）丢失的问题。
 */
function handleSystemResume() {
  console.log('[System] 检测到系统恢复（resume），探测后端健康...');
  if (mainWindow && !mainWindow.isDestroyed()) {
    const http = require('http');
    const req = http.get({ hostname: '127.0.0.1', port: backendPort, path: '/api/v1/system/health/liveness', timeout: 3000 }, (res) => {
      res.resume();
      if (res.statusCode === 200) {
        // 后端健康：重载页面恢复前端状态（sessionStorage 登录态在 reload 后保留）
        setTimeout(() => {
          if (mainWindow && !mainWindow.isDestroyed()) {
            console.log('[System] 后端健康，重载页面恢复状态');
            mainWindow.webContents.reload();
          }
        }, 1000);
      } else {
        console.warn('[System] 后端状态异常，交由自动重启流程处理');
      }
    });
    req.on('error', () => { console.warn('[System] 后端探测失败，交由自动重启流程处理'); });
    req.on('timeout', () => { req.destroy(); });
  }
}

async function restartBackend() {
  await stopBackend();
  const stderr = [];
  // 手动重启也复用端口
  backendProcess = await startBackend(stderr, false);
}

// ─── 系统托盘 ───
let trayUnreadCount = 0;
let trayBaseImage = null; // 原始托盘图标（用于合成角标）

/**
 * 生成带未读角标的托盘图标（nativeImage SVG 合成）。
 * count=0 时恢复原始图标；超过 99 显示 99+。
 */
function buildBadgeTrayImage(count) {
  if (!trayBaseImage) return null;
  try {
    const base64 = trayBaseImage.toPNG().toString('base64');
    const label = count > 99 ? '99+' : String(count);
    const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32">
      <image href="data:image/png;base64,${base64}" width="32" height="32"/>
      <circle cx="25" cy="7" r="8" fill="#e02020" stroke="#ffffff" stroke-width="1"/>
      <text x="25" y="10" font-family="Segoe UI, Arial" font-size="9" font-weight="bold"
            fill="#ffffff" text-anchor="middle">${label}</text>
    </svg>`;
    const { nativeImage } = require('electron');
    const img = nativeImage.createFromDataURL(`data:image/svg+xml;base64,${Buffer.from(svg).toString('base64')}`);
    if (!img.isEmpty()) return img;
  } catch (_) { /* 合成失败则退回原图标 */ }
  return null;
}

function updateTrayUnread(count) {
  trayUnreadCount = Math.max(0, Number(count) || 0);
  if (!tray) return;
  tray.setToolTip(trayUnreadCount > 0 ? `${APP_TITLE}（${trayUnreadCount} 条未读消息）` : APP_TITLE);
  try {
    if (trayUnreadCount > 0) {
      const badge = buildBadgeTrayImage(trayUnreadCount);
      if (badge) tray.setImage(badge);
    } else if (trayBaseImage) {
      tray.setImage(trayBaseImage);
    }
  } catch (_) { /* 角标更新失败不阻塞 */ }
}

function createTray() {
  const iconPath = getIconPath();
  if (!fs.existsSync(iconPath)) return;
  const { nativeImage } = require('electron');
  try {
    trayBaseImage = nativeImage.createFromPath(iconPath);
  } catch (_) { trayBaseImage = null; }
  tray = new Tray(iconPath);
  const menu = Menu.buildFromTemplate([
    { label: '显示主窗口', click: () => { if (mainWindow) { mainWindow.show(); mainWindow.focus(); } } },
    { type: 'separator' },
    { label: '我的待办', click: () => navigateToRoute('/todos') },
    { label: '打开成效大屏', click: () => navigateToRoute('/bigscreen') },
    { type: 'separator' },
    { label: '立即备份', click: () => { performAutoBackup(); showTrayNotification('备份任务', '执行中...'); } },
    { label: '重启后端', click: () => { restartBackend(); } },
    { type: 'separator' },
    { label: '退出', click: () => { isQuitting = true; app.quit(); } },
  ]);
  tray.setToolTip(APP_TITLE);
  tray.setContextMenu(menu);
  tray.on('double-click', () => { if (mainWindow) { mainWindow.show(); mainWindow.focus(); } });
}

/** 托盘/快捷键 → 打开窗口并跳转前端路由 */
function navigateToRoute(route) {
  if (mainWindow) { mainWindow.show(); mainWindow.focus(); }
  if (mainWindow) { mainWindow.webContents.send('app-route', route); }
}

// ─── 关闭行为记忆 ───
const CLOSE_BEHAVIOR_KEY = 'close-behavior';
function closeBehaviorStore() {
  return {
    get() {
      try { return require('fs').readFileSync(require('path').join(app.getPath('userData'), CLOSE_BEHAVIOR_KEY), 'utf8'); }
      catch (_) { return null; }
    },
    set(v) {
      try { require('fs').writeFileSync(require('path').join(app.getPath('userData'), CLOSE_BEHAVIOR_KEY), v); } catch (_) {}
    },
  };
}
function handleCloseBehaviorPrompt(win) {
  const remembered = closeBehaviorStore().get();
  if (remembered === 'quit') { isQuitting = true; app.quit(); return; }
  if (remembered === 'hide') { return; } // 已隐藏
  dialog.showMessageBox(win, {
    type: 'question',
    title: '关闭窗口',
    message: '关闭窗口后程序将最小化到系统托盘继续运行（自动备份、消息提醒仍生效）。',
    buttons: ['最小化到托盘', '完全退出'],
    defaultId: 0,
    cancelId: 1,
    checkboxLabel: '记住我的选择，下次不再询问',
    checkboxChecked: false,
  }).then(({ response, checkboxChecked }) => {
    if (checkboxChecked) { closeBehaviorStore().set(response === 0 ? 'hide' : 'quit'); }
    if (response === 0) { win.show(); win.hide(); } // 保持最小化到托盘
    else { isQuitting = true; app.quit(); }
  }).catch(() => {});
}

// ─── 全局快捷键 ───
function registerGlobalShortcuts() {
  const { globalShortcut } = require('electron');
  const failedShortcuts = [];
  const shortcuts = [
    { accelerator: 'CommandOrControl+Alt+N', route: '/approval/pending', name: '新建审批' },
    { accelerator: 'CommandOrControl+Alt+T', route: '/todos', name: '我的待办' },
    { accelerator: 'CommandOrControl+Alt+B', route: null, name: '立即备份' },
    { accelerator: 'CommandOrControl+Alt+D', route: '/bigscreen', name: '成效大屏' },
  ];
  for (const s of shortcuts) {
    let ok = false;
    try { ok = globalShortcut.register(s.accelerator, () => {
      if (s.route) { navigateToRoute(s.route); }
      else { performAutoBackup(); showTrayNotification('备份任务', '执行中...'); }
    }); } catch (_) { ok = false; }
    if (ok) { console.log(`[Shortcut] 已注册 ${s.accelerator} (${s.name})`); }
    else {
      console.warn(`[Shortcut] 注册失败 ${s.accelerator} (${s.name})，可能被其他程序占用`);
      failedShortcuts.push(`${s.accelerator}（${s.name}）`);
    }
  }
  // 注册失败时给出一次性用户提示（Windows 托盘气泡/系统通知）
  if (failedShortcuts.length > 0) {
    setTimeout(() => {
      try {
        const { Notification } = require('electron');
        if (Notification.isSupported()) {
          new Notification({
            title: '全局快捷键部分注册失败',
            body: `以下快捷键被其他程序占用：${failedShortcuts.join('、')}`,
          }).show();
        }
      } catch (_) { /* 通知失败静默 */ }
    }, 3000);
  }
  app.on('will-quit', () => { try { globalShortcut.unregisterAll(); } catch (_) {} });
}

function showTrayNotification(title, body) {
  try {
    const { Notification } = require('electron');
    if (Notification.isSupported()) {
      new Notification({ title: `${APP_TITLE} - ${title}`, body }).show();
    }
  } catch (_) {}
}

// ─── 自动备份 ───
function startAutoBackup() {
  setTimeout(() => {
    performAutoBackup('auto');
    setInterval(() => performAutoBackup('auto'), AUTO_BACKUP_POLL_INTERVAL);
  }, 5 * 60 * 1000);
  console.log('[AutoBackup] 已调度（是否落盘由后端按 backup_interval_days 判定）');
}

/**
 * 触发一次备份请求。
 * @param {'auto'|'manual'} trigger - auto 时后端按 auto_backup / backup_interval_days
 *   决定是否真正落盘（未到间隔则返回 data.skipped）；manual（托盘/快捷键）无条件执行。
 */
function performAutoBackup(trigger = 'manual') {
  const req = http.request({
    hostname: '127.0.0.1',
    port: backendPort,
    path: '/api/v1/system/backup',
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Internal-Backup': INTERNAL_BACKUP_KEY },
    timeout: 30000,
  }, (res) => {
    let body = '';
    res.on('data', (chunk) => { body += chunk; });
    res.on('end', () => {
      if (res.statusCode === 200 || res.statusCode === 201) {
        let skipped = false;
        try {
          const parsed = JSON.parse(body);
          skipped = !!(parsed && parsed.data && parsed.data.skipped);
        } catch (_) { /* 非 JSON 响应按未跳过处理 */ }
        if (skipped) {
          console.log('[AutoBackup] 后端判定本次无需备份（未到间隔或已禁用）');
          return;
        }
        console.log('[AutoBackup] 成功');
        showTrayNotification('备份完成', '自动备份成功');
      } else console.warn(`[AutoBackup] 状态码 ${res.statusCode}`);
    });
  });
  req.on('error', (err) => { console.warn('[AutoBackup] 请求失败:', err.message); });
  req.write(JSON.stringify({
    description: trigger === 'auto' ? '自动定时备份' : '手动备份',
    trigger,
  }));
  req.end();
}

// 备份保留策略已收敛到后端（POST /system/backup 成功后按 backup_retention_days
// 统一清理）。此处原有的 cleanupOldBackups() 硬编码 7 天、与后端 backup_retention_days
// 各写一套，且两侧可能并发删除同一批文件 —— 2026-10-06 移除，只保留单一事实源。

// ─── IPC 处理器 ───
function setupIpcHandlers() {
  // 认证凭据同步 IPC：AuthStorage 现有 API 是同步的，改用 invoke 会迫使
  // store/guards/request 全面异步化，风险远大于收益；这里只做小对象读写。
  ipcMain.on('auth-secure-get-sync', (event, key) => {
    event.returnValue = _authVaultGet(key);
  });
  ipcMain.on('auth-secure-set-sync', (event, key, value) => {
    event.returnValue = _authVaultSet(key, value);
  });
  ipcMain.on('auth-secure-remove-sync', (event, key) => {
    event.returnValue = _authVaultRemove(key);
  });
  ipcMain.handle('get-app-version', () => appVersion);
  ipcMain.handle('get-platform', () => process.platform);
  ipcMain.handle('get-user-data-path', () => getUserDataPath());
  ipcMain.on('window-minimize', () => { if (mainWindow) mainWindow.minimize(); });
  ipcMain.on('window-maximize', () => { if (mainWindow) { mainWindow.isMaximized() ? mainWindow.unmaximize() : mainWindow.maximize(); } });
  ipcMain.on('window-close', () => { if (mainWindow) mainWindow.close(); });
  ipcMain.handle('show-save-dialog', async (_, opts) => {
    if (!mainWindow) return { canceled: true };
    return dialog.showSaveDialog(mainWindow, opts || { title: '保存文件', filters: [{ name: '所有文件', extensions: ['*'] }] });
  });
  ipcMain.handle('show-open-dialog', async (_, opts) => {
    if (!mainWindow) return { canceled: true };
    return dialog.showOpenDialog(mainWindow, opts || { title: '选择文件', properties: ['openFile'] });
  });
  ipcMain.handle('send-notification', (_, title, body) => { showTrayNotification(title, body); });
  // 托盘未读角标
  ipcMain.on('tray-unread', (_, count) => {
    updateTrayUnread(Number(count) || 0);
  });
  // 前端路由导航（托盘/快捷键 → 打开窗口并跳转）
  ipcMain.on('app-navigate', (_, route) => {
    if (mainWindow) { mainWindow.show(); mainWindow.focus(); }
    const target = typeof route === 'string' ? route : '';
    if (target && mainWindow) {
      mainWindow.webContents.send('app-route', target);
    }
  });
  // 开机自启（默认关闭，单机共用电脑场景谨慎开启）
  ipcMain.handle('get-auto-start', () => {
    try { return app.getLoginItemSettings().openAtLogin; } catch (_) { return false; }
  });
  ipcMain.handle('set-auto-start', (_, enabled) => {
    try {
      app.setLoginItemSettings({ openAtLogin: !!enabled });
      return { success: true, enabled: !!enabled };
    } catch (e) {
      return { success: false, error: String(e) };
    }
  });
  ipcMain.handle('open-path', async (_, p) => {
    const resolved = path.resolve(String(p || ''));
    if (!isPathAllowed(resolved, appAllowedRoots())) {
      console.warn(`[IPC] open-path 拒绝越界路径: ${resolved}`);
      return { error: 'forbidden-path' };
    }
    return shell.openPath(resolved);
  });
  // ─── worker 任务路径白名单（M50，2026-10-14）───
  // 校验在主进程 IPC 层完成，根目录由主进程按真实运行环境注入 worker：
  // 旧实现让 worker 自己拼 `LOCALAPPDATA/bumofu-assistance`（与真实
  // app.getPath('userData') 不一致）→ 加密/解密对真实数据一律 forbidden-path，
  // 且 hash-file 分支压根没调 validatePath（可哈希任意路径）。
  // 仅 encrypt/decrypt/hash 三类文件任务需要路径；其余（compress/decompress）不涉及文件。
  const WORKER_FILE_TASKS = new Set(['encrypt-file', 'decrypt-file', 'hash-file']);
  const WORKER_PATH_FIELDS = { 'encrypt-file': ['inputPath', 'outputPath'], 'decrypt-file': ['inputPath', 'outputPath'], 'hash-file': ['inputPath'] };
  function validateWorkerPath(rawPath) {
    const resolved = path.resolve(String(rawPath || ''));
    return isPathAllowed(resolved, appAllowedRoots()) ? resolved : null;
  }
  // worker-pool 如果不存在，可忽略或提供占位
  try {
    const { workerPool } = require('./worker-pool');
    ipcMain.handle('worker-exec', async (_, task, payload, timeout) => {
      const fields = WORKER_PATH_FIELDS[task];
      const safePayload = { ...(payload || {}) };
      if (fields) {
        for (const field of fields) {
          const checked = validateWorkerPath(safePayload[field]);
          if (!checked) {
            const raw = path.resolve(String(safePayload[field] || ''));
            console.warn(`[IPC] worker-exec 拒绝越界路径: ${task}.${field}=${raw}`);
            return { success: false, error: `forbidden-path: ${raw}` };
          }
          safePayload[field] = checked;
        }
      }
      try {
        // 根目录由主进程注入：worker 不再自行推断（避免与真实 userData 漂移）
        const result = await workerPool.exec(task, safePayload, timeout, { allowedRoots: workerAllowedRoots() });
        return { success: true, data: result };
      } catch (err) { return { success: false, error: err.message }; }
    });
    ipcMain.handle('worker-stats', () => workerPool.stats);
  } catch (_) {}
  // ─── 大文件分块读取（M49，2026-10-14）───
  // 旧实现名为"分块"实为整文件驻留：createReadStream 的每块都被 push 进数组，
  // 末尾 chunks.join('') 把整个文件（base64 再放大 1.33×）拼进内存 → 大文件必 OOM。
  // 现在改为真实游标接口：每次 IPC 只读 [offset, offset+length) 一段，返回
  // { data(base64), offset, bytesRead, size, nextOffset, eof }；调用方按 nextOffset
  // 循环取块，主进程内存占用与文件大小无关。
  // 兼容旧调用签名 readFileChunked(path, chunkSize:number) —— 视为"从 0 读一块"。
  ipcMain.handle('read-file-chunked', async (_, filePath, options) => {
    // 路径白名单：仅允许应用数据目录/安装目录/系统临时目录，
    // 并显式拒绝密钥文件，防止被注入的渲染进程读取任意文件（如 SECRET_KEY）
    const resolved = path.resolve(String(filePath || ''));
    if (!isPathAllowed(resolved, appAllowedRoots())) {
      console.warn(`[IPC] read-file-chunked 拒绝越界路径: ${resolved}`);
      return { error: 'forbidden-path' };
    }
    try {
      return await readFileChunk(resolved, options);
    } catch (err) {
      console.warn(`[IPC] read-file-chunked 读取失败: ${resolved} (${err.message})`);
      if (err && err.message === 'offset-out-of-range') {
        return { error: 'offset-out-of-range' };
      }
      return { error: 'read-failed' };
    }
  });
  ipcMain.on('window-force-redraw', () => {
    if (mainWindow) { mainWindow.webContents.invalidate(); mainWindow.focus(); mainWindow.webContents.focus(); }
  });
  // ─── 修复引导页（A3/C2）───
  let recoveryRestarting = false;
  ipcMain.handle('recovery-get-info', () => ({
    reason: recoveryLastReason,
    crashLogPath: CRASH_LOG_FILE,
    appLogPath: path.join(getUserDataPath(), 'logs', 'app.log'),
  }));
  ipcMain.handle('recovery-restart-backend', async () => {
    if (recoveryRestarting) return { success: false, error: '修复正在进行中' };
    recoveryRestarting = true;
    try {
      console.log('[Recovery] 用户触发一键修复：重启后端');
      writeDiagnosticLog('修复引导页：用户触发后端重启');
      await stopBackend();
      const stderr = [];
      backendProcess = await startBackend(stderr, false);
      if (!backendProcess) return { success: false, error: '后端启动失败' };
      // M51：人工一键修复后同样只"重新计时"，稳定存活满窗口才清零配额
      await waitForBackend(stderr);
      scheduleBackendRestartCountReset();
      if (mainWindow && !mainWindow.isDestroyed()) {
        await mainWindow.loadURL(`http://127.0.0.1:${backendPort}`);
      }
      return { success: true };
    } catch (err) {
      return { success: false, error: err?.message || String(err) };
    } finally {
      recoveryRestarting = false;
    }
  });
  ipcMain.handle('recovery-open-log', async (_, which) => {
    const target = which === 'app'
      ? path.join(getUserDataPath(), 'logs', 'app.log')
      : CRASH_LOG_FILE;
    // 两个路径均在 userData 内（open-path 白名单范围），直接打开
    if (!fs.existsSync(target)) return { error: 'log-not-found' };
    return shell.openPath(target);
  });
  console.log('[IPC] 注册完成');
}

// ─── 会话权限（2026-11-01 安全审计项）───
// 缺口：未注册 setPermission*Handler 时，Electron 对会话权限采取"未处理即批准"，
// 任意页面申请摄像头/麦克风/定位/屏幕共享都会被静默放行；渲染层一旦被注入，
// 攻击者即可直接拿到设备能力。本应用是纯离线管理端，除浏览器通知、"剪贴板净化
// 写入"与 HTML5 全屏外没有合法的设备权限需求，故改为默认拒绝 + 最小白名单。
// request 与 check 必须同口径：只拦 request 时，Chromium 的能力检查
// （如 enumerateDevices / permissions.query）仍会把权限判为可用。
// 例外：大屏页 BigScreen.vue 依赖 HTML5 全屏（requestFullscreen），Electron 把该
// 能力归为会话权限 'fullscreen' —— 这是正式交付的产品功能，必须放行，否则大屏无法
// 全屏显示。其余设备类权限（camera/microphone/geolocation/display-capture 等）仍拒绝。
const SESSION_PERMISSION_ALLOWLIST = new Set([
  'notifications',
  'clipboard-sanitized-write',
  'fullscreen', // 大屏页 BigScreen.vue 依赖 HTML5 全屏，必须放行
]);

/** 权限是否在最小白名单内（两个 handler 共用，保证口径一致）。 */
function isSessionPermissionAllowed(permission) {
  return SESSION_PERMISSION_ALLOWLIST.has(permission);
}

/** 取发起权限的页面来源 URL 用于告警；webContents 已销毁时 getURL 会抛错，兜底 unknown。 */
function permissionSourceUrl(webContents) {
  try {
    return (webContents && typeof webContents.getURL === 'function' && webContents.getURL()) || 'unknown';
  } catch (_) {
    return 'unknown';
  }
}

/**
 * 注册会话级权限处理器（只能在 app ready 之后调用）。
 * 默认 deny：白名单外的请求一律 callback(false) / return false，并落 warn
 * （permission 名 + 来源 URL 是现场排障的两个关键字段）。
 */
function setupPermissionHandlers() {
  const ses = session.defaultSession;

  ses.setPermissionRequestHandler((webContents, permission, callback) => {
    const allowed = isSessionPermissionAllowed(permission);
    if (!allowed) {
      console.warn(`[Security] 拒绝权限申请: ${permission}，来源: ${permissionSourceUrl(webContents)}`);
    }
    callback(allowed);
  });

  ses.setPermissionCheckHandler((webContents, permission) => {
    const allowed = isSessionPermissionAllowed(permission);
    if (!allowed) {
      console.warn(`[Security] 拒绝权限检查: ${permission}，来源: ${permissionSourceUrl(webContents)}`);
    }
    return allowed;
  });

  console.log(`[Security] 会话权限已收紧（默认拒绝，白名单: ${[...SESSION_PERMISSION_ALLOWLIST].join(', ')}）`);
}

// ─── 应用生命周期 ───
// 单实例锁必须在 whenReady 注册之前获取：否则第二个实例（如重复双击、安装后
// 自动启动+手动启动）会绕过锁检查执行 whenReady 回调，同时拉起两个后端进程，
// 争抢端口与 SQLite 数据库导致闪退/崩溃（生产 crash.log 中 1 秒内两条"后端路径"）。
const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (mainWindow) { if (mainWindow.isMinimized()) mainWindow.restore(); mainWindow.show(); mainWindow.focus(); }
  });
}

app.whenReady().then(async () => {
  // 防御：即使 app.quit() 与 ready 事件存在竞态，未获锁的实例也不启动后端
  if (!gotLock) { app.exit(0); return; }
  console.log('[App] 启动...');
  // 安全审计 2026-11-01：权限处理器必须在任何 BrowserWindow 创建之前注册，
  // 否则首个窗口的权限请求仍会走 Chromium 的"未处理即批准"默认策略。
  setupPermissionHandlers();
  setupIpcHandlers();
  registerGlobalShortcuts();

  // W18-B：密钥重建必须让用户看见。密钥文件读不出来时后端会照常启动，
  // 但历史身份证号/电话等加密字段已无法解密 —— 旧行为只在控制台留一行
  // warn，现场会把它当成"系统显示乱码"报上来，且永远不会想到是密钥。
  try {
    getOrCreateSecrets();
    const quarantine = getSecretsQuarantineInfo();
    if (quarantine) {
      dialog.showMessageBoxSync({
        type: 'warning',
        title: '加密密钥已重置',
        message: '系统检测到本机加密密钥文件无法读取，已重新生成密钥。',
        detail:
          '影响：本次之前录入的身份证号、联系电话等加密字段可能显示为乱码（enc.v1: 开头）。\n\n' +
          '原始密钥文件已另存备份（不会被删除）：\n' + quarantine + '\n\n' +
          '请立即联系运维：把该备份文件交回后，可用它恢复历史加密数据；' +
          '在此之前请勿继续录入或修改敏感信息。',
        buttons: ['我知道了'],
        noLink: true,
      });
      writeDiagnosticLog(`加密密钥重建，原文件备份: ${quarantine}`);
    }
  } catch (e) {
    console.warn('[Secrets] 启动密钥自检失败:', e.message);
  }

  const stderrCapture = [];
  // 首次启动时探测可用端口
  backendProcess = await startBackend(stderrCapture, true);

  let splash = null;
  try {
    const splashPath = path.join(__dirname, 'splash.html');
    if (fs.existsSync(splashPath)) {
      splash = new BrowserWindow({ width: 400, height: 300, frame: false, transparent: true, alwaysOnTop: true, resizable: false, icon: getIconPath(), webPreferences: { nodeIntegration: false, contextIsolation: true, sandbox: true } });
      splash.loadFile(splashPath);
      splash.center();
      // 动态注入真实版本号，避免 splash.html 静态文本与 package.json 版本漂移
      splash.webContents.on('did-finish-load', () => {
        try {
          splash.webContents.executeJavaScript(
            `document.querySelector('.version').textContent = 'V${appVersion}';`
          ).catch(() => {});
        } catch (e) {}
      });
    }
  } catch (e) {}

  try {
    console.log('[App] 等待后端就绪...');
    await waitForBackend(stderrCapture);
    console.log('[App] 后端已就绪');
    scheduleBackendRestartCountReset();
  } catch (err) {
    console.error('[App] 后端启动失败:', err.message);
    writeDiagnosticLog(`后端启动失败: ${err.message}`);
    const analysis = analyzeStartupError(stderrCapture);
    const logPath = path.join(getUserDataPath(), 'logs', 'app.log');
    const choice = dialog.showMessageBoxSync({
      type: 'error',
      title: '后端启动失败',
      message: `后端启动失败。\n${analysis}\n诊断日志: ${CRASH_LOG_FILE}\n应用日志: ${logPath}`,
      buttons: ['退出', '查看日志', '重试等待', '继续启动'],
      defaultId: 2,
    });
    if (choice === 0) { isQuitting = true; stopBackend(); app.quit(); return; }
    if (choice === 1) {
      const logs = stderrCapture.join('\n') || '无日志';
      dialog.showMessageBoxSync({ type: 'info', title: '后端日志', message: '后端输出：', detail: logs.substring(0, 2000) });
      isQuitting = true; stopBackend(); app.quit(); return;
    }
    if (choice === 2) {
      // 重试等待后端就绪
      try {
        console.log('[App] 重试等待后端就绪...');
        writeDiagnosticLog('重试等待后端就绪');
        await waitForBackend(stderrCapture);
        console.log('[App] 重试后端已就绪');
        scheduleBackendRestartCountReset();
      } catch (retryErr) {
        console.error('[App] 重试后端启动仍然失败:', retryErr.message);
        writeDiagnosticLog(`重试后端启动仍然失败: ${retryErr.message}`);
        // 仍然继续启动，loadURLWithRetry 会处理重试
      }
    }
    // choice === 3: 继续启动，loadURLWithRetry 会自动重试页面加载
  }

  createMainWindow();
  if (splash && !splash.isDestroyed()) { splash.close(); splash = null; }
  createTray();
  startAutoBackup();
});

let quitAfterBackendStop = false;
app.on('before-quit', (event) => {
  isQuitting = true;
  // 清理后端自动重启定时器，避免退出后残留后端进程
  if (backendRestartTimer) { clearTimeout(backendRestartTimer); backendRestartTimer = null; }
  cancelBackendRestartCountReset();
  if (quitAfterBackendStop || !backendProcess) return;

  // stopBackend() 是异步 Promise；直接调用后 Electron 会继续退出，优雅 shutdown
  // 请求来不及完成，可能留下孤儿 backend 占用端口/SQLite。阻止本次退出，等待
  // 停止完成（stopBackend 内部已有 5s 强杀兜底）后再真正退出。
  event.preventDefault();
  quitAfterBackendStop = true;
  Promise.race([
    stopBackend(),
    new Promise((resolve) => setTimeout(resolve, 6000)),
  ]).finally(() => {
    app.exit(0);
  });
});
app.on('activate', () => { if (!mainWindow) createMainWindow(); else mainWindow.show(); });

// 系统休眠/锁屏恢复：重载页面恢复前端状态（登录态/路由/定时器）
try {
  const { powerMonitor } = require('electron');
  powerMonitor.on('resume', handleSystemResume);
  powerMonitor.on('unlock', handleSystemResume);
  console.log('[System] powerMonitor resume/unlock 事件已注册');
} catch (err) {
  console.warn('[System] powerMonitor 注册失败:', err?.message || err);
}

app.disableHardwareAcceleration();
if (process.platform === 'win32') {
  app.commandLine.appendSwitch('disable-features', 'CacheControl');
  const gpuCache = path.join(getUserDataPath(), 'gpu-cache');
  if (!fs.existsSync(gpuCache)) fs.mkdirSync(gpuCache, { recursive: true });
  app.commandLine.appendSwitch('gpu-disk-cache-dir', gpuCache);
  app.commandLine.appendSwitch('disable-background-timer-throttling');
}
// M56（2026-10-14）：root 场景的 Chromium 沙箱取舍。
// Linux root 下 Chromium 的 SUID/namespace 沙箱无法初始化（zygote 直接崩溃），
// 故此处追加 --no-sandbox；这与 createMainWindow 的 webPreferences.sandbox:true
// （渲染进程沙箱开关，约束的是 renderer 的 Node 能力）是**两个层面**：
//   - webPreferences.sandbox:true 仍生效 → 渲染进程无 Node/require、仍走 contextBridge；
//   - --no-sandbox 关闭的是 OS 级进程隔离，使 root 下应用能启动。
// 该降级的适用边界、风险与"请勿以 root 运行"的部署要求见
// docs/04-部署文档/02-Linux部署/麒麟V10离线部署完整方案.md「以 root 运行的限制」。
if (process.platform === 'linux' && typeof process.getuid === 'function' && process.getuid() === 0) {
  console.warn('[Main] root 用户，启用 --no-sandbox（OS 级沙箱关闭；webPreferences.sandbox 仍为 true，见部署文档）');
  // 沙箱降级必须留痕：控制台日志在打包态无人看，写进诊断日志便于事后审计
  writeDiagnosticLog('[SECURITY] 以 root 运行：Chromium OS 级沙箱已关闭（--no-sandbox）。建议改用非 root 服务账号运行。');
  app.commandLine.appendSwitch('no-sandbox');
}
if (process.platform === 'linux') {
  // 麒麟/飞腾等国产平台 GPU 驱动兼容性差：硬件加速常导致白屏/花屏（管理界面无需 GPU 渲染）
  console.warn('[Main] Linux 平台禁用硬件加速（国产化 GPU 兼容）');
  app.disableHardwareAcceleration();
  app.commandLine.appendSwitch('disable-gpu');
  app.commandLine.appendSwitch('disable-software-rasterizer');
  // 共享内存受限环境（容器/低配机）防崩溃
  app.commandLine.appendSwitch('disable-dev-shm-usage');
}

process.on('uncaughtException', (err) => {
  console.error('[Main] 未捕获异常:', err);
  writeDiagnosticLog(`未捕获异常: ${err.message}\n${err.stack || ''}`);
});
process.on('unhandledRejection', (reason) => {
  console.error('[Main] 未处理的拒绝:', reason);
  writeDiagnosticLog(`未处理的拒绝: ${String(reason)}`);
});

console.log('[Main] 主进程加载完成');
