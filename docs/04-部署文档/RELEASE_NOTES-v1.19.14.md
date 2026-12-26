# v1.19.14 发布说明（2026-12-26）

> 安全版本：写守卫按单位灰度、影子期可观测与紧急回退、动作守卫权威映射、
> 读接口对象级权限回归。**默认仍为不拦截态**（写守卫 `off`、动作守卫 `shadow`、
> 读守卫 `off`），现场按单位灰度启用；不包含组件拆分与地图资产变更。

## 一、写守卫按单位灰度与矩阵启停管控

- 新增 `POST /api/v1/org-grants/{org_id}/active` 停用/恢复单位授权矩阵。停用后
  该单位 `matrix.active=False`，写守卫回落 legacy（等同绕过写守卫），因此：
  - **仅超级管理员**可操作，普通管理员调用返回 403；
  - 必须携带 `X-Confirm-Password` 二次确认（缺失 428、口令错误 400）；
  - 操作写入 `work_log` 与 `AuditLogger`（事件 `grant_matrix_toggle`）。
- 停用标记保存在 `system_configs` 的 `org_grant_suspended:<org_id>=1`，不改表结构、
  无新增迁移；`GET /org-grants/{id}` 增加 `suspended` 字段，区分“未下发”与“被超管停用”。
- `PUT /org-grants/{id}` 拒绝空矩阵，避免普通管理员用清空矩阵变相停用或锁死单位。
- 灰度方式：全局 `GRANT_GUARD_MODE` 保持 `off`（或先 `shadow` 观察），按单位激活
  授权矩阵进入约束范围；未激活矩阵的单位行为与升级前一致。

## 二、影子期可观测与紧急回退

- 新增 `core/guard_metrics`：写守卫、动作守卫、读守卫每次裁决记录结构化
  `guard_decision` 日志与计数，字段白名单为「用户、角色、单位、方法、路由模板、
  模块、是否本应拦截」，**不记录**口令、令牌、请求正文；`by_route`/`by_module` 有界。
- 新增 `GET /api/v1/system/metrics/guards`（管理员）：返回三守卫快照、当前模式、
  紧急回退状态以及 401/403 状态计数，便于判断 `would_block` 分布与上线后 401/403
  是否异常突增。
- 环境级紧急回退开关：`GUARD_EMERGENCY_DISABLED=true` 时 grant / action / read
  三守卫一律降级为 `off`，无需改代码或改库即可回退。
- 默认 shadow 放行的动作守卫不输出 WARNING 刷屏（`log=False`），仅累计指标。

## 三、统一判定入口与动作守卫权威映射

- `write_route_map` 新增 `ROUTE_MODULE_OVERRIDES`（路由别名覆盖）、
  `READ_ONLY_POST_ROUTES`（查询/预检/校验/预览/试运行类只读 POST 显式分类）、
  `resolve_module_for_request`（优先命中路由模板而非原始 URL 前缀）与 `is_read_only_post`；
  写守卫改用路由模板判定并跳过只读 POST，覆盖路由别名、批量接口与导出接口。
- `core/action_guard_map`：模块 `edit` 默认只推导 `write`；`delete` 仅对白名单业务
  数据模块开放；`manage_roles` 永不由矩阵推导（必须显式 RBAC 授权）。
  `effective_permission_service` 改用该映射，替换原先三件套机械展开。
- 只读影响范围脚本：`python scripts/report_grant_matrix_scope.py --db <库路径> [--json]`
  以只读方式打开 SQLite，输出当前激活矩阵单位清单、模块级别、非超管活跃用户数与
  enforce 预计被拦模块；与 `get_grant_matrix_for_org` 同口径（上级链合并、截断与
  环检测、超管停用排除）。

## 四、读接口对象级权限

- 不给全部 GET 增加矩阵守卫；导出、下载、预览、异步任务结果与按 ID 查询的敏感详情
  检查对象级数据权限，新增真实 `TestClient` + 内存库回归用例：
  - 用户详情、组织详情、住户详情、审计日志详情按所属组织收口（跨组织 403/404）；
  - 异步导出任务状态与下载仅任务所有者或超管（跨用户 403）；
  - 备份下载/预览与 PII 密钥状态仅超管/管理员（403）；
  - 财务对象跨组织访问按既有口径拒绝。

## 五、试点验证与指标（阶段 3）

- 自动化真实 HTTP 试点（`test_write_guard_pilot_r11914.py`）覆盖：
  - 正例：`villages=edit` 单位业务员写 `/api/v1/supported-villages` 不被 403；
  - 反例：`projects=view` 写 `/api/v1/projects` 返回 403 并带中文原因；
  - 只读 POST：报表筛选/分析查询在 enforce 下不被误拦；
  - 单位切换：超管停用矩阵后该单位绕过守卫，恢复后重新拦截；普通管理员停用被拒；
  - 紧急回退：`GUARD_EMERGENCY_DISABLED=true` 时即使 `GRANT_GUARD_MODE=enforce` 也放行；
  - 影子指标：shadow 模式记录 `would_block` 而不拦截。
- 实际运行记录、影响范围脚本输出与指标字段样例见
  `docs/04-部署文档/阶段3试点验证记录-v1.19.14.md`。

## 六、测试与验证

- 新增/扩充：`test_grant_matrix_active_r11914.py`（15 例）、
  `test_guard_observability_r11914.py`（22 例）、`test_write_guard_pilot_r11914.py`
  （9 例）、`test_read_object_permission_r11914.py`（10 例）、`test_action_guard_deps.py`
  扩充；后端 **17,193** 用例、前端 **355** 文件 / **7,795** 用例、CI PR Checks
  （lint / static-analysis / stack-alignment / security / e2e / windows-smoke /
  upgrade-rehearsal）通过；详见本次 Release 页面与 CI 结果。
- 版本 1.19.14 已由 `scripts/sync-version.js` 同步到各打包配置、应用内更新日志与
  `version.json`；更新日志和文档数字门禁通过。

## 七、升级与回退

1. 升级前在应用内创建并下载一份当前数据备份，保存到独立介质。
2. 使用 GitHub Release 的 Windows x64 安装包或麒麟 ARM64 安装包覆盖安装；原数据目录
   保留。首次启动后确认关于页版本为 **1.19.14**。
3. 升级后默认行为与 v1.19.13 一致（不拦截）。需要试点时：先用只读脚本确认激活矩阵
   单位与预计影响范围，再设置 `GRANT_GUARD_MODE=shadow` 观察指标，最后对试点单位
   启用 `enforce`；动作守卫错峰后再切，出现异常可设 `GUARD_EMERGENCY_DISABLED=true`
   立即回退。
4. 回退到 v1.19.13 不会改变数据结构（本版无新增迁移）；停用标记保存在
   `system_configs`，旧版忽略该键，不影响旧版行为。
