# 系统管理控制台信息架构整合设计（v1.18.68）

- 状态：待确认（设计稿，不含实现）
- 日期：2026-11-29
- 范围：`系统管理` 下 6 个聚合页（组织与权限、安全与审计、运维与监控、备份与存储、系统设置、关于与反馈）的菜单、入口、页面归并与旧链接兼容
- 不涉及：账号开通包格式与密码学、RBAC 数据模型重写、数据库结构变更

## 1. 背景

当前系统管理采用“板块 → console 聚合页 → 左侧分组 → Tab”的结构。实际使用中出现四类问题：

1. **同一能力拆成多个入口**：角色管理 / 权限包管理 / 用户与角色；单位授权配置 / 导入授权包；系统总览 / 健康检查；密钥管理 / 加密设置。
2. **只读页占用导航**：`菜单管理` 页面自己写明“单机版菜单由路由配置自动生成，无需动态管理”，没有任何写操作。
3. **功能放错板块**：`数据分级` 实际是热/温/冷数据归档，却放在“密钥与加密”；`账号开通包` 是账号开通能力，却放在“运维与监控 → 其他”。
4. **空态/统计口径不清**：组织树为空与组织树加载失败共用同一条警告；审计列表出现“登录失败”，但“失败操作”统计为 0。

目标不是减少功能，而是让用户在一个地方找到一类事，并让旧链接、旧权限包继续有效。

## 2. 目标与非目标

### 2.1 目标

- 系统管理 Tab 从 31 个降到 26 个；组织与权限 7→5、安全与审计 6→4、运维与监控 8→6。
- 删除只读的“菜单管理”入口；页面能力不丢失。
- 将“角色管理”并入“权限包”，改名为“权限包角色”，避免与 `users.role` 混淆。
- 将“单位授权配置 + 导入授权包”合并为“单位授权”，内含“授权矩阵 / 导入授权包”。
- 将“系统总览 + 健康检查”合并为“系统健康”，内含“总览 / 体检详情”。
- 将“密钥管理 + 加密设置”合并为“加密与密钥”，内含“密钥轮换 / 数据库加密”。
- 将“账号开通包”移到组织与权限；将“数据分级”移到备份与存储并改名“数据归档”。
- 旧 URL 全部可访问（重定向到新位置），旧权限包/`allowed_menus` 中的 key 继续生效。
- 修复单位授权空态；明确审计统计口径。

### 2.2 非目标

- 不合并 `rbac_roles` / `rbac_user_roles` 与 `users.role` 的数据模型。
- 不改变账号开通包的签发、验签、指纹信任逻辑。
- 不重做视觉样式；不引入新的设计 Token。
- 不做数据库迁移；旧权限 key 通过运行时别名兼容，不批量改写用户数据。
- 不改变后端接口路径与权限判定语义（除菜单别名过滤与审计统计字段）。

### 2.3 反目标

- 为了少几个入口而让旧书签 404。
- 为了让页面“合并”而复制业务逻辑，形成两份实现。
- 合并后一个页面堆到需要长时间滚动，或嵌套两层页面头部。
- 删除入口但保留死路由/死组件，导致门禁与测试继续维护空壳。

## 3. 方案对比

### 方案 A：只整理导航，不合并页面

只改后端菜单 label、分组和排序；删除 `菜单管理`；移动 `账号开通包`、`数据分级`。
优点：改动最小、1 天内可完成、权限零风险。
缺点：用户仍会看到“角色管理 / 权限包管理”“总览 / 健康检查”“密钥 / 加密设置”多入口，核心困惑没有解决。

### 方案 B：中度合并（推荐）

保留现有页面能力与数据模型，用“一个入口 + 页内子 Tab”的方式合并 4 组重复入口；删除只读页；修正 2 个错位页；旧路由重定向；旧权限 key 通过别名映射到新入口。
优点：入口明显减少、命名清晰、风险可控；不触碰权限数据模型。
缺点：需要抽取 4 个容器页、改造 8 个页面为可嵌入面板；需要处理权限别名与深链兼容。

### 方案 C：重做“权限中心”

把组织、用户、系统角色、RBAC 角色、权限包、单位授权、账号包做成一个带二级导航的工作台，甚至重做数据模型。
优点：概念最统一。
缺点：工作量大、回归面广，容易影响已交付的账号包与权限包链路；本次不选。

**结论：采用方案 B。** 先按“容器页 + 子 Tab”合并入口；RBAC 与权限包的底层表保持独立，只在 UI 与菜单层收口。

## 4. 目标信息架构

### 4.1 组织与权限（5 个 Tab）

| key | 新标签 | 页面/容器 | 子 Tab | 说明 |
|---|---|---|---|---|
| `users-orgs` | 用户与系统角色 | `UserManagement.vue` | — | 账号、系统角色（4 类）、组织、数据范围、权限包绑定 |
| `system-permission-packs` | 权限包 | 新 `PermissionCenter.vue` | `packs`（权限包）/ `roles`（权限包角色） | 合并权限包管理与 RBAC 角色管理 |
| `organizations` | 组织机构 | `organization/List.vue` | — | 组织树与 6 位区划码 |
| `system-org-grant` | 单位授权 | 新 `OrgGrantCenter.vue` | `matrix`（授权矩阵）/ `import`（导入授权包） | 合并配置与导入 |
| `account-packages` | 账号开通包 | `AccountPackage.vue` | — | 从运维与监控迁入 |

### 4.2 安全与审计（4 个 Tab）

| key | 新标签 | 页面/容器 | 子 Tab | 说明 |
|---|---|---|---|---|
| `audit` | 审计日志 | `AuditManagement.vue` | 页内已有 操作审计/登录日志/安全告警 | 原“安全审计”改名 |
| `zero-trust` | 零信任 | `ZeroTrust.vue` | — | 策略与状态 |
| `machine-code` | 机器码管理 | `MachineCodeManagement.vue` | — | 机器码/通行码绑定 |
| `secrets` | 加密与密钥 | 新 `CryptoCenter.vue` | `keys`（密钥轮换）/ `database`（数据库加密） | 合并密钥管理与加密设置 |

### 4.3 运维与监控（6 个 Tab）

| key | 新标签 | 页面/容器 | 子 Tab | 说明 |
|---|---|---|---|---|
| `system-overview` | 系统健康 | 新 `HealthCenter.vue` | `overview`（总览）/ `check`（体检详情） | 合并系统总览与健康检查 |
| `monitor` | 系统监控 | `MonitoringDashboard.vue` | — | 实时指标 |
| `cache` | 缓存管理 | `CacheManagement.vue` | — | 缓存统计/清理 |
| `tasks` | 后台任务 | `TaskManager.vue` | — | 定时/异步任务 |
| `error-reports` | 错误上报 | `ErrorReports.vue` | — | 前后端错误 |
| `environment` | 运行环境 | `EnvCheck.vue` | — | 依赖与路径检查 |

### 4.4 备份与存储（5 个 Tab）

`backup`、`chunked-upload`、`map-tiles`、`control-package` 保持不变；新增 `data-tier`（数据归档，从安全与审计迁入，仅换父 console，key/path 不变）。

### 4.5 系统设置 / 关于与反馈

保持不变：`config-package`、`update-logs`；`about`、`feedback`、`help`、`admin-dashboard`。

## 5. 旧入口 → 新位置映射

| 旧 key / 路径 | 新位置 | 处理 |
|---|---|---|
| `roles` / `/system/roles` | `system-permission-packs` 的 `roles` 子 Tab | 旧路由重定向；key 作为别名 |
| `menus` / `/system/menus` | 删除 | 旧路由重定向到权限包；key 保留为 legacy |
| `system-grant-import` / `/system/grant-import` | `system-org-grant` 的 `import` 子 Tab | 重定向；key 作为别名 |
| `health-check` / `/system/health-check` | `system-overview` 的 `check` 子 Tab | 重定向；key 作为别名 |
| `encryption` / `/system/encryption` | `secrets` 的 `database` 子 Tab | 重定向；key 作为别名 |
| `account-packages` / `/system/account-packages` | 组织与权限 `account-packages` | 仅换父 console；key/path 不变 |
| `data-tier` / `/system/data-tier` | 备份与存储 `data-tier` | 仅换父 console；key/path 不变 |
| `system-permission-packs` / `/system/permission-packs` | 权限包（默认 `packs`） | 保持 key；路由可保留为容器页 |
| `system-org-grant` / `/system/org-grant` | 单位授权（默认 `matrix`） | 保持 key |
| `system-overview` / `/system/overview` | 系统健康（默认 `overview`） | 保持 key |
| `secrets` / `/system/secrets` | 加密与密钥（默认 `keys`） | 保持 key |

重定向统一带 `?tab=<canonical>&sub=<sub>`，例如：

- `/system/roles` → `/system/console/org?tab=system-permission-packs&sub=roles`
- `/system/grant-import` → `/system/console/org?tab=system-org-grant&sub=import`
- `/system/health-check` → `/system/console/ops?tab=system-overview&sub=check`
- `/system/encryption` → `/system/console/security?tab=secrets&sub=database`
- `/system/menus` → `/system/console/org?tab=system-permission-packs`

## 6. 前端组件设计

### 6.1 容器页

新增 4 个容器页，均放在 `frontend/src/views/system/consoles/`：

- `PermissionCenter.vue`
- `OrgGrantCenter.vue`
- `HealthCenter.vue`
- `CryptoCenter.vue`

容器页职责：

- 用 `el-tabs` 呈现子 Tab；当前子 Tab 由 `route.query.sub` 决定，缺省回退第一个。
- 只做布局与子 Tab 切换，不复制业务逻辑。
- 子 Tab 切换用 `router.replace` 更新 `sub`，保留 `tab` 与其它 query。
- 提供 `data-testid="<container>-sub-<key>"` 便于测试。

### 6.2 子页面“可嵌入”改造

现有页面增加 `embedded?: boolean` prop（默认 `false`）：

- `PermissionPacks.vue`、`Role.vue`、`SettingsOverview.vue`、`SecretsManagement.vue`、`EncryptionSettings.vue`：`embedded=true` 时隐藏自身 `PageHeader` 与外层页面 padding，只渲染内容。
- `OrgGrant.vue`、`GrantImport.vue`：`embedded=true` 时隐藏卡片 header 中的重复标题，仅保留操作区与说明。
- `HealthCheck.vue`：`embedded=true` 时保留体检按钮与结果，隐藏大标题装饰区，避免与容器页标题重复。

独立路由（旧深链）仍可渲染 `embedded=false` 的完整页面；但本设计建议旧路由直接重定向到 console，独立页面只作为容器页的子面板存在，避免维护两套布局。

### 6.3 `SystemConsole.vue`

- `TAB_COMPONENTS` 更新：移除 `roles`、`menus`、`system-grant-import`、`health-check`、`encryption`；`system-permission-packs` 指向 `PermissionCenter`，`system-org-grant` 指向 `OrgGrantCenter`，`system-overview` 指向 `HealthCenter`，`secrets` 指向 `CryptoCenter`。
- `TAB_LAYOUT` 更新分组与标签；保留“其他”兜底，防止后端新增 tab 静默消失。
- 当期 Tab 切换逻辑不变，仍以 `?tab=` 为唯一来源。

### 6.4 主题与布局

- 容器页不新增颜色；只复用现有 `--color-*`、`--radius-*`、`--shadow-*` Token。
- 子 Tab 使用 Element Plus `el-tabs`，不新写一套左侧导航。
- 窄屏 ≤992px 时容器页子 Tab 横向滚动，避免挤压内容。

## 7. 后端菜单设计

### 7.1 `backend/app/api/v1/menus.py`

- 从对应 console 的 `tabs` 中移除：`roles`、`menus`、`system-grant-import`、`health-check`、`encryption`。
- 给保留的 canonical tab 增加 `aliases` 字段：
  - `system-permission-packs`: `["roles", "menus"]`
  - `system-org-grant`: `["system-grant-import"]`
  - `system-overview`: `["health-check"]`
  - `secrets`: `["encryption"]`
- 移动 `account-packages` 到 `system-console-org` 的 tabs；移动 `data-tier` 到 `system-console-storage` 的 tabs；key/path/roles 不变。
- 更新标签：
  - `users-orgs` → 用户与系统角色
  - `system-permission-packs` → 权限包
  - `system-org-grant` → 单位授权
  - `audit` → 审计日志
  - `secrets` → 加密与密钥
  - `system-overview` → 系统健康
  - `data-tier` → 数据归档
- 新增 legacy 定义（`section=None`、`kind="page"`、`path=None`、`legacy=True`）：`roles`、`menus`、`system-grant-import`、`health-check`、`encryption`。保证权限包与历史 `allowed_menus` 里的 key 仍合法，且不出现在导航。

### 7.2 别名过滤

`_filter_entry()` 的 console 分支改为：

```python
def _allowed(key, aliases, allowed_keys):
    return key in allowed_keys or any(a in allowed_keys for a in aliases or ())

console_allowed = _allowed(entry["key"], entry.get("aliases"), allowed_keys)
tabs = [
    tab for tab in entry.get("tabs") or []
    if console_allowed or _allowed(tab["key"], tab.get("aliases"), allowed_keys)
]
```

语义：

- 用户只有旧 key `roles` 时，`system-permission-packs` 仍会下发，`flat_keys` 含 canonical key，前端 `canAccessMenu` 通过。
- 权限面板仍只展示 canonical key；旧权限包不需要改写。
- 超级管理员路径不变（`allowed_keys=None`，全量下发）。

`_tab_payload` 不需要把 `aliases` 下发前端；别名只用于服务端过滤。

### 7.3 门禁

- `scripts/check_menu_alignment.py`：规则 A 要求非 legacy 的 `path` 可解析；legacy 的 `path=None` 不参与。规则 B 的 `meta.menuKey` 必须仍能找到 canonical key。
- `scripts/check_console_tab_mapping.py`：更新后端 tab key ↔ 前端 `TAB_COMPONENTS` 双向一致。
- `scripts/check_doc_numbers.py`：菜单 key 数量变化若被统计，需同步文档数字。
- `scripts/check_route_auth.py`：本轮不新增/删除 API 端点，预计不变。

## 8. 路由设计

保留旧路径，但改为重定向；避免同一页面两套入口：

| 旧路径 | 重定向 |
|---|---|
| `/system/roles` | `/system/console/org?tab=system-permission-packs&sub=roles` |
| `/system/menus` | `/system/console/org?tab=system-permission-packs` |
| `/system/grant-import` | `/system/console/org?tab=system-org-grant&sub=import` |
| `/system/health-check` | `/system/console/ops?tab=system-overview&sub=check` |
| `/system/encryption` | `/system/console/security?tab=secrets&sub=database` |
| `/system/account-packages` | `/system/console/org?tab=account-packages` |
| `/system/data-tier` | `/system/console/storage?tab=data-tier` |
| `/system/permission-packs` | 保留为 `PermissionCenter`（默认 `packs`） |
| `/system/org-grant` | 保留为 `OrgGrantCenter`（默认 `matrix`） |
| `/system/overview` | 保留为 `HealthCenter`（默认 `overview`） |
| `/system/secrets` | 保留为 `CryptoCenter`（默认 `keys`） |

说明：

- 重定向路由不声明 `meta.menuKey`，避免守卫在跳转前做一次旧 key 判断；目标 console 会按 canonical key 判定。
- 旧 key 的权限兼容由后端别名过滤保证；前端不额外做 key 映射。
- 保留 `/system/permission-packs` 等 canonical 路由作为容器页的深链；从菜单点击时仍走 `?tab`，两条路径最终都渲染同一个容器。

## 9. 空态与统计修复

### 9.1 单位授权空态

`OrgGrant.vue` 当前把“树为空”与“请求失败”都置为 `treeLoadFailed`。改为：

- `treeError`：仅请求失败/解析失败时为真，显示“加载失败，可手工输入 ID”。
- `treeEmpty`：请求成功但数组为空时显示“尚未创建组织”，并提供“去创建组织”按钮，跳转 `/organization`。
- 手工输入 ID 仍仅在 `treeError` 时作为兜底显示；`treeEmpty` 时引导先建组织。
- 选择组织后加载矩阵；未选组织时按钮保持禁用。

### 9.2 审计统计口径

当前“失败操作”只统计 `audit_logs.status in (failed/failure/error)`；登录失败通常在登录尝试/安全告警链路。为避免同屏矛盾：

- 卡片标签改为“业务失败”，tooltip 说明“仅统计业务操作审计；登录失败见登录日志/安全告警”。
- 若后端愿意扩展，可在 `/audit/stats` 增加 `failed_logins` 字段，前端在卡片下方显示“登录失败 N”，与列表口径对齐。该字段为新增字段，不破坏现有契约。
- 排查统计缓存：`get_audit_stats` 若有缓存，登录失败写入后应失效，避免“列表已失败、卡片仍 0”。

### 9.3 系统自检提醒

系统总览的“提醒 2 项”来自签名公钥/信任锚类配置提醒。前端在提醒项旁增加“这是什么”链接，跳转到对应配置页（加密与密钥 / 单位授权 / 配置包），避免管理员误判为故障。

## 10. 测试与验收

### 10.1 后端

- 菜单定义单测：canonical tabs 数量、aliases 字段、legacy keys 存在且无重复。
- `_filter_entry` 别名测试：
  - 只有 `roles` → `system-permission-packs` 出现且含 `roles` 子 Tab 的语义（服务端只下发 canonical tab，前端子 Tab 由 query 决定）。
  - 只有 `menus` → 仍能看到权限包入口，但不再有菜单管理页。
  - 只有 `health-check` → 系统健康入口出现。
- `/menus/accessible` v2 快照：普通用户、admin、super_admin 三种视角。
- `/menus/all` 不含已删除 tab key；`flat_keys` 不含旧 key。
- 权限包 roundtrip：含旧 key 的 v1.0 包导入后，用户仍能进入合并后的入口。
- `check_menu_alignment`、`check_console_tab_mapping`、`check_stack_alignment`、`check_route_auth`、覆盖率 100%。

### 10.2 前端

- `SystemConsole`：新 TAB_COMPONENTS 映射；未知 key 落“其他”；`?tab=`/`?sub=` 刷新保持。
- 4 个容器页：默认子 Tab、切换后 query 更新、直接访问 `?sub=roles` 等深链。
- 旧路由重定向：`/system/roles`、`/system/menus`、`/system/grant-import`、`/system/health-check`、`/system/encryption` 均跳到正确 console + tab + sub。
- 旧 key 权限用户：只给 `roles` 的用户能看到权限包入口；只给 `health-check` 的用户能看到系统健康。
- 单位授权空态/错误态/手工 ID 三种分支。
- 审计卡片文案与 tooltip；如增加 `failed_logins`，补接口 mock。
- 嵌入页面不出现双重 `PageHeader`；窄屏子 Tab 横向滚动。

### 10.3 手工验收

1. 用 1.18.68 安装包覆盖安装，`/health` 版本正确。
2. 超管登录，依次打开 6 个 console，确认 Tab 数量与目标 IA 一致。
3. 逐个访问第 5 节旧路径，确认重定向且页面正确。
4. 建一个只有 `roles`、没有 `system-permission-packs` 的测试用户，确认仍能进入权限包 → 权限包角色。
5. 建一个只有 `health-check` 的用户，确认能看到系统健康。
6. 单位授权：空库时显示“去创建组织”；建组织后可加载矩阵；导出/导入授权包链路不回归。
7. 账号开通包：从组织与权限进入，`can-issue=true` 可签发；旧路径 `/system/account-packages` 重定向正确。
8. 数据归档：从备份与存储进入，旧路径重定向正确。

## 11. 版本与发布

- 版本：`1.18.68`（菜单/路由/页面结构调整，属于用户可见变更）。
- 更新：`CHANGELOG.md`、`docs/04-部署文档/RELEASE_NOTES-v1.18.68.md`、`README.md`/`CLAUDE.md` 中系统管理 Tab 数量与菜单说明、`docs/INDEX.md`（如引用）。
- PPT：仅更新涉及系统管理菜单/权限的页（介绍版角色/权限页、培训版权限包页），把“角色管理/菜单管理/密钥管理”等旧入口改为新名称；不重做整套 PPT。
- 安装包：CI `build-windows.yml` 构建 `MRRS-Setup-1.18.68-x64.exe`，覆盖安装后按 10.3 验收。
- 回滚：保留旧路由重定向与旧 key 别名；如出现权限问题，可先回退前端菜单版本，后端别名逻辑可独立保留。

## 12. 风险与缓解

| 风险 | 缓解 |
|---|---|
| 旧 key 用户看不到合并入口 | `_filter_entry` 别名 + 定向测试（roles/menus/health-check/encryption） |
| 旧书签 404 | 所有旧路径保留 redirect；E2E 覆盖 |
| 合并页出现双头部/双 padding | `embedded` prop + 视觉回归；容器页只负责 tabs |
| 子 Tab 与 console `?tab` 冲突 | 子 Tab 用独立的 `?sub`，容器页只读写 `sub` |
| 权限包面板出现旧 key 造成孤儿 | `/menus/all` 只下发 canonical；旧包通过别名生效，不写入新包 |
| 菜单门禁误报 | 同步更新 `check_menu_alignment`/`check_console_tab_mapping` 的基线与单测 |
| 审计统计仍不一致 | 先改文案；再排查缓存/口径；必要时新增 `failed_logins` |
| 安装包体积/构建失败 | 复用 CI 构建；本地 NSIS 问题不作为发布路径 |

## 13. 已做的决定（可在评审时推翻）

1. 采用方案 B，不做权限中心大重构。
2. RBAC 角色与权限包只在 UI 层合并，底层表不动。
3. 删除“菜单管理”入口，保留 `menus` legacy key。
4. `账号开通包` 移到组织与权限；`数据分级` 移到备份与存储并改名“数据归档”。
5. 旧 key 用别名兼容，不做数据迁移。
6. 旧 URL 全部重定向，不保留两套独立页面。
7. 本次只出设计稿，不改代码；确认后再进入实现计划。

## 14. 待确认

1. 是否同意删除“菜单管理”入口（只保留重定向与 legacy key）？
2. 是否同意把“角色管理”并入“权限包”，命名为“权限包角色”？
3. 是否同意“系统总览 + 健康检查”合并为“系统健康”？
4. 是否同意“密钥管理 + 加密设置”合并为“加密与密钥”？
5. 是否接受分两阶段交付：
   - 阶段 1（1.18.68）：导航/命名/移动/删除菜单管理 + 空态与文案修复；
   - 阶段 2（1.18.69）：4 个容器页合并、旧 key 别名、旧路由重定向。
   还是希望两阶段合并到 1.18.68 一次交付？
