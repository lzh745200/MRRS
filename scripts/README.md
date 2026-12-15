# 服务管理脚本

本目录包含用于管理开发服务的便捷脚本。

## Windows 脚本

> **Python 解析（W24）**：PATH 里的裸 `python` 可能指向已删除 / 32 位安装（本机实测
> 指向 `...\Python311-32`），裸调用不可复现甚至会直接失败。所有 .bat 统一通过
> `find-python.bat` 显式解析项目解释器，优先级
> `MRRS_PYTHON` → `backend\.venv\Scripts\python.exe` → `py -3.11`；
> 全部不可用时打印修复指引并 `exit /b 1`。Node 侧等价解析器为
> `scripts/run-python.js`（供 npm 脚本使用：`node scripts/run-python.js --print`）。

### 🐍 find-python.bat - 项目 Python 解析（被其它脚本复用）

- 以 `call "%~dp0find-python.bat"` 方式调用，成功时导出 `PYTHON_EXE`（绝对路径），
  失败时 errorlevel=1；`cleanup.bat` / `dev-setup.bat` / `run-backend.bat` 均复用它。
- 不得使用 `setlocal`（变量需泄漏给调用方）。

### ▶️ run-backend.bat / run-frontend.bat - 单服务启动器

- 由 `start-all.bat` 在独立窗口调用（窗口标题 `后端服务` / `前端服务`，
  `stop-all.bat` 按标题清理）；也可单独双击运行。
- 设置 `MRRS_DRY_RUN=1` 可只打印将要执行的命令（供 CI/自检）。

### 🚀 start-all.bat - 一键启动所有服务

**功能**：
- 自动检测并清理端口冲突（8000, 5173）
- 启动后端服务（FastAPI）
- 启动前端服务（Vite）
- 等待服务就绪
- 自动打开浏览器

> v1.15.5 修复：本脚本此前只等待端口、**从未真正启动后端/前端**（历史改动误删启动行）。
> 现改为调用 `run-backend.bat` / `run-frontend.bat` 各自开窗启动。

**使用方法**：
```bash
# 在项目根目录或 scripts 目录执行
scripts\start-all.bat
```

**注意事项**：
- 会打开两个新的命令行窗口（后端和前端）
- 关闭启动脚本窗口不会停止服务
- 需要在各服务窗口中按 Ctrl+C 停止服务

---

### 🛑 stop-all.bat - 停止所有服务

**功能**：
- 停止后端服务（端口 8000）
- 停止前端服务（端口 5173）
- 清理相关的命令行窗口

**使用方法**：
```bash
scripts\stop-all.bat
```

---

## 常见问题

### Q: 端口被占用怎么办？

**错误信息**：
```
[Errno 10048] error while attempting to bind on address ('127.0.0.1', 8000):
通常每个套接字地址(协议/网络地址/端口)只允许使用一次。
```

**解决方案**：
1. 使用 `stop-all.bat` 清理（会终止后端进程）
2. 或使用 `start-all.bat`（会自动清理）
3. 手动清理：
   ```bash
   netstat -ano | findstr :8000
   taskkill //F //PID <进程ID>
   ```

### Q: 服务启动失败？

**检查清单**：
1. Python 虚拟环境是否已创建？
   ```bash
   cd backend
   python -m venv .venv
   ```

2. 依赖是否已安装？
   ```bash
   cd backend
   .venv\Scripts\activate
   pip install -r requirements.txt
   ```

3. 前端依赖是否已安装？
   ```bash
   cd frontend
   npm install
   ```

4. 数据库是否正常？
   - 检查 `backend/data/rural_revitalization.db` 是否存在
   - 查看 `backend/logs/app.log` 日志

### Q: 如何查看服务日志？

**后端日志**：
- 文件：`backend/logs/app.log`
- 实时查看：在后端服务窗口中查看输出

**前端日志**：
- 浏览器开发者工具（F12）→ Console
- 前端服务窗口中查看 Vite 输出

### Q: 如何完全重启服务？

```bash
# 1. 停止所有服务
scripts\stop-all.bat

# 2. 等待 2-3 秒

# 3. 重新启动
scripts\start-all.bat
```

---

## 开发建议

1. **日常开发**：使用 `start-all.bat` 一键启动
2. **调试后端**：单独运行 `cd backend && .venv\Scripts\python start.py`，前端手动启动
3. **遇到问题**：先用 `stop-all.bat` 停止，再重新启动
4. **端口冲突**：使用 `stop-all.bat` 清理后按 `netstat -ano | findstr :8000` 手动确认

---

## 技术说明

### 端口使用

- **8000**: 后端 FastAPI 服务
- **5173**: 前端 Vite 开发服务器
- **3000**: Electron 主进程（如果启动）

### 进程管理

脚本使用 Windows 的 `netstat` 和 `taskkill` 命令：
- `netstat -ano`: 查看端口占用
- `taskkill //F //PID`: 强制终止进程

### 虚拟环境

后端使用 Python 虚拟环境（`backend\.venv`）：
- 脚本调用：统一经 `find-python.bat` 解析出绝对路径后调用，**不需要**手动激活，
  也不依赖 PATH 里的裸 `python`
- 手动激活（可选）：`backend\.venv\Scripts\activate.bat`
- 退出：`deactivate`

---

## 贡献

如果你发现脚本有问题或有改进建议，请：
1. 查看 `CLAUDE.md` 了解项目结构
2. 提交 Issue 或 Pull Request
3. 联系项目维护者

---

**最后更新**: 2026-10-19（v1.15.5：W24 构建/启动脚本可复现性修复）

## 门禁索引（scripts/run_gates.py，共 44 道）

> 本地一条命令 `python scripts/run_gates.py` 与 CI 同款；`--list` / `--only <名>` / `--json` 便于排查。

| 门禁 | 工作目录 | 命令 | 说明 |
|---|---|---|---|
| `changelog` | `.` | `scripts/check_changelog.py` | 当前版本必须已记录 |
| `doc_numbers` | `.` | `scripts/check_doc_numbers.py --full` | 文档数字与实测一致 |
| `pr_shard_parity` | `.` | `scripts/check_pr_shard_parity.py` | PR 矩阵分片覆盖 1..12 无漏段 |
| `office_formats` | `.` | `scripts/check_office_formats.py` | WPS 导入/导出格式 |
| `menu_alignment` | `.` | `scripts/check_menu_alignment.py` | 菜单单一源 |
| `console_tab` | `.` | `scripts/check_console_tab_mapping.py` | console tab 与组件一致 |
| `hardcoded_styles` | `.` | `scripts/check_hardcoded_styles.py` | 硬编码色棘轮 |
| `stack_alignment` | `backend` | `../scripts/check_stack_alignment.py` | 前后端/库四层对齐 |
| `route_auth` | `backend` | `../scripts/check_route_auth.py` | 路由认证覆盖 |
| `permission_catalog` | `backend` | `../scripts/check_permission_catalog.py` | 动作权限目录：页面/模块/别名/敏感越权一致 |
| `action_coverage` | `backend` | `../scripts/check_action_coverage.py` | 动作守卫覆盖棘轮：已挂守卫路由只增、未覆盖只减、权限码合法 |
| `boundary_crs` | `.` | `scripts/check_boundary_crs.py` | 内置边界坐标系防回归（渲染默认 wgs84 / 前端无二次转换） |
| `type_debt` | `backend` | `../scripts/check_type_debt.py --no-mypy` | 技术债棘轮（本地快速档，不含 mypy） |
| `error_leaks` | `.` | `scripts/check_error_message_leaks.py` | 错误文案不泄技术细节 |
| `raw_sql_fstrings` | `.` | `scripts/check_raw_sql_fstrings.py` | 裸 SQL f-string 豁免理由 |
| `update_log` | `.` | `scripts/check_update_log.py` | 应用内更新日志与 CHANGELOG 一致 |
| `broad_except` | `.` | `scripts/check_broad_except_reasons.py` | noqa: BLE001 必须注明理由（零容忍） |
| `frontend_api_usage` | `.` | `scripts/check_frontend_api_usage.py` | 前端 API 使用率棘轮（防覆盖率虚高） |
| `fk_indexes` | `.` | `scripts/check_fk_indexes.py` | 外键索引棘轮（需 app.models/sqlalchemy，本地请用 backend venv 的 python 跑） |
| `async_service` | `.` | `scripts/check_async_service_usage.py` | 禁止新增 AsyncSession 服务（主链路是同步 Session） |
| `constants_sync` | `.` | `scripts/check_constants_sync.py` | 常量漂移 |
| `css_vars` | `.` | `scripts/check_css_vars.py` | CSS 变量引用 |
| `tokens_sync` | `.` | `scripts/check_tokens_sync.py` | 设计 Token 同步 |
| `migrations` | `.` | `scripts/check_migrations.py` | Alembic 迁移健康 |
| `unused_scope` | `.` | `scripts/check_unused_scope_params.py` | 作用域形参未使用 |
| `userdata_path` | `.` | `scripts/check_userdata_path_consistency.py` | userData 目录口径 |
| `no_print` | `.` | `scripts/check_no_print.py` | 生产代码不得 print（Logger 唯一出口） |
| `dist_size` | `.` | `scripts/check_dist_size.py` | 前端产物体积棘轮 |
| `pagination_cap` | `backend` | `scripts/check_pagination_cap.py --root .` | 分页硬上限 |
| `soft_delete` | `backend` | `scripts/check_soft_delete_usage.py` | 软删除过滤 |
| `no_assert_tests` | `backend` | `scripts/check_no_assert_tests.py` | 零断言测试棘轮 |
| `foreign_keys` | `backend` | `scripts/check_foreign_keys.py` | 外键一致性 |
| `sync_coverage` | `backend` | `scripts/check_sync_coverage.py` | 同步链覆盖 |
| `os_exit` | `backend` | `scripts/check_os_exit.py` | 禁止 os._exit |
| `unbounded_read` | `backend` | `scripts/check_unbounded_read.py` | 禁止无界读取 |
| `upload_endpoints` | `backend` | `scripts/check_upload_endpoints.py` | 上传端点限长 |
| `subprocess_encoding` | `backend` | `scripts/check_subprocess_encoding.py` | 子进程编码 |
| `dir_replace` | `backend` | `scripts/check_dir_replace.py` | 目录替换安全 |
| `scheduler_reg` | `backend` | `scripts/check_scheduler_registration.py` | 定时任务注册 |
| `silent_swallow` | `backend` | `scripts/check_silent_swallow.py` | except Exception 必须留痕或显式豁免（棘轮） |
| `mojibake` | `.` | `scripts/scan_mojibake.py --check` | 乱码/NUL/非 UTF-8 |
| `pragma_reasons` | `.` | `scripts/check_pragma_reasons.py --diff-base auto --allow-missing-base --max-bare 0` | pragma 豁免必须写理由 |
| `migration_evidence` | `.` | `scripts/check_migration_self_evidence.py` | 会改 schema 的迁移必须自带旧库自证测试 |
| `package_contract` | `backend` | `scripts/check_package_contract.py` | 数据包 manifest 字段契约棘轮（删字段/改类型/改必填即红） |
