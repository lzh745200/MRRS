/**
 * views/units/CenterUnits.vue 覆盖率测试（四指标 100%）
 * 覆盖：首次加载（成功/失败/空态）、刷新加载态、创建校验/成功/失败与创建中态、
 * 授权面板打开（成功/失败）、新增授权行、保存授权（成功/失败）、关闭面板。
 * 覆盖率合并约定：本文件是该组件唯一执行者（router-index.test.ts 已桩替换）。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises, enableAutoUnmount } from '@vue/test-utils'

enableAutoUnmount(afterEach)

const {
  ElMessage,
  mockFetchCenterUnits,
  mockCreateCenterUnit,
  mockFetchUnitGrants,
  mockSaveUnitGrants,
  mockUpdateCenterUnit,
  mockGetErrorMessage,
  mockLogout,
  mockPush,
} = vi.hoisted(() => ({
  ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
  mockFetchCenterUnits: vi.fn(),
  mockCreateCenterUnit: vi.fn(),
  mockFetchUnitGrants: vi.fn(),
  mockSaveUnitGrants: vi.fn(),
  mockUpdateCenterUnit: vi.fn(),
  mockGetErrorMessage: vi.fn(),
  mockLogout: vi.fn(() => Promise.resolve()),
  mockPush: vi.fn(() => Promise.resolve()),
}))

vi.mock('vue-router', () => ({ useRouter: () => ({ push: mockPush }) }))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ logout: mockLogout }) }))

vi.mock('element-plus', () => ({ ElMessage }))

vi.mock('@/api/units', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/units')>()
  return {
    ...actual,
    fetchCenterUnits: (...args: any[]) => mockFetchCenterUnits(...args),
    createCenterUnit: (...args: any[]) => mockCreateCenterUnit(...args),
    fetchUnitGrants: (...args: any[]) => mockFetchUnitGrants(...args),
    saveUnitGrants: (...args: any[]) => mockSaveUnitGrants(...args),
    updateCenterUnit: (...args: any[]) => mockUpdateCenterUnit(...args),
  }
})

vi.mock('@/utils/getErrorMessage', () => ({
  getErrorMessage: (...args: any[]) => mockGetErrorMessage(...args),
}))

import CenterUnits from '@/views/units/CenterUnits.vue'

function deferred<T>() {
  let resolve!: (v: T) => void
  let reject!: (e: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

const unit = {
  id: 3,
  unit_code: 'G001',
  name: '甲乡基层点',
  unit_type: 'grassroots' as const,
  parent_id: 1,
  status: 'active' as const,
  legacy_organization_id: null,
}

beforeEach(() => {
  vi.clearAllMocks()
  ;[
    mockFetchCenterUnits,
    mockCreateCenterUnit,
    mockFetchUnitGrants,
    mockSaveUnitGrants,
    mockUpdateCenterUnit,
  ].forEach((m) => m.mockReset())
  mockGetErrorMessage.mockReset()
  mockGetErrorMessage.mockReturnValue('加载失败')
})

describe('views/units/CenterUnits.vue', () => {
  it('首次加载成功展示单位列表；刷新时进入加载态', async () => {
    mockFetchCenterUnits.mockResolvedValueOnce({ items: [unit], total: 1 })
    const wrapper = mount(CenterUnits)
    await flushPromises()

    expect(wrapper.find('.list-card').text()).toContain('G001')
    expect(wrapper.find('.list-card').text()).toContain('甲乡基层点')
    expect(wrapper.find('.list-card').text()).toContain('基层单位')
    expect(wrapper.find('.empty').exists()).toBe(false)
    expect(wrapper.find('.error-msg').exists()).toBe(false)
    expect(wrapper.find('.grants-panel').exists()).toBe(false)

    const pending = deferred<{ items: (typeof unit)[]; total: number }>()
    mockFetchCenterUnits.mockReturnValueOnce(pending.promise)
    const btn = wrapper.find('.btn-refresh')
    await btn.trigger('click')
    await wrapper.vm.$nextTick()
    expect(btn.attributes('disabled')).toBeDefined()
    expect(btn.text()).toBe('加载中…')

    pending.resolve({ items: [unit], total: 1 })
    await flushPromises()
    expect(btn.attributes('disabled')).toBeUndefined()
    expect(btn.text()).toBe('刷新')
    expect(mockFetchCenterUnits).toHaveBeenCalledTimes(2)
    expect(mockFetchCenterUnits).toHaveBeenCalledWith({ page_size: 100 })
  })

  it('首次加载失败显示错误信息与空态', async () => {
    mockFetchCenterUnits.mockRejectedValueOnce(new Error('boom'))
    const wrapper = mount(CenterUnits)
    await flushPromises()
    expect(mockGetErrorMessage).toHaveBeenCalled()
    expect(wrapper.find('.error-msg').text()).toBe('加载失败')
    expect(wrapper.find('.empty').exists()).toBe(true)
  })

  it('创建校验（编码/名称逐项）与创建成功（含创建中态与表单重置）', async () => {
    mockFetchCenterUnits.mockResolvedValue({ items: [unit], total: 1 })
    const wrapper = mount(CenterUnits)
    await flushPromises()

    await wrapper.find('.btn-create').trigger('click')
    expect(wrapper.find('.error-msg').text()).toBe('请填写单位编码和名称')
    expect(mockCreateCenterUnit).not.toHaveBeenCalled()

    await wrapper.find('.input-code').setValue(' C100 ')
    await wrapper.find('.btn-create').trigger('click')
    expect(wrapper.find('.error-msg').text()).toBe('请填写单位编码和名称')
    expect(mockCreateCenterUnit).not.toHaveBeenCalled()

    await wrapper.find('.input-name').setValue(' 新基层点 ')
    await wrapper.find('.select-type').setValue('grassroots')
    const pending = deferred<typeof unit>()
    mockCreateCenterUnit.mockReturnValueOnce(pending.promise)
    const createBtn = wrapper.find('.btn-create')
    await createBtn.trigger('click')
    await wrapper.vm.$nextTick()
    expect(createBtn.text()).toBe('创建中…')
    expect(createBtn.attributes('disabled')).toBeDefined()

    pending.resolve({ ...unit, unit_code: 'C100', name: '新基层点' })
    await flushPromises()
    expect(mockCreateCenterUnit).toHaveBeenCalledWith({
      unit_code: 'C100',
      name: '新基层点',
      unit_type: 'grassroots',
      parent_id: null,
      legacy_organization_id: null,
    })
    expect(ElMessage.success).toHaveBeenCalledWith('单位创建成功')
    expect((wrapper.find('.input-code').element as HTMLInputElement).value).toBe('')
    expect((wrapper.find('.input-name').element as HTMLInputElement).value).toBe('')
    expect((wrapper.find('.input-parent').element as HTMLInputElement).value).toBe('')
    expect((wrapper.find('.input-legacy').element as HTMLInputElement).value).toBe('')
    expect(createBtn.text()).toBe('创建')
    expect(mockFetchCenterUnits).toHaveBeenCalledTimes(2)
  })

  it('创建时可填写上级单位与旧组织 ID（数字转换）并重置输入', async () => {
    mockFetchCenterUnits.mockResolvedValue({ items: [unit], total: 1 })
    mockCreateCenterUnit.mockResolvedValueOnce(unit)
    const wrapper = mount(CenterUnits)
    await flushPromises()

    await wrapper.find('.input-code').setValue('G200')
    await wrapper.find('.input-name').setValue('挂靠基层')
    await wrapper.find('.select-type').setValue('grassroots')
    await wrapper.find('.input-parent').setValue('12')
    await wrapper.find('.input-legacy').setValue('34')
    await wrapper.find('.btn-create').trigger('click')
    await flushPromises()

    expect(mockCreateCenterUnit).toHaveBeenCalledWith({
      unit_code: 'G200',
      name: '挂靠基层',
      unit_type: 'grassroots',
      parent_id: 12,
      legacy_organization_id: 34,
    })
    expect((wrapper.find('.input-parent').element as HTMLInputElement).value).toBe('')
    expect((wrapper.find('.input-legacy').element as HTMLInputElement).value).toBe('')
  })

  it('创建失败显示错误信息且不提示成功', async () => {
    mockFetchCenterUnits.mockResolvedValue({ items: [], total: 0 })
    mockCreateCenterUnit.mockRejectedValueOnce(new Error('dup'))
    const wrapper = mount(CenterUnits)
    await flushPromises()

    await wrapper.find('.input-code').setValue('C100')
    await wrapper.find('.input-name').setValue('重复编码')
    await wrapper.find('.btn-create').trigger('click')
    await flushPromises()

    expect(mockGetErrorMessage).toHaveBeenCalled()
    expect(wrapper.find('.error-msg').text()).toBe('加载失败')
    expect(ElMessage.success).not.toHaveBeenCalled()
  })

  it('打开授权面板（成功）、新增行、保存成功与关闭', async () => {
    mockFetchCenterUnits.mockResolvedValue({ items: [unit], total: 1 })
    mockFetchUnitGrants.mockResolvedValueOnce({
      items: [{ form_code: 'F01', grant_level: 'edit' }],
      total: 1,
    })
    const wrapper = mount(CenterUnits)
    await flushPromises()

    await wrapper.find('.btn-grants').trigger('click')
    await flushPromises()
    expect(wrapper.find('.grants-panel').exists()).toBe(true)
    expect(wrapper.find('.grants-panel h2').text()).toContain('甲乡基层点')
    expect(wrapper.find('.grants-panel').findAll('tr')).toHaveLength(2) // 表头 + 1 行
    expect((wrapper.find('.grant-code').element as HTMLInputElement).value).toBe('F01')

    await wrapper.find('.btn-add-grant').trigger('click')
    await wrapper.vm.$nextTick()
    const codeInputs = wrapper.findAll('.grant-code')
    expect(codeInputs).toHaveLength(2)
    await codeInputs[1].setValue('F02')
    const selects = wrapper.findAll('.grant-level')
    await selects[1].setValue('view')

    const saved = deferred<{ items: { form_code: string; grant_level: string }[]; total: number }>()
    mockSaveUnitGrants.mockReturnValueOnce(saved.promise)
    const saveBtn = wrapper.find('.btn-save-grants')
    await saveBtn.trigger('click')
    await wrapper.vm.$nextTick()
    expect(saveBtn.attributes('disabled')).toBeDefined()
    expect(mockSaveUnitGrants).toHaveBeenCalledWith(unit.id, [
      { form_code: 'F01', grant_level: 'edit' },
      { form_code: 'F02', grant_level: 'view' },
    ])

    saved.resolve({
      items: [
        { form_code: 'F01', grant_level: 'edit' },
        { form_code: 'F02', grant_level: 'view' },
      ],
      total: 2,
    })
    await flushPromises()
    expect(ElMessage.success).toHaveBeenCalledWith('授权已保存')
    expect(wrapper.find('.grants-panel').findAll('tr')).toHaveLength(3)
    expect(saveBtn.attributes('disabled')).toBeUndefined()

    await wrapper.find('.btn-close-grants').trigger('click')
    await wrapper.vm.$nextTick()
    expect(wrapper.find('.grants-panel').exists()).toBe(false)
  })

  it('点击退出登录调用 logout 并跳转登录页', async () => {
    mockFetchCenterUnits.mockResolvedValue({ items: [], total: 0 })
    const wrapper = mount(CenterUnits)
    await flushPromises()

    await wrapper.find('.btn-logout').trigger('click')
    await flushPromises()
    expect(mockLogout).toHaveBeenCalledTimes(1)
    expect(mockPush).toHaveBeenCalledWith('/login')
  })

  it('保存授权前校验空编码与重复编码（不发请求）', async () => {
    mockFetchCenterUnits.mockResolvedValue({ items: [unit], total: 1 })
    mockFetchUnitGrants.mockResolvedValueOnce({
      items: [{ form_code: 'F01', grant_level: 'edit' }],
      total: 1,
    })
    const wrapper = mount(CenterUnits)
    await flushPromises()
    await wrapper.find('.btn-grants').trigger('click')
    await flushPromises()

    await wrapper.find('.btn-add-grant').trigger('click')
    await wrapper.vm.$nextTick()
    await wrapper.find('.btn-save-grants').trigger('click')
    await wrapper.vm.$nextTick()
    expect(wrapper.find('.grants-error').text()).toBe('请填写表单编码')
    expect(mockSaveUnitGrants).not.toHaveBeenCalled()

    const codes = wrapper.findAll('.grant-code')
    await codes[1].setValue('F01')
    await wrapper.find('.btn-save-grants').trigger('click')
    await wrapper.vm.$nextTick()
    expect(wrapper.find('.grants-error').text()).toBe('表单编码不能重复')
    expect(mockSaveUnitGrants).not.toHaveBeenCalled()
  })

  it('打开授权失败与保存授权失败均在面板内显示错误', async () => {
    mockFetchCenterUnits.mockResolvedValue({ items: [unit], total: 1 })
    mockFetchUnitGrants.mockRejectedValueOnce(new Error('grants down'))
    const wrapper = mount(CenterUnits)
    await flushPromises()

    await wrapper.find('.btn-grants').trigger('click')
    await flushPromises()
    expect(wrapper.find('.grants-panel').exists()).toBe(true)
    expect(wrapper.find('.grants-error').text()).toBe('加载失败')

    mockFetchUnitGrants.mockResolvedValueOnce({
      items: [{ form_code: 'F01', grant_level: 'edit' }],
      total: 1,
    })
    await wrapper.find('.btn-grants').trigger('click')
    await flushPromises()
    expect(wrapper.find('.grants-error').exists()).toBe(false)

    mockSaveUnitGrants.mockRejectedValueOnce(new Error('save down'))
    await wrapper.find('.btn-save-grants').trigger('click')
    await flushPromises()
    expect(wrapper.find('.grants-error').text()).toBe('加载失败')
  })

  it('编辑单位：回填两态值、更新成功并关闭面板', async () => {
    const centerUnit = {
      id: 1,
      unit_code: 'C001',
      name: '市局',
      unit_type: 'center' as const,
      parent_id: null,
      status: 'active' as const,
      legacy_organization_id: 5,
    }
    mockFetchCenterUnits.mockResolvedValue({ items: [unit, centerUnit], total: 2 })
    mockUpdateCenterUnit.mockResolvedValueOnce({ ...centerUnit, name: '新名称' })
    const wrapper = mount(CenterUnits)
    await flushPromises()

    await wrapper.findAll('.btn-edit')[0].trigger('click')
    await wrapper.vm.$nextTick()
    expect(wrapper.find('.edit-panel').exists()).toBe(true)
    expect((wrapper.find('.edit-name').element as HTMLInputElement).value).toBe('甲乡基层点')
    expect((wrapper.find('.edit-parent').element as HTMLInputElement).value).toBe('1')
    expect((wrapper.find('.edit-legacy').element as HTMLInputElement).value).toBe('')
    await wrapper.find('.btn-close-edit').trigger('click')
    await wrapper.vm.$nextTick()
    expect(wrapper.find('.edit-panel').exists()).toBe(false)

    await wrapper.findAll('.btn-edit')[1].trigger('click')
    await wrapper.vm.$nextTick()
    expect((wrapper.find('.edit-parent').element as HTMLInputElement).value).toBe('')
    expect((wrapper.find('.edit-legacy').element as HTMLInputElement).value).toBe('5')
    await wrapper.find('.edit-name').setValue(' 新名称 ')
    await wrapper.find('.btn-save-edit').trigger('click')
    await flushPromises()

    expect(mockUpdateCenterUnit).toHaveBeenCalledWith(1, {
      name: '新名称',
      status: 'active',
      parent_id: null,
      legacy_organization_id: 5,
    })
    expect(ElMessage.success).toHaveBeenCalledWith('单位已更新')
    expect(wrapper.find('.edit-panel').exists()).toBe(false)
    expect(mockFetchCenterUnits).toHaveBeenCalledTimes(2)
  })

  it('编辑单位：空名称校验与接口失败提示', async () => {
    mockFetchCenterUnits.mockResolvedValue({ items: [unit], total: 1 })
    const wrapper = mount(CenterUnits)
    await flushPromises()
    await wrapper.find('.btn-edit').trigger('click')
    await wrapper.vm.$nextTick()

    await wrapper.find('.edit-name').setValue('   ')
    await wrapper.find('.btn-save-edit').trigger('click')
    await wrapper.vm.$nextTick()
    expect(wrapper.find('.edit-error').text()).toBe('请填写单位名称')
    expect(mockUpdateCenterUnit).not.toHaveBeenCalled()

    await wrapper.find('.edit-name').setValue('甲乡基层点')
    mockUpdateCenterUnit.mockRejectedValueOnce(new Error('update down'))
    await wrapper.find('.btn-save-edit').trigger('click')
    await flushPromises()
    expect(wrapper.find('.edit-error').text()).toBe('加载失败')
    expect(wrapper.find('.edit-panel').exists()).toBe(true)
  })
})
