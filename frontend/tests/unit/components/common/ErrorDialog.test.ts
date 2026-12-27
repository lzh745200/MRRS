/**
 * components/common/ErrorDialog.vue 测试（四指标 100%）。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'

const { mockSuccess, mockOpenDiagnostics, mockWriteText } = vi.hoisted(() => ({
  mockSuccess: vi.fn(),
  mockOpenDiagnostics: vi.fn(),
  mockWriteText: vi.fn(),
}))

vi.mock('element-plus', () => ({ ElMessage: { success: mockSuccess } }))
vi.mock('@/utils/diagnosticsExport', () => ({ openDiagnosticsExport: mockOpenDiagnostics }))

import ErrorDialog from '@/components/common/ErrorDialog.vue'

const STUBS = {
  'el-button': {
    emits: ['click'],
    template: '<button class="btn" @click="$emit(\'click\')"><slot /></button>',
  },
}

const FOUR_PART =
  '【发生了什么】备份没有成功\n【下一步怎么做】清理磁盘后重试\n【找谁求助】技术支持\n【能否回退】无需回退'

function factory(props: Record<string, unknown> = {}) {
  return mount(ErrorDialog, {
    props: { modelValue: true, message: FOUR_PART, ...props },
    global: { stubs: STUBS },
  })
}

describe('components/common/ErrorDialog', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText: mockWriteText },
      configurable: true,
    })
    mockWriteText.mockResolvedValue(undefined)
  })

  it('关闭时不渲染', () => {
    const wrapper = factory({ modelValue: false })
    expect(wrapper.find('[data-test="error-dialog"]').exists()).toBe(false)
  })

  it('渲染四段与固定按钮', () => {
    const wrapper = factory()
    expect(wrapper.find('[data-test="err-what"]').text()).toBe('备份没有成功')
    expect(wrapper.find('[data-test="err-next"]').text()).toContain('清理磁盘后重试')
    expect(wrapper.find('[data-test="err-help"]').text()).toContain('技术支持')
    expect(wrapper.find('[data-test="err-rollback"]').text()).toContain('无需回退')
    expect(wrapper.find('[data-test="err-copy"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="err-close"]').exists()).toBe(true)
    // 未授权诊断包时不渲染按钮
    expect(wrapper.find('[data-test="err-diagnose"]').exists()).toBe(false)
  })

  it('旧文案只渲染「发生了什么」', () => {
    const wrapper = factory({ message: '操作失败' })
    expect(wrapper.find('[data-test="err-what"]').text()).toBe('操作失败')
    expect(wrapper.find('[data-test="err-next"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="err-help"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="err-rollback"]').exists()).toBe(false)
  })

  it('技术细节可展开/收起', async () => {
    const wrapper = factory({ techDetail: 'HTTP 500 · trace=abc' })
    expect(wrapper.find('[data-test="err-tech-body"]').exists()).toBe(false)
    await wrapper.find('[data-test="err-tech-toggle"]').trigger('click')
    expect(wrapper.find('[data-test="err-tech-body"]').text()).toContain('trace=abc')
    expect(wrapper.find('[data-test="err-tech-toggle"]').text()).toContain('收起技术细节')
    await wrapper.find('[data-test="err-tech-toggle"]').trigger('click')
    expect(wrapper.find('[data-test="err-tech-body"]').exists()).toBe(false)
  })

  it('复制提示成功给出提示；剪贴板失败不抛错', async () => {
    const wrapper = factory()
    await wrapper.find('[data-test="err-copy"]').trigger('click')
    expect(mockWriteText).toHaveBeenCalledWith(FOUR_PART)
    expect(mockSuccess).toHaveBeenCalledWith('提示已复制')

    mockWriteText.mockRejectedValueOnce(new Error('denied'))
    await wrapper.find('[data-test="err-copy"]').trigger('click')
    expect(mockSuccess).toHaveBeenCalledTimes(1)
  })

  it('管理员可见「生成诊断包」并触发统一导出入口', async () => {
    const wrapper = factory({ canDiagnose: true })
    await wrapper.find('[data-test="err-diagnose"]').trigger('click')
    expect(mockOpenDiagnostics).toHaveBeenCalledTimes(1)
  })

  it('「知道了」通知父组件关闭', async () => {
    const wrapper = factory()
    await wrapper.find('[data-test="err-close"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')?.[0]).toEqual([false])
  })
})
