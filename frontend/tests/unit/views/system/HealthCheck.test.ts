/**
 * views/system/HealthCheck.vue 覆盖率攻坚（四指标 100%）
 *
 * 为什么需要：v1.18.68 把系统管理收敛为 6 聚合页后，ConsoleCenters 测试把
 * HealthCheck 整体 mock 掉了，这个 825 行的“系统体检”页从 CI 覆盖率里消失
 * （statements 0%），直接把 src/views/** 的门禁拉到 99.22%。
 *
 * 覆盖点：
 * - 未体检空态 / 体检结果态 / 体检中（running 图标与“检测中”标签）
 * - 6 项检查的全部状态分支：磁盘与内存的 80/90 阈值、备份的“从未/时间无效/过期/新鲜”、
 *   环境的缺依赖/完整、安全配置的加密开/关/缺字段
 * - 请求失败的三种文案回退（detail / message / 未知错误）
 * - 重复点击防抖、评分与结论的四个分支、报告导出（含 100ms 后清理节点与释放 URL）
 * - 本地存储读写的异常兜底
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'

const { mockGet, ElMessage, storage } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
  storage: { get: vi.fn(), set: vi.fn() },
}))

vi.mock('@/api/request', () => ({
  get: mockGet,
  post: vi.fn(),
  put: vi.fn(),
  del: vi.fn(),
  apiRequest: vi.fn(),
  getCsrfToken: vi.fn(() => Promise.resolve('test-csrf')),
}))

vi.mock('element-plus', () => ({ ElMessage }))

vi.mock('@/utils/safeStorage', () => ({
  safeGetItem: storage.get,
  safeSetItem: storage.set,
}))

import HealthCheck from '@/views/system/HealthCheck.vue'

const STUBS = {
  'el-card': { template: '<div class="card"><slot /><slot name="header" /></div>' },
  'el-result': {
    props: ['title', 'subTitle'],
    template: '<div class="result">{{ title }}<slot name="extra" /></div>',
  },
  'el-row': { template: '<div class="row"><slot /></div>' },
  'el-col': { template: '<div class="col"><slot /></div>' },
  'el-progress': {
    props: ['percentage', 'color'],
    template: '<div class="progress">{{ percentage }}%<slot /></div>',
  },
  'el-tag': { template: '<span class="tag"><slot /></span>' },
  'el-button': {
    props: ['loading', 'disabled'],
    emits: ['click'],
    template:
      '<button class="btn" :disabled="disabled" @click="$emit(\'click\')"><slot /></button>',
  },
  'el-icon': { template: '<i class="icon"><slot /></i>' },
}

function factory(props: Record<string, unknown> = {}) {
  return mount(HealthCheck, { props, global: { stubs: STUBS } })
}

/** 后端各接口的返回；传 Error 表示该接口失败 */
type Scenario = {
  health?: any
  snapshot?: any
  backup?: any
  env?: any
  security?: any
}

const OK: Scenario = {
  health: { data: { uptime_seconds: 3600 } },
  snapshot: { data: { disk_usage: 42.5, disk_used_gb: 10, disk_total_gb: 40, memory_usage: 30, memory_used_mb: 1024, memory_total_mb: 8192 } },
  backup: { data: { lastBackup: new Date().toISOString(), totalBackups: 3 } },
  env: { data: { system: { python_version: '3.11.16 (main)', node_version: '20.1.0' }, missing_packages: [] } },
  security: { data: { encryption_enabled: true, security_headers: true, uptime_seconds: 60 } },
}

function reply(scenario: Scenario) {
  mockGet.mockImplementation((url: string) => {
    const table: Record<string, any> = {
      '/health': scenario.health,
      '/system/monitor/snapshot': scenario.snapshot,
      '/system/backup/stats': scenario.backup,
      '/env/check': scenario.env,
      '/system/health': scenario.security,
    }
    const v = table[url]
    if (v === undefined) throw new Error(`unexpected url ${url}`)
    if (v instanceof Error) return Promise.reject(v)
    return Promise.resolve(v)
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  storage.get.mockReturnValue('')
  storage.set.mockReturnValue(undefined)
  reply(OK)
})

afterEach(() => {
  vi.useRealTimers()
})

describe('HealthCheck.vue — 空态与首次加载', () => {
  it('未体检：显示空态、上次体检时间缺省为“尚未进行体检”', async () => {
    const w = factory()
    await flushPromises()
    expect(w.vm.hasChecked).toBe(false)
    expect(w.text()).toContain('尚未进行系统体检')
    expect(w.text()).toContain('尚未进行体检')
    expect(mockGet).not.toHaveBeenCalled()
  })

  it('embedded=true（控制台子 Tab 复用）不重复页头说明与心电装饰，并去掉外层留白', async () => {
    const w = factory({ embedded: true })
    await flushPromises()
    expect(w.classes()).toContain('is-embedded')
    expect(w.find('.page-desc').exists()).toBe(false)
    expect(w.find('.ecg-monitor').exists()).toBe(false)
    // 关键动作仍可用（嵌入模式不能把“开始体检”一起藏掉）
    expect(w.find('.start-btn').exists()).toBe(true)
  })

  it('默认全页形态保留说明段与心电装饰', async () => {
    const w = factory()
    await flushPromises()
    expect(w.classes()).not.toContain('is-embedded')
    expect(w.find('.page-desc').exists()).toBe(true)
    expect(w.find('.ecg-monitor').exists()).toBe(true)
  })

  it('上次体检时间从本地存储恢复', async () => {
    storage.get.mockReturnValue('2026-11-01 09:00:00')
    const w = factory()
    await flushPromises()
    expect(w.text()).toContain('2026-11-01 09:00:00')
  })

  it('本地存储读取抛错 → 降级为空（不炸页面）', async () => {
    storage.get.mockImplementation(() => {
      throw new Error('storage disabled')
    })
    const w = factory()
    await flushPromises()
    expect(w.vm.lastCheckTime).toBe('')
    expect(w.text()).toContain('尚未进行体检')
  })
})

describe('HealthCheck.vue — 体检全流程', () => {
  it('点击“开始体检”：6 项全绿、写入本地时间、提示 6/6', async () => {
    const w = factory()
    await flushPromises()
    await w.find('.start-btn').trigger('click')
    await flushPromises()

    expect(w.vm.hasChecked).toBe(true)
    expect(w.vm.items.map((i: any) => i.status)).toEqual(Array(6).fill('success'))
    expect(w.vm.passedCount).toBe(6)
    expect(w.vm.scorePercent).toBe(100)
    expect(w.vm.verdict.text).toBe('系统状态良好，各项指标正常')
    expect(ElMessage.success).toHaveBeenCalledWith('体检完成：6/6 项全部通过，系统状态良好')
    expect(storage.set).toHaveBeenCalled()
    expect(w.text()).toContain('体检报告')
  })

  it('磁盘 85% / 内存 81% → 两项关注，其余通过（提示需关注）', async () => {
    reply({
      ...OK,
      snapshot: { data: { disk_usage: 85, memory_usage: 81 } },
    })
    const w = factory()
    await flushPromises()
    await w.vm.runCheck()
    await flushPromises()

    const byKey = Object.fromEntries(w.vm.items.map((i: any) => [i.key, i]))
    expect(byKey.disk.status).toBe('warning')
    expect(byKey.memory.status).toBe('warning')
    expect(byKey.disk.detail).toContain('85.0%')
    // 口径：passedCount = 正常 + 需关注（⚠️ 算通过但附带提示）
    expect(w.vm.passedCount).toBe(6)
    expect(w.vm.scorePercent).toBe(100)
    // error=0 但 warning>0 → “基本正常”分支（通过项仍记 6）
    expect(w.vm.verdict.text).toBe('基本正常，2 项指标需关注')
    expect(ElMessage.success).toHaveBeenCalledWith('体检完成：6/6 项通过，2 项需关注')
  })

  it('磁盘 95% / 内存 95% → 异常，触发 warning 级提示与“严重问题”结论', async () => {
    reply({
      ...OK,
      snapshot: { data: { disk_usage: 95, memory_usage: 95 } },
      backup: { data: { lastBackup: null, totalBackups: 0 } },
    })
    const w = factory()
    await flushPromises()
    await w.vm.runCheck()
    await flushPromises()

    const byKey = Object.fromEntries(w.vm.items.map((i: any) => [i.key, i]))
    expect(byKey.disk.status).toBe('error')
    expect(byKey.memory.status).toBe('error')
    expect(byKey.backup.status).toBe('error')
    // 3 项异常 → 通过项 3 < 4 → 严重问题
    expect(w.vm.verdict.text).toBe('存在严重问题，请立即排查异常项目')
    expect(ElMessage.warning).toHaveBeenCalledWith(expect.stringContaining('项异常'))
  })

  it('仅 1 项异常且通过项 ≥ 4 → 结论为“部分异常，建议尽快处理”', async () => {
    reply({ ...OK, backup: { data: { lastBackup: null, totalBackups: 0 } } })
    const w = factory()
    await flushPromises()
    await w.vm.runCheck()
    await flushPromises()

    expect(w.vm.items[3].status).toBe('error')
    expect(w.vm.passedCount).toBe(5)
    expect(w.vm.verdict.text).toBe('部分异常，建议尽快处理 1 个异常项')
  })

  it('异常项过半且通过项不足 4 → 结论为“存在严重问题”', async () => {
    reply({
      ...OK,
      health: new Error('down'),
      snapshot: { data: { disk_usage: 99, memory_usage: 99, disk_used_gb: 1, disk_total_gb: 1, memory_used_mb: 1, memory_total_mb: 1 } },
      backup: { data: { lastBackup: null, totalBackups: 0 } },
      env: { data: { system: {}, missing_packages: ['x'] } },
      security: new Error('down'),
    })
    const w = factory()
    await flushPromises()
    await w.vm.runCheck()
    await flushPromises()

    expect(w.vm.passedCount).toBe(1)
    expect(w.vm.verdict.text).toBe('存在严重问题，请立即排查异常项目')
    expect(w.vm.scorePercent).toBe(17)
  })

  it('体检进行中重复点击被忽略，并展示 running 图标与“检测中”计数', async () => {
    let release: (v: any) => void = () => {}
    const pending = new Promise((resolve) => {
      release = resolve
    })
    mockGet.mockImplementation((url: string) => {
      if (url === '/health') return pending
      return Promise.resolve({ data: {} })
    })

    const w = factory()
    await flushPromises()
    const first = w.vm.runCheck()
    await nextTick()

    expect(w.vm.checking).toBe(true)
    expect(w.text()).toContain('体检中…')
    expect(w.text()).toContain('检测中')
    // 第二次调用直接返回，不会发起新请求
    const before = mockGet.mock.calls.length
    await w.vm.runCheck()
    expect(mockGet.mock.calls.length).toBe(before)

    release({ data: { uptime_seconds: 10 } })
    await first
    await flushPromises()
    expect(w.vm.checking).toBe(false)
  })
})

describe('HealthCheck.vue — 单项判定分支', () => {
  it('备份：时间无效 → 异常；超过 7 天 → 关注；1 天内 → 通过', async () => {
    const stale = new Date(Date.now() - 10 * 86400000).toISOString()
    const fresh = new Date(Date.now() - 86400000).toISOString()

    reply({ ...OK, backup: { data: { lastBackup: 'not-a-date', totalBackups: 2 } } })
    let w = factory()
    await flushPromises()
    await w.vm.runCheck()
    await flushPromises()
    expect(w.vm.items[3].status).toBe('error')
    expect(w.vm.items[3].detail).toContain('无法判断')

    reply({ ...OK, backup: { data: { last_backup: stale, total_backups: 5 } } })
    w = factory()
    await flushPromises()
    await w.vm.runCheck()
    await flushPromises()
    expect(w.vm.items[3].status).toBe('warning')
    expect(w.vm.items[3].detail).toContain('已超过 7 天')

    reply({ ...OK, backup: { data: { lastBackup: fresh, totalBackups: 1 } } })
    w = factory()
    await flushPromises()
    await w.vm.runCheck()
    await flushPromises()
    expect(w.vm.items[3].status).toBe('success')
    expect(w.vm.items[3].detail).toContain('天前')
  })

  it('环境：缺依赖 → 关注；版本字段缺失 → “未检测”', async () => {
    reply({ ...OK, env: { data: { system: {}, missing_packages: ['pandas', 'numpy'] } } })
    const w = factory()
    await flushPromises()
    await w.vm.runCheck()
    await flushPromises()

    expect(w.vm.items[4].status).toBe('warning')
    expect(w.vm.items[4].detail).toContain('缺失依赖 2 个')
    expect(w.vm.items[4].detail).toContain('未检测')
  })

  it('环境：node_version 在顶层、missing_packages 非数组 → 按完整处理', async () => {
    reply({ ...OK, env: { data: { system: { python_version: '3.11' }, node_version: '18.0', missing_packages: 'oops' } } })
    const w = factory()
    await flushPromises()
    await w.vm.runCheck()
    await flushPromises()

    expect(w.vm.items[4].status).toBe('success')
    expect(w.vm.items[4].detail).toContain('Node 18.0')
    expect(w.vm.items[4].detail).toContain('依赖完整')
  })

  it('安全：未启用加密 → 关注；无布尔字段时用 status 兜底', async () => {
    reply({ ...OK, security: { data: { encryption_enabled: false, uptime_seconds: 10 } } })
    let w = factory()
    await flushPromises()
    await w.vm.runCheck()
    await flushPromises()
    expect(w.vm.items[5].status).toBe('warning')
    expect(w.vm.items[5].detail).toContain('未启用')

    reply({ ...OK, security: { data: { status: 'degraded' } } })
    w = factory()
    await flushPromises()
    await w.vm.runCheck()
    await flushPromises()
    expect(w.vm.items[5].status).toBe('success')
    expect(w.vm.items[5].detail).toContain('安全状态：degraded')
  })

  it('请求失败的三种文案回退：detail / message / 未知错误', async () => {
    const withDetail = Object.assign(new Error('x'), { response: { data: { detail: '后端明确原因' } } })
    const withMessage = Object.assign(new Error('x'), { response: { data: { message: '后端提示' } } })
    reply({ ...OK, health: withDetail })
    let w = factory()
    await flushPromises()
    await w.vm.runCheck()
    await flushPromises()
    expect(w.vm.items[0].detail).toBe('检测失败：后端明确原因')

    reply({ ...OK, health: withMessage })
    w = factory()
    await flushPromises()
    await w.vm.runCheck()
    await flushPromises()
    expect(w.vm.items[0].detail).toBe('检测失败：后端提示')

    reply({ ...OK, health: new Error('boom') })
    w = factory()
    await flushPromises()
    await w.vm.runCheck()
    await flushPromises()
    expect(w.vm.items[0].detail).toBe('检测失败：boom')
  })

  it('响应解包四种形态与无 message 的异常都能兜底', async () => {
    // unwrap: res.data.data / res.data / res 本体 / null 四条路径
    reply({
      health: { data: { data: { uptime_seconds: 5 } } },
      snapshot: { disk_usage: 10, memory_usage: 10 },
      backup: { lastBackup: new Date().toISOString(), totalBackups: 1 },
      env: null,
      security: { data: { status: 'ok' } },
    })
    const w = factory()
    await flushPromises()
    await w.vm.runCheck()
    await flushPromises()

    expect(w.vm.items[0].status).toBe('success')
    expect(w.vm.items[1].status).toBe('success')
    expect(w.vm.items[3].status).toBe('success')
    expect(w.vm.items[4].status).toBe('success')

    // markFailed：err 为 null / 无 response / response 无 data 时都回退到“未知错误”
    for (const reason of [null, {}, { response: {} }]) {
      mockGet.mockImplementation(() => Promise.reject(reason))
      const w2 = factory()
      await flushPromises()
      await w2.vm.runCheck()
      await flushPromises()
      expect(w2.vm.items[0].detail).toBe('检测失败：未知错误')
    }
  })

  it('写入本地时间失败不阻断体检完成', async () => {
    storage.set.mockImplementation(() => {
      throw new Error('quota exceeded')
    })
    const w = factory()
    await flushPromises()
    await w.vm.runCheck()
    await flushPromises()
    expect(w.vm.checking).toBe(false)
    expect(w.vm.lastCheckTime).not.toBe('')
  })
})

describe('HealthCheck.vue — 评分颜色与报告导出', () => {
  it('评分颜色：全部通过走 success，多数异常走 danger', async () => {
    let w = factory()
    await flushPromises()
    await w.vm.runCheck()
    await flushPromises()
    expect(w.vm.scoreColor).toBeTruthy()

    reply({
      ...OK,
      health: new Error('x'),
      snapshot: new Error('x'),
      backup: new Error('x'),
      env: new Error('x'),
      security: new Error('x'),
    })
    w = factory()
    await flushPromises()
    await w.vm.runCheck()
    await flushPromises()
    expect(w.vm.scorePercent).toBe(0)
    expect(w.vm.scoreColor).toBeTruthy()
  })

  it('评分颜色分三档：100 走 success、50 走 warning、0 走 danger', async () => {
    const { chartColor } = await import('@/utils/chartColors')

    const w1 = factory()
    await flushPromises()
    await w1.vm.runCheck()
    await flushPromises()
    expect(w1.vm.scorePercent).toBe(100)
    expect(w1.vm.scoreColor).toBe(chartColor('success'))

    // 2 项异常 → 4 项通过 → 67%
    reply({ ...OK, snapshot: { data: { disk_usage: 95, memory_usage: 95 } }, backup: { data: { lastBackup: null, totalBackups: 0 } } })
    const w2 = factory()
    await flushPromises()
    await w2.vm.runCheck()
    await flushPromises()
    expect(w2.vm.scorePercent).toBe(50)
    expect(w2.vm.scoreColor).toBe(chartColor('warning'))

    // 5 项异常 → 1 项通过 → 17%
    reply({ ...OK, health: new Error('x'), snapshot: new Error('x'), backup: new Error('x'), env: new Error('x'), security: new Error('x') })
    const w3 = factory()
    await flushPromises()
    await w3.vm.runCheck()
    await flushPromises()
    expect(w3.vm.scorePercent).toBe(0)
    expect(w3.vm.scoreColor).toBe(chartColor('danger'))
  })

  it('导出报告：生成下载链接、提示成功，并在 100ms 后清理节点、释放 URL', async () => {
    const createObjectURL = vi.fn(() => 'blob:mock')
    const revokeObjectURL = vi.fn()
    Object.defineProperty(URL, 'createObjectURL', { value: createObjectURL, configurable: true })
    Object.defineProperty(URL, 'revokeObjectURL', { value: revokeObjectURL, configurable: true })
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})

    const w = factory()
    await flushPromises()
    await w.vm.runCheck()
    await flushPromises()

    // 假定时器只覆盖 exportReport 内部的 100ms 清理，避免影响前面的 Promise 刷新
    vi.useFakeTimers()
    w.vm.exportReport()
    expect(createObjectURL).toHaveBeenCalled()
    expect(clickSpy).toHaveBeenCalled()
    expect(ElMessage.success).toHaveBeenCalledWith('体检报告已导出')

    vi.advanceTimersByTime(200)
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:mock')
    clickSpy.mockRestore()
  })
})
