# build-scripts — 构建脚本与配置

> Windows 离线安装包统一使用 **electron-builder**（内置 NSIS target）打包，
> 不再使用手写 .nsi 脚本。历史 7 个 .nsi 文件与 3 个 .bat 脚本已废弃删除。

## Windows 离线安装包构建

### 架构方案

```
PyInstaller (assistance-backend.spec)
  └─ backend/dist/assistance-backend/  (onedir, ~85MB 主 exe + _internal 依赖目录, W6-T6)
electron-builder (package.json build 段)
  ├─ extraResources: backend/dist/assistance-backend → resources/backend/assistance-backend
  ├─ extraResources: frontend/dist                → resources/frontend/
  ├─ win.extraResources: resources/vcredist       → resources/vcredist/   (仅 Windows)
  ├─ NSIS target (内置) + electron-builder-nsis-hook.nsh 钩子
  └─ dist/electron/MRRS-Setup-<version>-x64.exe  (~234MB)
```

> `resources/vcredist` 挂在 `build.win.extraResources` 而非全局 `build.extraResources`：
> 该目录被 gitignore（`.gitignore: resources/vcredist/`），Linux ARM64 构建机上从不存在，
> 若留在全局段会让每次 DEB 构建都引用一个缺失路径。electron-builder 会把
> `win.extraResources` 与全局段合并后再匹配 Windows 产物，Windows 侧行为不变。

### 关键文件

| 文件 | 用途 |
|------|------|
| `electron-builder-nsis-hook.nsh` | electron-builder NSIS 钩子：VC++ SHA256 校验 + 静默安装 + 进程终止 + 卸载数据清理；同时是 URL/SHA256 钉扎常量的单一事实源 |

> ⚠️ 本目录**只有上述两个文件**。早期版本文档提到的 `build-config.json`、`build_deployment_packages.py`、
> `build_nuitka_arm64.py` 在本目录并不存在；ARM64 的构建入口已统一为 `docker/Dockerfile.*` + `make build-kylin-arm64`。

### 本地构建步骤

```bash
# 0. 拉取 VC++ Redistributable（二进制不入库，新 clone 必须先执行；
#    已存在且哈希匹配时自动跳过）
make fetch-vcredist

# 1. 前端构建（产物落 frontend/dist，electron-builder 经 extraResources
#    复制成安装包内的 resources/frontend；仅在需要生成 resources/frontend
#    完整性清单时才额外跑 `bash scripts/build/sync-frontend-dist.sh`）
cd frontend && npm run build

# 2. 后端打包（需对应架构的 Python 3.11）
cd ../backend && python -m PyInstaller assistance-backend.spec --clean --noconfirm

# 3. Electron 打包
cd ..
npx electron-builder --win --x64    # 64 位安装包（主力）
# npx electron-builder --win --ia32   # 32 位（已放弃：上游科学计算包不再提供 win32 cp311 wheels）
```

也可使用 Makefile 快捷命令：`make build-win-x64`

> **x86 说明**：x86/32-bit 构建已放弃（上游科学计算包 numpy/scipy/scikit-learn 不再提供 win32 cp311 wheels）。CI 仅构建 x64。

### 产物位置

- 安装包：`dist/electron/MRRS-Setup-<version>-x64.exe`（约 234MB；产物名由 `package.json` 的
  `build.artifactName` 决定，值为 `MRRS-Setup-${version}-${arch}.${ext}`）
- 后端 exe：`backend/dist/assistance-backend/assistance-backend.exe`（onedir 布局，W6-T6）
- 安装包内资源：`<安装目录>\resources\{frontend,backend,vcredist}\`（由 `build.extraResources`
  与 `build.win.extraResources` 生成；**没有预置数据库**——数据库由后端首次启动自建）

### VC++ 运行库策略（双保险 + 供应链校验）

| 层级 | 机制 | 说明 |
|------|------|------|
| Layer 0 | 构建期下载校验 | `make fetch-vcredist`：官方 URL 下载 + SHA256 钉扎比对，不匹配即构建失败 |
| Layer 1 | PyInstaller 自动捆绑 | vcruntime140.dll / msvcp140.dll 打包进 backend.exe |
| Layer 2 | NSIS 钩子校验后静默安装 | 安装期三态：哈希匹配→静默安装；确证不匹配→弹窗中止；校验工具（PowerShell）不可用→跳过 redist 安装但不阻断（Layer 1 兜底） |

目标机器无需预装任何 VC++ 运行库。二进制不入库（`.gitignore: resources/vcredist/`），
URL/SHA256 常量唯一维护点：`electron-builder-nsis-hook.nsh` 文件头 `!define` 段。

### 数据目录（非安装目录，W19 实测修正 2026-10-17）

```
%APPDATA%\Assistance-Management-Information-System\   (Electron userData，真实生产数据目录)
├── database\rural_revitalization.db   (SQLite 数据库，Electron 注入 DATABASE_URL)
├── logs\app.log
├── uploads\
├── cache\ / exports\
├── crash.log / Preferences / window-state.json
└── ...

%LOCALAPPDATA%\bumofu-assistance\     (仅 frozen 后端无环境变量时的兜底目录，paths.py)
```

目录名来源（**实测结论，别再按 productName 假设**）：
- Electron 的 `app.name` 取**根** `package.json` 的 `productName`，**根层没有**时才取 `name`；
- 本仓库根层**没有** `productName`（只有 `build.productName` = "帮扶管理系统"，
  那只影响**安装包名/主程序 exe 名**，不影响 userData）；
- 因此 `app.getPath('userData')` = `%APPDATA%\Assistance-Management-Information-System`
  （= 根 `name`）。历史文档与钩子按 "productName 优先" 写成 `%APPDATA%\帮扶管理系统`，
  该目录**根本不存在** → 卸载删错目录、真实数据库/密钥残留（W18 P1-5 实证）。
- 安装目录同理由 `name` 决定：`C:\Program Files\Assistance-Management-Information-System\`，
  主程序为 `帮扶管理系统.exe`（exe 名来自 `build.productName`）。

卸载口径（W19 修正后）：
- 安装期把 `$PROFILE\AppData\Roaming\Assistance-Management-Information-System`
  写入 `HKLM\Software\Bumofu\AssistanceManagementSystem` 的 `UserDataPath`；
- **perMachine 安装的卸载器处于 all-users 上下文**，`$APPDATA` 指向 `C:\ProgramData`，
  不能用于用户目录 → 钩子一律用 `$PROFILE` 拼；
- 卸载期读注册表删除，并**枚举 `$PROFILE\..\*`** 逐个清理其它 Windows 账号下的同名目录；
- 同时清理兜底目录 `%LOCALAPPDATA%\bumofu-assistance` 与历史误判目录
  （`ProgramData\帮扶管理系统` 等）。
- 静默卸载（`/S`）默认**保留**用户数据（`/SD IDNO`），交互卸载会询问。

## CI/CD

GitHub Actions 工作流 `.github/workflows/build-windows.yml` 在 tag（`v*`）触发时构建
**Windows x64** 安装包并自动发布 GitHub Release；麒麟（国产 Linux）ARM64 的 `.deb` 包
由另一条工作流 `.github/workflows/build-arm64.yml` 构建并发布到**同一个** Release。
**32 位（x86）已放弃**（上游科学计算包不再提供 win32 cp311 wheels），CI 仅出 x64。

### Linux ARM64（麒麟 V10）构建与离线重置入口（v1.19.12）

Linux 版的构建入口不在本目录的 PowerShell 脚本中：由 `docker/Dockerfile.kylin-standalone`
（独立服务 DEB）与 `.github/workflows/build-arm64.yml`（`build-electron-deb`、`standalone-deb`
两个 job）完成，本地可用 `make build-kylin-arm64` 触发同款流程。

- 两类 DEB 都必须带离线超级管理员密码重置工具：包内
  `/opt/assistance-management-system/scripts/reset-admin-password.sh`（Electron 版在
  `<安装目录>/scripts/reset-admin-password.sh`）以及绝对符号链接
  `/usr/bin/assistance-reset-admin-password`。包装脚本在仓库唯一源文件为
  `deploy/kylin/scripts/reset-admin-password.sh`，CI 与 Dockerfile 从该文件复制，禁止另写一份。
- 构建/发布门禁：Dockerfile 校验文件与符号链接存在；workflow 在 `dpkg-deb -c` / `--fsys-tarfile`
  输出中断言两条路径、`readlink` 目标正确，并执行 `bash -n`；`scripts/verify_deb_smoke.sh`
  也会检查符号链接、可执行位、CRLF 与语法。
- 独立 DEB job 的 `SHA256SUMS-standalone-deb-arm64.txt` 覆盖 `.deb` 与随 Release 附件发布的
  `assistance-reset-admin-password`（同一份包装脚本，供快速比对/分发）；发布后
  `scripts/verify_release_assets.py` 将 `assistance-reset-admin-password` 列为必需资产。
- **仅 Linux 安装包**包含该工具；Windows NSIS 安装包不包含。

## electron-builder 打包方案说明

本项目采用 **electron-builder** 作为 Windows 离线安装包的打包方案，基于以下架构：

1. **PyInstaller** 将 FastAPI 后端打包为独立 exe（`assistance-backend.exe`），内含 Python 3.11 + 全部依赖
2. **electron-builder** 将 Electron 主进程、前端 dist、后端 exe 及 VC++ 运行库整合为单一 NSIS 安装包
3. **extraResources** 机制将后端 exe 和前端静态文件嵌入 Electron 应用资源目录
4. **NSIS 钩子**（`electron-builder-nsis-hook.nsh`）处理 VC++ 静默安装、进程终止和卸载数据清理

通过 `Makefile` 快捷命令 `make build-win-x64` 可一键完成前端构建 → PyInstaller 打包 → electron-builder 打包全流程。
