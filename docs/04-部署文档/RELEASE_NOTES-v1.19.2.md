# v1.19.2 发布说明

发布日期：2026-12-06

主题：全量审计修复、仓库清理与供应链加固。本版为 v1.19.1 的修复版，**无数据库结构变更**，
可直接覆盖安装；上一次正式发布为 v1.19.1。

## 本版重点

### 一、质量门禁与测试可信度

- **门禁失效修复（重要）**：CI `stack-alignment` 作业此前只装运行时依赖、没有 pytest，
  `pytest --collect-only` 失败后文档数字门禁打印“[skip] 实测不可得”并通过——“后端用例数”
  断言在 CI 从未真正生效。现改为 `--full` 下 fail-closed 并打印失败原因，作业补装
  `requirements-dev.txt`；CI 日志已实证 `[ok] 后端测试用例数: 16247`。
- **测试污染**：6 个用例改用 `monkeypatch.setitem` 替换 `sys.modules` 模块（原 `finally: pop`
  会删掉真实模块，后续用例拿到全新实例，历史上造成偶发失败）。
- **隔离守卫假阳性**：守卫跳过 `monkeypatch` 已登记的键，按其自身建议改完不再误报。
- **无效断言**：5 个用例此前写 computed（被 Vue 丢弃）且无断言，改为通过路由参数进入
  目标分支并补齐断言。

### 二、运行期告警与依赖安全

- `AdminDashboard.vue` 图标改 `markRaw`，消除 736 次“Component that was made a reactive object”。
- 升级 `dompurify` 3.4.17 → **3.5.1**，修复两条高危 mXSS 绕过
  （GHSA-qm7q-q8h9-jg8q / GHSA-hrxw-jjj6-2g2j）；`npm audit --omit=dev --audit-level=high` 归零。

### 三、仓库清理

- 删除 `scripts/archive/`（24 个已归档的一次性迁移/修复脚本）、`scripts/poll_ci_once.py`、
  `backend/tests/unit/_debug_task.py`（未被 pytest 收集且无引用）。
- 删除 `docs/ppt-1.18.39/`、`docs/ppt-1.18.48/` 旧版本更新说明 PPT 快照，并同步
  `docs/INDEX.md`、`项目文件结构说明.md`、`.flake8` 与 CI flake8 步骤。

## 升级与兼容

- 无 Alembic 迁移，无配置项新增；直接覆盖安装或增量更新即可。
- 仓库结构变化仅涉及脚本与历史文档，不影响安装包内容与运行期行为。

## 安装包（GitHub Release 资产）

- **Windows x64**：`MRRS-Setup-1.19.2-x64.exe`（NSIS，含 `latest.yml` / `.blockmap`）
- **Linux ARM64（麒麟）**：`MRRS-Setup-1.19.2-arm64.deb` 与 standalone
  `assistance-management-system_1.19.2_arm64.deb`
- 校验：同目录 `SHA256SUMS-*` 文件

## 验证口径

- 后端 **16,247** 用例（本地 6 段独立进程实测，0 failed / 0 skipped / 0 rerun）；
- 行覆盖率 **100.00%**（50,395/50,395）、分支 **100.00%**（12,904/12,904，0 partial）；
- 前端 **353** 文件 / **7,660** 用例；Electron **23** 用例；静态门禁 **42/42**；
- `lint`、`static-analysis`、`security`、`e2e-test`、`windows-smoke`、`stack-alignment`、
  `upgrade-rehearsal` 全部通过。
