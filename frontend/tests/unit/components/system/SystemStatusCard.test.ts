/**
 * components/system/SystemStatusCard.vue 测试（四指标 100%）。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

const { mockGetCard, mockPushSafe, mockOpenDiagnostics } = vi.hoisted(() => ({
  mockGetCard: vi.fn(),
  mockPushSafe: vi.fn(),
  mockOpenDiagnostics: vi.fn(),
}))

vi.mock('@/api/systemStatus', () => ({ getSystemStatusCard: mockGetCard }))
vi.mock('@/composables/useRouterSafe', () => ({
  useRouterSafe: () => ({ pushSafe: mockPushSafe }),
}))
vi.mock('@/utils/diagnosticsExport', () => ({ openDiagnosticsExport: mockOpenDiagnostics }))

import SystemStatusCard from '@/components/system/SystemStatusCard.vue'

const STUBS = {
  'el-card': { template: '<div class="card"><slot name="header" /><slot /></div>' },
  'el-tag': { props: ['type'], template: '<span class="tag" :data-type="type"><slot /></span>' },
  'el-button': {
    emits: ['click'],
    template: '<button @click="$emit(\'click\')"><slot /></button>',
  },
}

function makeItem(key: string, level: string, extra: Record<string, unknown> = {}) {
  return {
    key,
    label: `标签-${key}`,
    level,
    value: `值-${key}`,
    meaning: `含义-${key}`,
    next_step: '',
    action: null,
    evidence: {},
    ...extra,
  }
}

const FULL_CARD = {
  generated_at: '2026-12-27T01:30:00+00:00',
  overall: 'error',
  items: [
    makeItem('backup', 'ok', { action: { label: '立即备份', route: '/system/backup' } }),
    makeItem('restore_drill', 'warn', {
      next_step: '去做演练',
      action: { label: '无路由', route: null },
    }),
    makeItem('disk', 'error'),
    makeItem('clock', 'unknown'),
  ],
}

function factory() {
  return mount(SystemStatusCard, { global: { stubs: STUBS } })
}

function setVisibility(state: 'visible' | 'hidden') {
  Object.defineProperty(document, 'visibilityState', { value: state, configurable: true })
}

describe('components/system/SystemStatusCard', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    setVisibility('visible')
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('挂载即拉取并渲染整体判定与指标行', async () => {
    mockGetCard.mockResolvedValue(FULL_CARD)
    const wrapper = factory()
    // 请求未返回前显示"正在读取…"
    expect(wrapper.find('[data-test="status-subtitle"]').text()).toContain('正在读取')
    await flushPromises()

    expect(mockGetCard).toHaveBeenCalledTimes(1)
    const text = wrapper.text()
    expect(text).toContain('系统当日状态')
    expect(text).toContain('❌ 有 1 项必须处理，请按卡片提示操作')
    expect(text).toContain('标签-backup')
    expect(text).toContain('含义-disk')
    expect(text).toContain('下一步：去做演练')
    expect(wrapper.find('[data-test="status-subtitle"]').text()).toMatch(
      /数据截至 \d{4}-\d{2}-\d{2} \d{2}:\d{2} · 每 5 分钟自动更新/
    )
    // 4 种 level 的标签类型
    const tags = wrapper.findAll('.tag').map((t) => t.attributes('data-type'))
    expect(tags).toEqual(['success', 'warning', 'danger', 'info'])
    wrapper.unmount()
  })

  it('有路由的 action 才渲染按钮并跳转', async () => {
    mockGetCard.mockResolvedValue(FULL_CARD)
    const wrapper = factory()
    await flushPromises()
    const actions = wrapper.findAll('.status-item-action')
    expect(actions).toHaveLength(1)
    await actions[0].trigger('click')
    expect(mockPushSafe).toHaveBeenCalledWith('/system/backup')
    wrapper.unmount()
  })

  it.each([
    ['ok', '✅ 今天一切正常，不需要处理'],
    ['warn', '⚠️ 有 1 项需要留意，建议今天处理'],
    ['unknown', '❓ 有 1 项暂时取不到数据（不等于正常，可点「刷新」重试）'],
  ])('整体判定条 %s 文案', async (overall, expected) => {
    mockGetCard.mockResolvedValue({
      generated_at: '2026-12-27T01:30:00+00:00',
      overall,
      items: [makeItem('clock', overall)],
    })
    const wrapper = factory()
    await flushPromises()
    expect(wrapper.find('[data-test="status-overall"]').text()).toBe(expected)
    wrapper.unmount()
  })

  it('generated_at 非法时原样展示', async () => {
    mockGetCard.mockResolvedValue({ generated_at: 'bad-date', overall: 'ok', items: [] })
    const wrapper = factory()
    await flushPromises()
    expect(wrapper.find('[data-test="status-subtitle"]').text()).toContain('bad-date')
    wrapper.unmount()
  })

  it('请求失败显示兜底文案（不等于正常）', async () => {
    mockGetCard.mockRejectedValue(new Error('boom'))
    const wrapper = factory()
    await flushPromises()
    expect(wrapper.find('[data-test="status-load-error"]').text()).toContain('不等于正常')
    expect(wrapper.find('[data-test="status-overall"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('刷新按钮重新拉取', async () => {
    mockGetCard.mockResolvedValue(FULL_CARD)
    const wrapper = factory()
    await flushPromises()
    await wrapper.find('[data-test="btn-status-refresh"]').trigger('click')
    await flushPromises()
    expect(mockGetCard).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('生成诊断包按钮调用统一导出入口', async () => {
    mockGetCard.mockResolvedValue(FULL_CARD)
    const wrapper = factory()
    await flushPromises()
    await wrapper.find('[data-test="btn-status-diagnostics"]').trigger('click')
    expect(mockOpenDiagnostics).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('每 5 分钟自动刷新，卸载后清理定时器', async () => {
    vi.useFakeTimers()
    mockGetCard.mockResolvedValue(FULL_CARD)
    const wrapper = factory()
    await flushPromises()
    expect(mockGetCard).toHaveBeenCalledTimes(1)

    await vi.advanceTimersByTimeAsync(5 * 60 * 1000)
    await flushPromises()
    expect(mockGetCard).toHaveBeenCalledTimes(2)

    wrapper.unmount()
    await vi.advanceTimersByTimeAsync(5 * 60 * 1000)
    await flushPromises()
    expect(mockGetCard).toHaveBeenCalledTimes(2)
  })

  it('页面隐藏时暂停轮询，恢复可见时立即刷新', async () => {
    vi.useFakeTimers()
    mockGetCard.mockResolvedValue(FULL_CARD)
    const wrapper = factory()
    await flushPromises()
    expect(mockGetCard).toHaveBeenCalledTimes(1)

    setVisibility('hidden')
    document.dispatchEvent(new Event('visibilitychange'))
    await vi.advanceTimersByTimeAsync(5 * 60 * 1000)
    await flushPromises()
    expect(mockGetCard).toHaveBeenCalledTimes(1)

    setVisibility('visible')
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(mockGetCard).toHaveBeenCalledTimes(2)

    wrapper.unmount()
  })

  it('重复的隐藏/可见事件不会重复起停定时器', async () => {
    vi.useFakeTimers()
    mockGetCard.mockResolvedValue(FULL_CARD)
    const wrapper = factory()
    await flushPromises()
    expect(mockGetCard).toHaveBeenCalledTimes(1)

    setVisibility('hidden')
    document.dispatchEvent(new Event('visibilitychange'))
    document.dispatchEvent(new Event('visibilitychange'))

    setVisibility('visible')
    document.dispatchEvent(new Event('visibilitychange'))
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(mockGetCard).toHaveBeenCalledTimes(3)

    wrapper.unmount()
  })
})
