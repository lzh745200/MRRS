import { describe, it, expect } from 'vitest'
import {
  canonicalPermissionCode,
  canonicalizePermissions,
  PERMISSION_MODULE_DEFINITIONS,
  LEGACY_PERMISSION_PREFIX,
  LEGACY_ACTION_ALIAS,
} from '@/constants/permissionCatalog'

describe('permissionCatalog', () => {
  it('规范映射与模块定义非空', () => {
    expect(PERMISSION_MODULE_DEFINITIONS).toHaveLength(11)
    expect(LEGACY_PERMISSION_PREFIX.village).toBe('villages')
    expect(LEGACY_PERMISSION_PREFIX.user).toBe('users-orgs')
  })

  it('canonicalPermissionCode 处理已知/未知/无冒号', () => {
    expect(canonicalPermissionCode('village:read')).toBe('villages:read')
    expect(canonicalPermissionCode('villages:read')).toBe('villages:read')
    expect(canonicalPermissionCode('bogus:write')).toBe('bogus:write')
    expect(canonicalPermissionCode('no-colon')).toBe('no-colon')
    expect(canonicalPermissionCode(':read')).toBe(':read')
  })

  it('canonicalizePermissions 去重、展开 manage、保留未知与非法项', () => {
    expect(
      canonicalizePermissions([
        '',
        'village:read',
        'villages:read',
        'user:manage',
        'audit:write',
        'bogus:x',
        'no-colon',
      ])
    ).toEqual([
      'villages:read',
      'users-orgs:read',
      'users-orgs:write',
      'users-orgs:delete',
      'audit:write',
      'bogus:x',
      'no-colon',
    ])
  })

  it('undefined 输入安全返回空数组', () => {
    expect(canonicalizePermissions(undefined as unknown as string[])).toEqual([])
  })

  it('LEGACY_ACTION_ALIAS 覆盖 data:* 等 17 条旧码（与后端别名表对齐）', () => {
    expect(Object.keys(LEGACY_ACTION_ALIAS)).toHaveLength(17)

    expect(canonicalizePermissions(['data:view'])).toEqual([
      'villages:read',
      'projects:read',
      'funds:read',
      'policies:read',
      'schools:read',
      'analytics:read',
      'report-export:read',
      'report-templates:read',
    ])
    const writeCodes = ['villages', 'projects', 'funds', 'policies', 'schools', 'analytics'].map(
      (module) => `${module}:write`
    )
    expect(canonicalizePermissions(['data:create'])).toEqual(writeCodes)
    expect(canonicalizePermissions(['data:edit'])).toEqual(writeCodes)
    expect(canonicalizePermissions(['data:delete'])).toEqual(
      writeCodes.map((code) => code.replace(':write', ':delete'))
    )
    expect(canonicalizePermissions(['data:export'])).toEqual(['report-export:write'])
    expect(canonicalizePermissions(['data:import'])).toEqual([
      'batch-import:write',
      'data-sync-import:write',
      'data-package:write',
    ])
    expect(canonicalizePermissions(['approve:view'])).toEqual(['approval:read'])
    expect(canonicalizePermissions(['approve:submit', 'approve:process'])).toEqual([
      'approval:write',
    ])
  })

  it('旧码展开与规范码/旧单数前缀混合时去重，且不误伤原型键', () => {
    expect(canonicalizePermissions(['role:manage'])).toEqual([
      'roles:read',
      'roles:write',
      'roles:delete',
    ])
    expect(canonicalizePermissions(['report:manage'])).toEqual([
      'report-templates:read',
      'report-templates:write',
      'report-templates:delete',
      'report-export:read',
      'report-export:write',
      'report-export:delete',
    ])
    // 不在后端别名表里的单数 manage 仍走 LEGACY_PERMISSION_PREFIX 展开
    expect(canonicalizePermissions(['policy:manage'])).toEqual([
      'policies:read',
      'policies:write',
      'policies:delete',
    ])
    expect(
      canonicalizePermissions(['data:view', 'village:read', 'data:view', 'data:create'])
    ).toEqual([
      'villages:read',
      'projects:read',
      'funds:read',
      'policies:read',
      'schools:read',
      'analytics:read',
      'report-export:read',
      'report-templates:read',
      'villages:write',
      'projects:write',
      'funds:write',
      'policies:write',
      'schools:write',
      'analytics:write',
    ])
    // 'constructor' 不是别名（防 Object.prototype 键被当成可迭代的别名表）
    expect(canonicalizePermissions(['constructor'])).toEqual(['constructor'])
  })
})
