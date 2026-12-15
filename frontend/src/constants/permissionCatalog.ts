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
 * legacy 粗粒度 `xxx:manage` 按后端别名表展开为规范目标的 read/write/delete，
 * 避免把非规范码继续写回存储。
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
