# 开发环境一键初始化与冒烟（Windows / PowerShell 5.1+）
# 用法：powershell -NoProfile -ExecutionPolicy Bypass -File scripts/setup_dev_env.ps1
$ErrorActionPreference = "Stop"

function Fail($msg) { Write-Host "[FAIL] $msg" -ForegroundColor Red; exit 1 }
function Ok($msg) { Write-Host "[ OK ] $msg" -ForegroundColor Green }

if (-not (Test-Path "backend")) { Fail "请在仓库根目录执行" }

# 1) 工具版本
$python = "backend\.venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    $base = Get-Command python -ErrorAction SilentlyContinue
    if (-not $base) { Fail "未找到 python，请先安装 Python 3.11+" }
    $ver = & python --version 2>&1
    if ($ver -notmatch "3\.(1[1-9]|[2-9][0-9])") { Fail "Python 版本过低（要求 3.11+）: $ver" }
    Write-Host "创建虚拟环境 backend/.venv ..."
    & python -m venv backend\.venv
    if ($LASTEXITCODE -ne 0) { Fail "创建 virtualenv 失败" }
}
& $python --version | Out-Null
Ok "Python 就绪"

$node = Get-Command node -ErrorAction SilentlyContinue
if (-not $node) { Fail "未找到 node，请安装 Node.js 18+" }
Ok ("Node " + (& node --version))

# 2) 依赖
Write-Host "安装后端依赖 ..."
& $python -m pip install -q --upgrade pip
& $python -m pip install -q -r backend\requirements.txt -r backend\requirements-dev.txt
if ($LASTEXITCODE -ne 0) { Fail "后端依赖安装失败" }
Ok "后端依赖"

if (Test-Path "frontend\package.json") {
    Push-Location frontend
    npm ci
    if ($LASTEXITCODE -ne 0) { npm install }
    Pop-Location
    Ok "前端依赖"
}

# 3) 环境文件（不覆盖已有 .env）
if (-not (Test-Path ".env") -and (Test-Path ".env.example")) {
    Copy-Item ".env.example" ".env"
    Write-Host "已从 .env.example 复制 .env（请按需修改 SECRET_KEY 等）"
}
if (-not (Test-Path "backend\.env") -and (Test-Path ".env")) {
    Copy-Item ".env" "backend\.env"
}

# 4) 冒烟：渲染自检 + 账号包前置检查 + 门禁入口自检
& $python scripts\tiles\render_osm_tiles.py --selftest | Select-Object -Last 2
if ($LASTEXITCODE -ne 0) { Fail "瓦片渲染自检失败" }
Ok "渲染自检"

& $python scripts\check_account_package_readiness.py | Select-Object -Last 2
# 退出码 0/1 均可（1 仅为提示性警告），2 才是阻断
if ($LASTEXITCODE -eq 2) { Fail "账号包前置检查存在阻断项" }
Ok "账号包前置检查"

& $python scripts\run_gates.py --list | Out-Null
if ($LASTEXITCODE -ne 0) { Fail "门禁入口不可用" }
Ok "门禁入口可用（完整门禁：python scripts\run_gates.py）"

Write-Host "`n开发环境初始化完成。启动后端：cd backend && .venv\Scripts\python start.py" -ForegroundColor Cyan
Write-Host "启动前端：cd frontend && npm run dev" -ForegroundColor Cyan
