/**
 * 动作权限目录（前端侧最小常量）。
 *
 * 与后端 `backend/app/core/permission_catalog.py` 的 `SINGULAR_TARGET` 对齐：
 * 页面/模块 key 一律用规范码（`villages:read`），旧的单数前缀（`village:read`）
 * 只在读取存量数据时归一到规范码，写入只落规范码。
 */
export interface PermissionModuleDefinition {
  module: string
  label: string
}

/** 权限配置面板展示的 11 个模块（key = 后端动作目录的规范 key）。 */
export const PERMISSION_MODULE_DEFINITIONS: readonly PermissionModuleDefinition[] = [
  { module: 'users-orgs', label: '用户管理' },
  { module: 'villages', label: '帮扶村管理' },
  { module: 'projects', label: '项目管理' },
  { module: 'funds', label: '经费管理' },
  { module: 'policies', label: '政策管理' },
  { module: 'schools', label: '学校管理' },
  { module: 'organizations', label: '组织管理' },
  { module: 'analytics', label: '数据分析' },
  { module: 'audit', label: '审计日志' },
  { module: 'backup', label: '备份管理' },
  { module: 'system', label: '系统设置' },
]

/** 旧单数前缀 → 规范 key（与后端 SINGULAR_TARGET 一致）。 */
export const LEGACY_PERMISSION_PREFIX: Readonly<Record<string, string>> = {
  user: 'users-orgs',
  village: 'villages',
  project: 'projects',
  fund: 'funds',
  policy: 'policies',
  school: 'schools',
  org: 'organizations',
  analytics: 'analytics',
  audit: 'audit',
  backup: 'backup',
  system: 'system',
}

/**
 * 业务数据模块：旧 `data:*` 通配在本面板只展开到这 6 个可写模块。
 *
 * 与后端 `permission_catalog.DATA_ALIAS_KEYS` 的交集一致（villages / projects /
 * funds / policies / schools / analytics）；绝不包含用户、组织、角色、审计、备份、
 * 系统等敏感模块（后端 `data:view` 也不含这些）。
 */
const DATA_ALIAS_MODULES = [
  'villages',
  'projects',
  'funds',
  'policies',
  'schools',
  'analytics',
] as const

/**
 * 旧粗粒度动作码 → 规范动作码（与后端 `LEGACY_ACTION_ALIAS` 17 条对齐）。
 *
 * 这些旧码只应存在于存量配置：读取时展开为规范模块动作，写入时只落规范码。
 * `data:view` 额外保留报表只读（report-export / report-templates），`data:export`
 * 只映射报表导出写（不能因此获得数据编辑权），避免保存时静默丢权。
 */
export const LEGACY_ACTION_ALIAS: Readonly<Record<string, readonly string[]>> = {
  // 系统类
  'system:manage': ['system:read', 'system:write', 'system:delete'],
  'user:manage': ['users-orgs:read', 'users-orgs:write', 'users-orgs:delete'],
  'org:manage': ['organizations:read', 'organizations:write', 'organizations:delete'],
  'role:manage': ['roles:read', 'roles:write', 'roles:delete'],
  // 数据类（单数前缀 → 复数页面）
  'village:manage': ['villages:read', 'villages:write', 'villages:delete'],
  'project:manage': ['projects:read', 'projects:write', 'projects:delete'],
  'fund:manage': ['funds:read', 'funds:write', 'funds:delete'],
  'report:manage': [
    'report-templates:read',
    'report-templates:write',
    'report-templates:delete',
    'report-export:read',
    'report-export:write',
    'report-export:delete',
  ],
  // 跨模块操作类：只展开到数据模块，绝不扫 system/roles/users-orgs
  'data:view': [
    ...DATA_ALIAS_MODULES.map((module) => `${module}:read`),
    'report-export:read',
    'report-templates:read',
  ],
  'data:create': DATA_ALIAS_MODULES.map((module) => `${module}:write`),
  'data:edit': DATA_ALIAS_MODULES.map((module) => `${module}:write`),
  'data:delete': DATA_ALIAS_MODULES.map((module) => `${module}:delete`),
  'data:export': ['report-export:write'],
  'data:import': ['batch-import:write', 'data-sync-import:write', 'data-package:write'],
  'approve:view': ['approval:read'],
  'approve:submit': ['approval:write'],
  'approve:process': ['approval:write'],
}

/** 把单个权限码归一到规范前缀；未知前缀原样返回（不猜测）。 */
export function canonicalPermissionCode(code: string): string {
  const divider = code.indexOf(':')
  if (divider <= 0) return code
  const prefix = code.slice(0, divider)
  const action = code.slice(divider + 1)
  const mapped = LEGACY_PERMISSION_PREFIX[prefix]
  return mapped ? `${mapped}:${action}` : code
}

/**
 * 归一一组权限码（去重、保留未知码）。
 *
 * legacy 粗粒度码按后端别名表展开（`xxx:manage` → read/write/delete，
 * `data:*` / `approve:*` / `report:manage` 等按 `LEGACY_ACTION_ALIAS`），
 * 避免把非规范码继续写回存储；写入只落规范码。
 */
export function canonicalizePermissions(permissions: string[]): string[] {
  const out: string[] = []
  const seen = new Set<string>()
  const push = (code: string) => {
    if (!seen.has(code)) {
      seen.add(code)
      out.push(code)
    }
  }
  for (const code of permissions || []) {
    if (typeof code !== 'string' || !code) continue
    // 先查后端 legacy 别名表：data:view 等没有单数前缀可映射，只有别名能展开
    // 用 hasOwnProperty 防止 'constructor' / 'toString' 这类原型键被误判为别名
    const aliases = Object.prototype.hasOwnProperty.call(LEGACY_ACTION_ALIAS, code)
      ? LEGACY_ACTION_ALIAS[code]
      : undefined
    if (aliases) {
      for (const target of aliases) push(target)
      continue
    }
    const divider = code.indexOf(':')
    if (divider <= 0) {
      push(code)
      continue
    }
    const prefix = code.slice(0, divider)
    const action = code.slice(divider + 1)
    const mapped = LEGACY_PERMISSION_PREFIX[prefix]
    if (!mapped) {
      push(code)
      continue
    }
    if (action === 'manage') {
      for (const act of ['read', 'write', 'delete']) push(`${mapped}:${act}`)
    } else {
      push(`${mapped}:${action}`)
    }
  }
  return out
}
