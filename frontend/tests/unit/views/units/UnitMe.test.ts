/**
 * views/units/UnitMe.vue 覆盖率测试（四指标 100%）
 * 覆盖：首次加载成功（有授权/无授权空态）、加载失败提示、刷新按钮加载态与再次请求。
 * 覆盖率合并约定：本文件是该组件唯一执行者（router-index.test.ts 已桩替换）。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises, enableAutoUnmount } from '@vue/test-utils'

enableAutoUnmount(afterEach)

const { mockFetchMyUnit, mockGetErrorMessage, mockLogout, mockPush } = vi.hoisted(() => ({
  mockFetchMyUnit: vi.fn(),
  mockGetErrorMessage: vi.fn(() => '加载失败'),
  mockLogout: vi.fn(() => Promise.resolve()),
  mockPush: vi.fn(() => Promise.resolve()),
}))

vi.mock('vue-router', () => ({ useRouter: () => ({ push: mockPush }) }))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ logout: mockLogout }) }))

vi.mock('@/api/units', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/units')>()
  return { ...actual, fetchMyUnit: (...args: any[]) => mockFetchMyUnit(...args) }
})

vi.mock('@/utils/getErrorMessage', () => ({
  getErrorMessage: (...args: any[]) => mockGetErrorMessage(...args),
}))

import UnitMe from '@/views/units/UnitMe.vue'

function deferred<T>() {
  let resolve!: (v: T) => void
  let reject!: (e: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

const sample = {
  unit: {
    id: 1,
    unit_code: 'G001',
    name: '甲乡基层点',
    unit_type: 'grassroots',
    parent_id: 9,
    status: 'active',
    legacy_organization_id: null,
  },
  principal_type: 'unit_admin',
  grants: [{ id: 1, form_code: 'F01', grant_level: 'edit' }],
}

beforeEach(() => {
  vi.clearAllMocks()
  mockFetchMyUnit.mockReset()
  mockGetErrorMessage.mockReset()
  mockGetErrorMessage.mockReturnValue('加载失败')
})

describe('views/units/UnitMe.vue', () => {
  it('加载成功展示单位信息与授权表；空授权显示空态', async () => {
    mockFetchMyUnit.mockResolvedValueOnce(sample)
    const wrapper = mount(UnitMe)
    await flushPromises()

    expect(wrapper.find('.unit-code').text()).toContain('G001')
    expect(wrapper.find('.unit-name').text()).toContain('甲乡基层点')
    expect(wrapper.find('.unit-type').text()).toContain('基层单位')
    expect(wrapper.find('.principal-type').text()).toContain('unit_admin')
    expect(wrapper.text()).toContain('F01')
    expect(wrapper.text()).toContain('可编辑')
    expect(wrapper.find('.empty').exists()).toBe(false)
    expect(wrapper.find('.error-msg').exists()).toBe(false)

    mockFetchMyUnit.mockResolvedValueOnce({
      ...sample,
      grants: [],
    })
    await wrapper.find('.btn-refresh').trigger('click')
    await flushPromises()
    expect(wrapper.find('.empty').exists()).toBe(true)
    expect(mockFetchMyUnit).toHaveBeenCalledTimes(2)
  })

  it('加载失败展示错误信息且不渲染单位区', async () => {
    mockFetchMyUnit.mockRejectedValueOnce(new Error('boom'))
    const wrapper = mount(UnitMe)
    await flushPromises()
    expect(mockGetErrorMessage).toHaveBeenCalled()
    expect(wrapper.find('.error-msg').text()).toBe('加载失败')
    expect(wrapper.find('.unit-info').exists()).toBe(false)
  })

  it('加载过程中按钮显示加载中并禁用，完成后恢复刷新', async () => {
    const pending = deferred<typeof sample>()
    mockFetchMyUnit.mockReturnValueOnce(pending.promise)
    const wrapper = mount(UnitMe)
    await wrapper.vm.$nextTick()
    const btn = wrapper.find('.btn-refresh')
    expect(btn.attributes('disabled')).toBeDefined()
    expect(btn.text()).toBe('加载中…')

    pending.resolve(sample)
    await flushPromises()
    expect(btn.attributes('disabled')).toBeUndefined()
    expect(btn.text()).toBe('刷新')
  })

  it('点击退出登录调用 logout 并跳转登录页', async () => {
    mockFetchMyUnit.mockResolvedValueOnce(sample)
    const wrapper = mount(UnitMe)
    await flushPromises()

    await wrapper.find('.btn-logout').trigger('click')
    await flushPromises()
    expect(mockLogout).toHaveBeenCalledTimes(1)
    expect(mockPush).toHaveBeenCalledWith('/login')
  })
})
