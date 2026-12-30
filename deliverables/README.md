# deliverables 目录索引

> 最终交付基线：**v1.19.19**（2026-12-30）。发布提交 `4c73673d`（tag `v1.19.19` 指向该提交），已推送 `origin/main`。
> 本目录被 `.gitignore` 忽略；**核心最终交付文档与证据已用 `git add -f` 纳入版本管理**（见下方“已纳入版本管理”标记），其余历史资料保留在工作区供查阅。

## 1. 当前有效交付物（v1.19.19）

### 1.1 方案与验收文档（核心）

| 文档 | 用途 | 版本管理 |
|---|---|---|
| `../docs/03-开发文档/09-审计报告/2026-12-30-v1.19.19数据空间上下文修复验收报告.md` | v1.19.19 验收报告（V19-01～V19-07 台账、根因/修复、全量测试/门禁与 CI/构建/发布回执） | 已纳入版本管理 |
| `../docs/03-开发文档/09-审计报告/2026-12-29-v1.19.18麒麟地图瓦片导入修复验收报告.md` | v1.19.18 验收报告（历史保留） | 已纳入版本管理 |
| `单机填报汇总方案-v3-复核意见吸收与决策稿-2026-12-26.md` | 本轮验收主依据：复核意见逐条吸收、7 个 P0 钉死项、B1–B4 记录、§16 最终逐项验收表与 §17 P1 单位密钥实施记录 | 已纳入（`git add -f`） |
| `单机填报汇总方案-数据完整性与备份恢复保障专章-2026-12-26.md` | 数据完整性与备份恢复 20 项验收标准、B2 加密恢复演练、§15 最终证据与 P1 边界（`unit_package_keys` 已建，剩余待建项显式列明） | 已纳入（`git add -f`） |
| `表级去向清单-模板-2026-12-26.md` / `.csv` | 130 行逐表签字模板（存量 123 + 新建 7；已建 5 / P1 待建 2） | 已纳入（`git add -f`） |
| `P0样本库预演报告-20261227_093228.md` | v1.19.15 干净树（`44aca4e6`，`dirty=False`）隔离沙箱样本库预演报告：`ok_encrypted`、错误口令拒、模拟行丢失检出、回滚对账通过；RPO 1.95s / RTO 0.59s（仅样本库本机值；预演基线 123 表，不含 v1.19.16 新增的 `unit_package_keys`） | 已纳入（`git add -f`） |
| `对账基线-开发库-20261227.json`（+ `.sha256`） | v1.19.15 干净树只读基线：123 表、digests=123、uploads 35 件/40,054 字节、warnings=0（历史基线；2026-12-28 开发库已迁至 head `unit_key_001`，共 129 张表） | 已纳入（`git add -f`） |
| `对账报告-开发库-20261227.json`（+ `.sha256`） | v1.19.15 干净树对账报告：`passed=true`、`failures=[]`、`warnings=[]`（历史证据） | 已纳入（`git add -f`） |
| `单机填报汇总方案-优化版-v2-2026-12-26.md` | v3 所基于的主方案 v2（历史对照） | 工作区保留 |
| `单机填报汇总方案-复核评估与改进清单-2026-12-26.md` | 复核评估与改进清单（v3 输入） | 工作区保留 |

### 1.2 发布、部署与测试证据

| 位置 | 内容 |
|---|---|
| `../docs/04-部署文档/RELEASE_NOTES-v1.19.19.md` | v1.19.19 发布说明（数据空间线程上下文与导入导出作用域修复、测试证据与升级边界） |
| `../docs/03-开发文档/09-审计报告/2026-12-30-v1.19.19数据空间上下文修复验收报告.md` | 发布验收报告（V19-01～V19-07 问题台账、本地全量测试/门禁、PR Checks、构建、Release 与安装包校验和来源） |
| `../CHANGELOG.md` | 版本变更日志（当前版本 `1.19.19`） |
| `releases/v1.19.19/MRRS-Setup-1.19.19-x64.exe` | 本地下载的 Windows x64 安装包：360,039,440 字节，SHA-256 `50b80b54cc3750afe191d81e73c55fde9ee4ee4771c5f24b9ebe689fad5d8ef0`（与同目录 `SHA256SUMS-windows-x64.txt` 一致） |
| `releases/v1.19.19/MRRS-Setup-1.19.19-arm64.deb` | Electron 麒麟 ARM64 安装包：333,360,076 字节，SHA-256 `0a77694446b668ab12fa891a7be2125cb54498ee8b6da69f0137eacef3ef192e`（与 `SHA256SUMS-electron-deb-arm64.txt` 一致） |
| `releases/v1.19.19/assistance-management-system_1.19.19_arm64.deb` | 麒麟 ARM64 standalone 包：141,014,288 字节，SHA-256 `b898b0569df59a078574efd6000d22acb01cd3406de89c0f482e2f0b345574f0`（与 `SHA256SUMS-standalone-deb-arm64.txt` 一致） |
| `releases/v1.19.19/` 其他资产 | `latest.yml`、`MRRS-Setup-1.19.19-x64.exe.blockmap`、`SHA256SUMS-windows-x64.txt`、`SHA256SUMS-electron-deb-arm64.txt`、`SHA256SUMS-standalone-deb-arm64.txt`、`assistance-reset-admin-password`、`Install-MRRS.cmd`、`MRRS-Installer-Helper.ps1`、`MRRS-Shortcut-Repair.ps1` |
| GitHub Release | `https://github.com/lzh745200/MRRS/releases/tag/v1.19.19`（非 draft、非 prerelease；12 项资产已下载至 `releases/v1.19.19/`，含 Windows x64 安装包与 ARM64 deb；全部本地哈希已复核） |

### 1.3 演示材料（单一来源）

| 文件 | 说明 |
|---|---|
| `../docs/帮扶管理信息系统介绍.pptx` | 对外演示 PPT（v1.19.16 口径，2026-12-28 生成；v1.19.17/v1.19.18/v1.19.19 未重新生成） |
| `../docs/帮扶管理信息系统介绍-零基础版.pptx` | 零基础版 PPT（同一生成链） |
| `../docs/帮扶管理信息系统-操作培训.pptx` | 操作培训 PPT（同一生成链） |

> PPT 的更新说明见 `../docs/帮扶管理信息系统介绍-更新说明-*.md`；旧 `deliverables/ppt-backup-*` 与 `.scratch/pptx-pre-*` 备份已清理，历史版本可从 git 恢复。

## 2. 最终验证数字（2026-12-30）

- 后端：**17,623** 用例（12 段全量；首轮 11/12 段通过，seg08 因旧测试桩仍 monkeypatch `get_uploads_path` 报 1 failed，改指 `get_runtime_uploads_path` 后重跑 seg08 **2,984 passed**；12 段合计 17,623 passed、0 skipped；57,209 语句、14,888 分支、行 + 分支覆盖率 100%）
- 前端：**365** 测试文件 / **7,882** 用例（12 组 glob 四项 100%）；Electron 测试 **25**
- 质量门禁：快速 **45 PASS / 0 FAIL**；慢门禁 **52 PASS / 1 SKIP / 0 FAIL**（唯一 SKIP 为本机未构建 PyInstaller 冻结包时的既有 `frozen_smoke` 口径，已由实际 Windows/ARM64 构建与发布后校验覆盖）；flake8 / Bandit / 类型债 / 前端 lint 与 type-check 均通过
- API：**896** 个端点 / **55** 个路由模块；Alembic：**84** 个迁移，单 head `unit_key_001`（v1.19.17/v1.19.18 无新增迁移）
- 模块元数据：**127** 张业务表（含 v1.19.16 新建 5 张：`units`/`unit_legacy_map`/`unit_grants`/`audit_logs_v2`/`unit_package_keys`）+ 独立控制面 **9** 张表；P1 待建 2 张（`report_packages`/`report_receipts`）
- 开发库只读核验（2026-12-28）：**129** 张表 = 127 张业务表 + `alembic_version` + `sqlite_stat1`，`alembic_version=unit_key_001`，无缺失模型表（v1.19.15 基线快照为 123 张表，属历史口径）
- CI：最终 PR Checks run `52650029896`（head `4c73673d`）success；Windows x64 构建 run `52652243109` success；ARM64 构建 run `52652242967` success；`Verify Published Release` run `52654033330` / `52655998974` success
- 审计现状：`AuditLogger` 同会话**双写镜像**旧 `audit_logs` + 新 `audit_logs_v2`；旧 6 张日志/审计表定时清理默认冻结（`AUDIT_LEGACY_CLEANUP_FROZEN=True`）；P1 才切流停写旧表
- P1 边界（不得混淆）：v1.19.16 已建 `unit_package_keys` + `unit_key_service`（迁移 `unit_key_001`；私钥只存本机 `runtime_secrets.json`，不入库不入备份；生成/轮换/吊销/验签已交付）。**仍未实现（不得写成现成能力）**：`report_packages`、`report_receipts`、per-admin 离线恢复密钥、三层保留 7 日/4 周/12 月与 3-2-1 运维 SOP。`unit_package_keys` 字段口径评审与现场签认仍待人工完成

## 3. 目录结构说明

| 目录/文件 | 内容 |
|---|---|
| `releases/` | 各版本本地下载产物；当前交付使用 `releases/v1.19.19/`，`releases/v1.19.18/`、`v1.19.17/`、`v1.19.16/`、`v1.19.15/` 为历史保留 |
| `表级去向清单-模板-2026-12-26.{md,csv}` | 130 行表级去向签字模板（逐表负责人/签字待现场填写；已建 5 / P1 待建 2） |
| `对账基线/报告-开发库-20261227.json*` | v1.19.15 基线对账证据（含同名 `.sha256`；123 表，历史口径） |
| `P0样本库预演报告-20261227_093228.md` | v1.19.15 干净树样本库预演报告（历史有效签收报告；v1.19.16 新增表未纳入该次预演，v1.19.17 无新增迁移） |
| `osm-tiles-20261215.rar` / `osm-tiles-20261215/` | 离线地图瓦片当前交付归档与目录；旧版瓦片中间目录已清理 |
| `archify/`、`software-company/` | 架构评估与加固批次说明（历史审计材料） |
| 其余 `*.md` / `*.json` | 历年方案、审计报告与修复记录；按日期命名，`ARCHIVE_INDEX.md` 为归档索引 |
| `../docs/` | 当前有效文档中心（含本版发布说明、部署文档、PPT）；入口见 `../docs/README.md` |

## 4. 清理记录（2026-12-27，历史记录）

本轮释放约 **9.8 GB**（仅清理过期/中间产物，未触碰受保护文件）：

- 早期无效 P0 预演报告：删除 `20261226_172458/172953/182126/191737/195728/204435/212926` 与脏树 `20261227_093733.md`，仅保留干净树最终报告 `P0样本库预演报告-20261227_093228.md`。
- `deliverables/`：删除旧版构建/发布副本（`release-v1.18.26*`、`release-v1.18.29/30`、`release-v1.19.6/7/9`、`v1.18.62~65-windows`、`releases/v1.18.*`）、旧 PPT 备份（`ppt-backup-1.18.25`、`tag-v1.18.26-docs`、`tag-smoke-logs`）及旧瓦片目录（`osm-tiles-20261031/`、`osm-tiles-20261212/`）。保留 `releases/v1.19.15/`、`osm-tiles-20261215.rar` 与 `osm-tiles-20261215/`。
- `.scratch/`：删除 `osm/`（约 1.4 GB 瓦片处理中间件）、`installer-1.19.9/`、`installer-1.19.7/`（各约 1 GB 解包）、`dl11915-x64/`（约 343 MB）、`p0-rehearsal-verify/`、`data-integrity/`、6 个 `pptx-pre-*` 与 `ppt-backup-1197/`、`tmp/`、37 个旧 CI/探针日志文件；旧 `p0-rehearsal/` 沙箱仅保留最终 `20261227_093228/`（文档引用证据）。
- 明确保留：`backend/data/backup-origin.json`、`backend/data/runtime_secrets.json`、`deliverables/osm-tiles-20261215.rar`、核心方案/专章/表级清单/对账证据与全部历史决策文档。
- 2026-12-28 补充：v1.19.16 发布后新增保留 `releases/v1.19.16/`（历史保留，12 项资产），历史清理记录不变。
- 2026-12-29 补充：v1.19.17 发布后新增保留 `releases/v1.19.17/`（历史保留，12 项资产），本地哈希复核 `problems=[]`。
- 2026-12-30 补充：v1.19.18 发布后新增保留 `releases/v1.19.18/`（历史保留，12 项资产）；v1.19.19 发布后新增保留 `releases/v1.19.19/`（当前交付，12 项资产），本地逐文件哈希与 `latest.yml`/`SHA256SUMS*` 复核 `problems=[]`。

归档索引已按清理后目录重新生成（`python scripts/index_deliverables.py`）。

## 5. 质量证据存放约定

- 不在仓库内堆测试日志：门禁与覆盖率结论以 GitHub Actions 运行记录 + Release 说明为准；需要留档时仅写结论摘要到 `CHANGELOG.md` 或本目录文档。
- 最终交付文档中的数字必须与根 `package.json` 版本、代码与 `scripts/check_doc_numbers.py --full` 输出一致。
