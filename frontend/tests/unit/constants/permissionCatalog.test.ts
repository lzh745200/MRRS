import { describe, it, expect } from 'vitest'
import {
  canonicalPermissionCode,
  canonicalizePermissions,
  PERMISSION_MODULE_DEFINITIONS,
  LEGACY_PERMISSION_PREFIX,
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
})
