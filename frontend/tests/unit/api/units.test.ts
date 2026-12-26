import { describe, it, expect, vi, beforeEach } from 'vitest'

const { mockGet, mockPost, mockPut, mockPatch } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  mockPost: vi.fn(),
  mockPut: vi.fn(),
  mockPatch: vi.fn(),
}))

vi.mock('@/api/request', () => ({
  get: (...args: any[]) => mockGet(...args),
  post: (...args: any[]) => mockPost(...args),
  put: (...args: any[]) => mockPut(...args),
  patch: (...args: any[]) => mockPatch(...args),
}))

import {
  createCenterUnit,
  fetchCenterUnits,
  fetchMyUnit,
  fetchUnitGrants,
  saveUnitGrants,
  updateCenterUnit,
  GRANT_LEVEL_LABELS,
  UNIT_TYPE_LABELS,
} from '@/api/units'

describe('api/units', () => {
  beforeEach(() => vi.clearAllMocks())

  it('常量标签表完整', () => {
    expect(UNIT_TYPE_LABELS).toEqual({ center: '汇总中心', grassroots: '基层单位' })
    expect(GRANT_LEVEL_LABELS).toEqual({ edit: '可编辑', view: '只读', none: '不可见' })
  })

  it('fetchCenterUnits 默认参数与带参', async () => {
    mockGet.mockResolvedValueOnce({ items: [], total: 0 })
    await fetchCenterUnits()
    expect(mockGet).toHaveBeenCalledWith('/center/units', {})

    mockGet.mockResolvedValueOnce({ items: [], total: 0 })
    await fetchCenterUnits({ keyword: 'C001', page: 1 })
    expect(mockGet).toHaveBeenLastCalledWith('/center/units', { keyword: 'C001', page: 1 })
  })

  it('createCenterUnit 提交创建体', async () => {
    const payload = { unit_code: 'C100', name: '新中心', unit_type: 'center' as const }
    mockPost.mockResolvedValueOnce({ id: 1, ...payload })
    await createCenterUnit(payload)
    expect(mockPost).toHaveBeenCalledWith('/center/units', payload)
  })

  it('fetchUnitGrants 按单位取授权', async () => {
    mockGet.mockResolvedValueOnce({ items: [], total: 0 })
    await fetchUnitGrants(7)
    expect(mockGet).toHaveBeenCalledWith('/center/units/7/grants')
  })

  it('saveUnitGrants 只提交 form_code 与 grant_level', async () => {
    mockPut.mockResolvedValueOnce({ items: [], total: 0 })
    await saveUnitGrants(7, [
      { form_code: 'F01', grant_level: 'edit' },
      { form_code: 'F02', grant_level: 'none' },
    ])
    expect(mockPut).toHaveBeenCalledWith('/center/units/7/grants', {
      grants: [
        { form_code: 'F01', grant_level: 'edit' },
        { form_code: 'F02', grant_level: 'none' },
      ],
    })
  })

  it('updateCenterUnit PATCH 部分更新字段', async () => {
    mockPatch.mockResolvedValueOnce({ id: 3, status: 'inactive' })
    await updateCenterUnit(3, { name: '改名', status: 'inactive', parent_id: null })
    expect(mockPatch).toHaveBeenCalledWith('/center/units/3', {
      name: '改名',
      status: 'inactive',
      parent_id: null,
    })
  })

  it('fetchMyUnit 读取本单位', async () => {
    mockGet.mockResolvedValueOnce({ unit: null, principal_type: 'filler', grants: [] })
    await fetchMyUnit()
    expect(mockGet).toHaveBeenCalledWith('/unit/me')
  })
})
