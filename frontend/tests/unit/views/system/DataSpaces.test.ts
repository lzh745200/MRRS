/**
 * views/system/DataSpaces.vue —— 数据空间控制面单测（语句/分支/函数 100%）
 *
 * 覆盖：
 *  - 控制面门控 isControlAdmin（默认空间本地超级管理员 only）
 *  - 初始加载 loadAll / refreshJobs / refreshAuthorizations / loadReviews 的成功与失败分支
 *  - 恢复为新空间（文件/名称/确认密码校验、危险确认取消、成功、无 job_id、失败）
 *  - 导入预授权创建/撤销；复核批准/停用；进入空间；重新登录目标空间
 *  - 纯函数（状态标签、作业告警类型、授权状态、大小格式化、错误消息、pretty 等）
 *  - 3s 轮询定时器及卸载清理
 *
 * 该文件是 DataSpaces.vue 的唯一执行者（其他测试用桩替换该组件，避免 fnMap 合并错位）。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { defineComponent, h, inject, provide, computed, reactive, nextTick } from 'vue'

const m = vi.hoisted(() => ({
  ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
  confirmDanger: vi.fn(),
  pushSafe: vi.fn(),
  useAuthStore: vi.fn(),
  formatTime: vi.fn(),
  getTokenSpaceId: vi.fn(),
  setSelectedSpaceId: vi.fn(),
  setCurrentSpaceId: vi.fn(),
  getSpaces: vi.fn(),
  getRestoreJobs: vi.fn(),
  getRestoreAuthorizations: vi.fn(),
  getSpaceReviews: vi.fn(),
  restoreAsNewSpace: vi.fn(),
  createRestoreAuthorization: vi.fn(),
  revokeRestoreAuthorization: vi.fn(),
  reviewRestoredSpaceUser: vi.fn(),
}))

vi.mock('element-plus', () => ({ ElMessage: m.ElMessage }))
vi.mock('@/stores/auth', () => ({ useAuthStore: m.useAuthStore }))
vi.mock('@/composables/useDangerConfirm', () => ({
  useDangerConfirm: () => ({ confirmDanger: m.confirmDanger }),
}))
vi.mock('@/composables/useRouterSafe', () => ({ useRouterSafe: () => ({ pushSafe: m.pushSafe }) }))
vi.mock('@/utils/dataSpace', () => ({
  setSelectedSpaceId: m.setSelectedSpaceId,
  setCurrentSpaceId: m.setCurrentSpaceId,
  getTokenSpaceId: m.getTokenSpaceId,
}))
vi.mock('@/utils/datetime', () => ({ formatDateTime: m.formatTime }))
vi.mock('@/api/spaces', () => ({
  getSpaces: m.getSpaces,
  getRestoreJobs: m.getRestoreJobs,
  getRestoreAuthorizations: m.getRestoreAuthorizations,
  getSpaceReviews: m.getSpaceReviews,
  restoreAsNewSpace: m.restoreAsNewSpace,
  createRestoreAuthorization: m.createRestoreAuthorization,
  revokeRestoreAuthorization: m.revokeRestoreAuthorization,
  reviewRestoredSpaceUser: m.reviewRestoredSpaceUser,
  enterSpace: vi.fn(),
}))

// 四段式错误弹窗：本文件只验证「四段式 → 弹窗、其余 → toast」的接线，桩替换真实组件
// 避免同一 .vue 被多个测试文件执行（v8 fnMap 分片合并污染）；组件自身行为见 ErrorDialog.test.ts
vi.mock('@/components/common/ErrorDialog.vue', () => ({
  __esModule: true,
  default: {
    name: 'ErrorDialog',
    props: ['modelValue', 'message', 'canDiagnose'],
    template: '<div v-if="modelValue" class="error-dialog-stub">{{ message }}</div>',
  },
}))

import DataSpaces from '@/views/system/DataSpaces.vue'

// ── el-table / el-table-column 桩：把 data 行注入作用域插槽，才能执行行内模板分支 ──
const TABLE_ROWS = Symbol('tableRows')
const ElTableStub = defineComponent({
  name: 'ElTableStub',
  props: { data: { type: Array, default: () => [] } },
  setup(props, { slots }) {
    provide(
      TABLE_ROWS,
      computed(() => props.data as any[])
    )
    return () => h('div', { class: 'el-table-stub' }, slots.default ? slots.default() : [])
  },
})
const ElTableColumnStub = defineComponent({
  name: 'ElTableColumnStub',
  props: { label: { type: String, default: '' } },
  setup(props, { slots }) {
    const rows = inject<ReturnType<typeof computed<any[]>>>(
      TABLE_ROWS,
      computed(() => [])
    )
    return () =>
      h(
        'div',
        { class: 'el-table-column-stub', 'data-label': props.label },
        rows.value.flatMap((row: any) => (slots.default ? (slots.default({ row }) as any) : []))
      )
  },
})

const stubs: Record<string, any> = {
  PageHeader: {
    name: 'PageHeaderStub',
    props: ['title', 'subtitle'],
    template: '<div class="page-header-stub">{{ title }}|{{ subtitle }}</div>',
  },
  'el-card': {
    name: 'ElCardStub',
    template:
      '<section class="el-card-stub"><header class="el-card-header"><slot name="header" /></header><div class="el-card-body"><slot /></div></section>',
  },
  'el-alert': {
    name: 'ElAlertStub',
    props: { title: { type: String, default: '' }, type: { type: String, default: '' } },
    template:
      '<div class="el-alert-stub" :data-type="type"><span class="el-alert-title">{{ title }}</span><slot /></div>',
  },
  'el-button': {
    name: 'ElButtonStub',
    props: { loading: [Boolean, String], disabled: Boolean, type: String },
    template: '<button class="el-button-stub" :data-type="type"><slot /></button>',
  },
  'el-tag': {
    name: 'ElTagStub',
    props: { type: { type: String, default: '' } },
    template: '<span class="el-tag-stub" :data-type="type"><slot /></span>',
  },
  'el-table': ElTableStub,
  'el-table-column': ElTableColumnStub,
}

const defaultSpaces = [
  { id: 'default', display_name: '默认空间', is_default: true, status: 'active' },
  { id: 'space-b', display_name: '第二空间', status: 'active' },
  { id: 'space-c', display_name: '', status: 'quarantined' },
]

let authStore: any
let wrappers: any[] = []

function mountComp() {
  const w = mount(DataSpaces, {
    global: { renderStubDefaultSlot: true, stubs },
  })
  wrappers.push(w)
  return w
}

function freshAuth(over: Record<string, any> = {}) {
  return reactive({
    token: 'tok',
    currentSpaceId: 'default',
    user: { role: 'super_admin' } as any,
    enterDataSpace: vi.fn().mockResolvedValue(undefined),
    logout: vi.fn().mockResolvedValue(undefined),
    ...over,
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  authStore = freshAuth()
  m.useAuthStore.mockReturnValue(authStore)
  m.confirmDanger.mockResolvedValue(true)
  m.pushSafe.mockResolvedValue(undefined)
  m.getTokenSpaceId.mockReturnValue(null)
  m.formatTime.mockImplementation((v: any) => `T(${v ?? ''})`)
  m.getSpaces.mockResolvedValue(defaultSpaces)
  m.getRestoreJobs.mockResolvedValue({ items: [], total: 0 })
  m.getRestoreAuthorizations.mockResolvedValue({ items: [], total: 0 })
  m.getSpaceReviews.mockResolvedValue({ items: [], total: 0 })
  m.restoreAsNewSpace.mockResolvedValue({})
  m.createRestoreAuthorization.mockResolvedValue({})
  m.revokeRestoreAuthorization.mockResolvedValue({})
  m.reviewRestoredSpaceUser.mockResolvedValue({})
})

afterEach(() => {
  wrappers.forEach((w) => {
    try {
      w.unmount()
    } catch {
      /* already unmounted */
    }
  })
  wrappers = []
  vi.useRealTimers()
})

// ────────────────────────────────────────────────────────────────────────────

describe('控制面门控 isControlAdmin', () => {
  it('非默认空间的超管：只显示无权限告警，不加载数据', async () => {
    authStore.currentSpaceId = 'space-b'
    const w = mountComp()
    await flushPromises()
    expect((w.vm as any).isControlAdmin).toBe(false)
    expect(w.find('.el-alert-stub').text()).toContain('只有默认数据空间的活动超级管理员')
    expect(w.find('.spaces-card').exists()).toBe(false)
    expect(m.getSpaces).not.toHaveBeenCalled()
    expect(w.find('.page-header-stub').text()).toContain('数据空间')
  })

  it('普通用户/无用户 即使位于默认空间也不可管理', async () => {
    authStore.user = { role: 'user' }
    let w = mountComp()
    await flushPromises()
    expect((w.vm as any).isControlAdmin).toBe(false)
    expect(m.getSpaces).not.toHaveBeenCalled()

    authStore = freshAuth({ user: null })
    m.useAuthStore.mockReturnValue(authStore)
    w = mountComp()
    await flushPromises()
    expect((w.vm as any).isControlAdmin).toBe(false)
  })

  it('currentSpaceId 为空：回退 JWT 的 space 声明（非默认空间不可管理）', async () => {
    authStore = freshAuth({ currentSpaceId: '', token: 'tok' })
    m.useAuthStore.mockReturnValue(authStore)
    m.getTokenSpaceId.mockReturnValue('space-q')
    const w = mountComp()
    await flushPromises()
    expect(m.getTokenSpaceId).toHaveBeenCalledWith('tok')
    expect((w.vm as any).currentSpaceId).toBe('space-q')
    expect((w.vm as any).isControlAdmin).toBe(false)
  })

  it('is_superuser=true 且令牌声明 default：可管理并触发加载', async () => {
    authStore = freshAuth({
      currentSpaceId: '',
      token: 'tok',
      user: { role: 'user', is_superuser: true },
    })
    m.useAuthStore.mockReturnValue(authStore)
    m.getTokenSpaceId.mockReturnValue('default')
    const w = mountComp()
    await flushPromises()
    expect((w.vm as any).currentSpaceId).toBe('default')
    expect((w.vm as any).isControlAdmin).toBe(true)
    expect(m.getSpaces).toHaveBeenCalledTimes(1)
  })

  it('token 为空串且无 currentSpaceId：回退空串，不可管理', async () => {
    authStore = freshAuth({ currentSpaceId: '', token: '' })
    m.useAuthStore.mockReturnValue(authStore)
    m.getTokenSpaceId.mockReturnValue(null)
    const w = mountComp()
    await flushPromises()
    expect((w.vm as any).currentSpaceId).toBe('')
    expect((w.vm as any).isControlAdmin).toBe(false)
    expect(m.getTokenSpaceId).toHaveBeenCalledWith('')
  })
})

describe('初始加载', () => {
  it('默认空间超管：加载空间/作业/授权，复核列表因未指定空间不请求', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    expect(m.getSpaces).toHaveBeenCalledTimes(1)
    expect(m.getRestoreJobs).toHaveBeenCalledTimes(1)
    expect(m.getRestoreAuthorizations).toHaveBeenCalledTimes(1)
    expect(m.getSpaceReviews).not.toHaveBeenCalled()
    expect(vm.spaces).toHaveLength(3)
    expect(vm.jobs).toEqual([])
    expect(vm.authorizations).toEqual([])
    expect(vm.reviews).toEqual([])
    expect(vm.loading).toBe(false)
    expect(vm.loadError).toBe('')
    // 空间表：默认标签、可进入按钮、禁用提示
    expect(w.html()).toContain('默认')
    expect(w.findAll('.el-button-stub').map((b: any) => b.text().trim())).toContain('进入该空间')
    expect(w.find('.state-hint').text()).toContain('已禁用或隔离的空间不可登录')
    expect(w.find('.state-hint').text()).toContain('space-c（已隔离）')
  })

  it('无禁用/隔离空间：提示走 else 分支', async () => {
    m.getSpaces.mockResolvedValue([defaultSpaces[0]])
    const w = mountComp()
    await flushPromises()
    expect(w.find('.state-hint').text()).toContain('默认空间是当前安装的控制面入口')
    expect(w.find('.el-table-stub').text()).toContain('默认')
  })

  it('loadSpaces 失败：loadError 展示后端 detail；finally 关闭 loading', async () => {
    m.getSpaces.mockRejectedValueOnce({ response: { data: { detail: '空间列表炸了' } } })
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    expect(vm.loadError).toBe('空间列表炸了')
    expect(vm.loading).toBe(false)
    expect(w.find('.el-alert-stub').text()).toContain('空间列表炸了')
  })

  it('loadSpaces 失败且无 detail：兜底文案', async () => {
    m.getSpaces.mockRejectedValueOnce({})
    const w = mountComp()
    await flushPromises()
    expect((w.vm as any).loadError).toBe('加载数据空间失败，请稍后重试')
  })

  it('refreshJobs 失败（message 形态）→ loadError 记作业错误，不使 loadAll reject', async () => {
    m.getRestoreJobs.mockRejectedValueOnce({ response: { data: { message: '作业炸了' } } })
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    expect(vm.loadError).toBe('作业炸了')
    expect(vm.jobsLoading).toBe(false)
    expect(vm.loading).toBe(false)
  })

  it('refreshJobs 失败（error 形态）→ loadError', async () => {
    m.getRestoreJobs.mockRejectedValueOnce({ response: { data: { error: '作业error' } } })
    const w = mountComp()
    await flushPromises()
    expect((w.vm as any).loadError).toBe('作业error')
  })

  it('refreshAuthorizations 失败（Error.message）→ loadError 记授权错误', async () => {
    m.getRestoreAuthorizations.mockRejectedValueOnce(new Error('授权炸了'))
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    expect(vm.loadError).toBe('授权炸了')
    expect(vm.authsLoading).toBe(false)
  })

  it('refreshAuthorizations 失败无消息 → 兜底文案', async () => {
    m.getRestoreAuthorizations.mockRejectedValueOnce({})
    const w = mountComp()
    await flushPromises()
    expect((w.vm as any).loadError).toBe('加载恢复预授权失败，请稍后重试')
  })

  it('refreshJobs 在 jobsLoading 时直接返回', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    m.getRestoreJobs.mockClear()
    vm.jobsLoading = true
    await vm.refreshJobs()
    expect(m.getRestoreJobs).not.toHaveBeenCalled()
    expect(vm.jobsLoading).toBe(true)
  })

  it('refreshJobs：currentJob 命中时合并；completed → 重载空间并自动带出 reviewSpaceId', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    vm.currentJob = { id: 'job-1', status: 'running', display_name: 'X' }
    m.getRestoreJobs.mockResolvedValueOnce({
      items: [{ id: 'job-1', status: 'completed', target_space_id: 'space-b', display_name: 'X' }],
      total: 1,
    })
    m.getSpaceReviews.mockResolvedValueOnce({
      items: [{ username: 'u1', user_id: 1, status: 'pending' }],
      total: 1,
    })
    m.getSpaces.mockClear()
    await vm.refreshJobs()
    expect(vm.currentJob).toEqual({
      id: 'job-1',
      status: 'completed',
      target_space_id: 'space-b',
      display_name: 'X',
    })
    expect(m.getSpaces).toHaveBeenCalledTimes(1)
    expect(vm.reviewSpaceId).toBe('space-b')
    expect(m.getSpaceReviews).toHaveBeenCalledWith('space-b')
    expect(vm.reviews).toEqual([{ username: 'u1', user_id: 1, status: 'pending' }])
  })

  it('refreshJobs：currentJob 未命中保持原对象；completed 但无目标空间不加载复核', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    const original = { id: 'job-x', status: 'completed' }
    vm.currentJob = original
    m.getRestoreJobs.mockResolvedValueOnce({ items: [{ id: 'other', status: 'failed' }], total: 1 })
    m.getSpaceReviews.mockClear()
    await vm.refreshJobs()
    expect(vm.currentJob).toEqual(original)
    expect(m.getSpaceReviews).not.toHaveBeenCalled()
    expect(vm.reviewSpaceId).toBe('')
  })

  it('refreshJobs：completed 后重载空间失败被吞掉；reviewSpaceId 已设置则不覆盖', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    vm.currentJob = { id: 'job-2', status: 'running' }
    vm.reviewSpaceId = 'existing'
    m.getRestoreJobs.mockResolvedValueOnce({
      items: [{ id: 'job-2', status: 'completed', target_space_id: 'space-new' }],
      total: 1,
    })
    m.getSpaces.mockRejectedValueOnce(new Error('reload fail'))
    m.getSpaceReviews.mockClear()
    await vm.refreshJobs()
    expect(vm.reviewSpaceId).toBe('existing')
    expect(m.getSpaceReviews).not.toHaveBeenCalled()
    expect(vm.loadError).toBe('')
  })

  it('loadReviews：指定空间时加载成功；空 spaceId 清空并返回', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    vm.reviewSpaceId = 'space-b'
    m.getSpaceReviews.mockResolvedValueOnce({
      items: [{ username: 'u1', user_id: 1, status: 'pending' }],
      total: 1,
    })
    await vm.loadReviews()
    expect(m.getSpaceReviews).toHaveBeenCalledWith('space-b')
    expect(vm.reviews).toHaveLength(1)
    expect(vm.reviewError).toBe('')
    expect(vm.reviewsLoading).toBe(false)

    vm.reviewError = 'old'
    m.getSpaceReviews.mockClear()
    vm.reviewSpaceId = '   '
    await vm.loadReviews()
    expect(vm.reviews).toEqual([])
    expect(vm.reviewError).toBe('')
    expect(m.getSpaceReviews).not.toHaveBeenCalled()
  })

  it('loadReviews：失败 → reviews 清空、reviewError 记详情；无 detail 用兜底', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    vm.reviewSpaceId = 'space-b'
    m.getSpaceReviews.mockRejectedValueOnce({ response: { data: { detail: '复核列表炸了' } } })
    await vm.loadReviews()
    expect(vm.reviews).toEqual([])
    expect(vm.reviewError).toBe('复核列表炸了')
    expect(vm.reviewsLoading).toBe(false)
    expect(w.find('.reviews-card .el-alert-stub').text()).toContain('复核列表炸了')

    m.getSpaceReviews.mockRejectedValueOnce({})
    await vm.loadReviews()
    expect(vm.reviewError).toBe('加载待复核恢复超级管理员失败')
  })
})

describe('纯函数分支', () => {
  it('statusLabel / statusTagType', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    expect(vm.statusLabel()).toBe('可用')
    expect(vm.statusLabel('active')).toBe('可用')
    expect(vm.statusLabel('restoring')).toBe('恢复中')
    expect(vm.statusLabel('quarantined')).toBe('已隔离')
    expect(vm.statusLabel('completed_pending_review')).toBe('待复核')
    expect(vm.statusLabel('custom-status')).toBe('custom-status')

    expect(vm.statusTagType()).toBe('success')
    expect(vm.statusTagType('active')).toBe('success')
    expect(vm.statusTagType('restoring')).toBe('warning')
    expect(vm.statusTagType('quarantined')).toBe('danger')
    expect(vm.statusTagType('disabled')).toBe('danger')
    expect(vm.statusTagType('staging')).toBe('info')
  })

  it('job* 系列', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    expect(vm.jobSucceeded('completed')).toBe(true)
    expect(vm.jobSucceeded('failed')).toBe(false)
    expect(vm.jobSucceeded()).toBe(false)
    expect(vm.jobActive('pending')).toBe(true)
    expect(vm.jobActive('queued')).toBe(true)
    expect(vm.jobActive('running')).toBe(true)
    expect(vm.jobActive('restoring')).toBe(true)
    expect(vm.jobActive('completed')).toBe(false)
    expect(vm.jobActive()).toBe(false)
    expect(vm.jobAlertType('completed')).toBe('success')
    expect(vm.jobAlertType('failed')).toBe('error')
    expect(vm.jobAlertType('running')).toBe('warning')
    expect(vm.jobAlertType('unknown')).toBe('info')
    expect(vm.jobTagType('failed')).toBe('danger')
    expect(vm.jobTagType('completed')).toBe('success')
    expect(vm.jobTagType('running')).toBe('warning')
    expect(vm.jobTagType('whatever')).toBe('info')
    expect(vm.jobStatusLabel('running')).toBe('处理中（自动刷新）')
    expect(vm.jobStatusLabel('completed')).toBe('已完成')
  })

  it('authorizationStatus 五种状态', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    expect(vm.authorizationStatus({ revoked_at: 'x' })).toEqual({ label: '已撤销', type: 'info' })
    expect(vm.authorizationStatus({ consumed_at: 'x' })).toEqual({ label: '已使用', type: 'info' })
    expect(vm.authorizationStatus({ consumed_job_id: 'j' })).toEqual({
      label: '已使用',
      type: 'info',
    })
    expect(vm.authorizationStatus({ expires_at: '2000-01-01T00:00:00Z' })).toEqual({
      label: '已过期',
      type: 'info',
    })
    expect(vm.authorizationStatus({ expires_at: '2999-01-01T00:00:00Z' })).toEqual({
      label: '有效',
      type: 'success',
    })
    expect(vm.authorizationStatus({})).toEqual({ label: '有效', type: 'success' })
  })

  it('formatSize / pretty / errorMessage', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    expect(vm.formatSize()).toBe('0 B')
    expect(vm.formatSize(0)).toBe('0 B')
    expect(vm.formatSize(-5)).toBe('0 B')
    expect(vm.formatSize(512)).toBe('512 B')
    expect(vm.formatSize(2048)).toBe('2.0 KB')
    expect(vm.formatSize(5 * 1024 * 1024)).toBe('5.0 MB')
    expect(vm.formatSize(3 * 1024 * 1024 * 1024)).toBe('3.00 GB')

    expect(vm.pretty({ a: 1 })).toBe('{\n  "a": 1\n}')
    const circular: any = {}
    circular.self = circular
    expect(vm.pretty(circular)).toBe('[object Object]')

    expect(vm.errorMessage({ response: { data: { detail: 'd' } } }, 'fb')).toBe('d')
    expect(vm.errorMessage({ response: { data: { message: 'm' } } }, 'fb')).toBe('m')
    expect(vm.errorMessage({ response: { data: { error: 'e' } } }, 'fb')).toBe('e')
    expect(vm.errorMessage({ data: { error: 'data-error' } }, 'fb')).toBe('data-error')
    expect(vm.errorMessage(new Error('boom'), 'fb')).toBe('boom')
    expect(vm.errorMessage({ response: { data: { detail: '' } } }, 'fb')).toBe('fb')
    expect(vm.errorMessage({ response: { data: { detail: 123 } } }, 'fb')).toBe('fb')
    expect(vm.errorMessage(null, 'fb')).toBe('fb')
  })

  it('onFileChange：有文件取第一个；空/缺失 files 清空', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    const file = new File(['zipbytes'], 'backup.zip', { type: 'application/zip' })
    vm.onFileChange({ target: { files: [file] } })
    expect(vm.selectedFile).toBe(file)
    vm.onFileChange({ target: { files: [] } })
    expect(vm.selectedFile).toBeNull()
    vm.onFileChange({ target: {} })
    expect(vm.selectedFile).toBeNull()
  })
})

describe('模板渲染分支（作业/授权/复核/当前作业）', () => {
  it('作业行、授权行与当前作业卡片各字段/状态分支', async () => {
    m.getRestoreJobs.mockResolvedValue({
      items: [
        {
          id: 'job-1',
          status: 'completed',
          target_space_id: 'space-b',
          display_name: 'B',
          error_message: 'boom',
          created_at: '2024-01-01',
        },
        { id: 'job-2', status: 'running', created_at: null },
        { id: 'job-3', status: 'failed' },
        { id: 'job-4', status: 'weird' },
      ],
      total: 4,
    })
    m.getRestoreAuthorizations.mockResolvedValue({
      items: [
        { id: 1, grantee_username: 'alice', expires_at: '2999-01-01T00:00:00Z' },
        { id: 2, grantee_user_id: 9, revoked_at: 'x' },
        { id: 3, grantee_username: 'c', consumed_at: 'x' },
        { id: 4, grantee_username: 'd', consumed_job_id: 'j' },
        { id: 5, grantee_username: 'e', expires_at: '2000-01-01T00:00:00Z' },
      ],
      total: 5,
    })
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    const html = w.html()
    expect(html).toContain('处理中（自动刷新）')
    expect(html).toContain('weird')
    expect(html).toContain('已撤销')
    expect(html).toContain('已使用')
    expect(html).toContain('已过期')
    expect(html).toContain('有效')
    expect(html).toContain('alice')
    expect(html).toContain('9') // grantee_user_id 回退
    // 授权操作列：仅「有效」授权显示撤销按钮
    const revokeButtons = w
      .findAll('.el-button-stub')
      .filter((b: any) => b.text().trim() === '撤销')
    expect(revokeButtons.length).toBe(1)
    expect(w.findAll('.el-tag-stub').length).toBeGreaterThan(5)
    expect(m.formatTime).toHaveBeenCalledWith('2024-01-01')

    // 当前作业：completed + 全字段
    vm.currentJob = {
      id: 'job-1',
      status: 'completed',
      target_space_id: 'space-b',
      error_message: 'boom',
      preflight: { a: 1 },
      summary: { b: 2 },
      warnings: ['w1', 'w2'],
    }
    await nextTick()
    const jobHtml = w.find('.job-status').text()
    expect(jobHtml).toContain('恢复作业 job-1：已完成')
    expect(jobHtml).toContain('目标空间：space-b')
    expect(jobHtml).toContain('错误：boom')
    expect(jobHtml).toContain('服务端预检差异')
    expect(jobHtml).toContain('"a": 1')
    expect(jobHtml).toContain('风险提示：w1；w2')
    expect(w.find('.review-steps').exists()).toBe(true)
    expect(w.findAll('.el-button-stub').map((b: any) => b.text().trim())).toContain(
      '重新登录目标空间'
    )

    // 当前作业：completed + backup_summary（无 summary）+ 无目标空间
    vm.currentJob = { id: 'job-2', status: 'completed', backup_summary: { c: 3 } }
    await nextTick()
    const jobHtml2 = w.find('.job-status').text()
    expect(jobHtml2).toContain('"c": 3')
    expect(jobHtml2).not.toContain('目标空间：')
    expect(w.find('.review-steps').exists()).toBe(true)
    expect(w.findAll('.el-button-stub').map((b: any) => b.text().trim())).not.toContain(
      '重新登录目标空间'
    )

    // 当前作业：failed（error 告警类型），无摘要字段
    vm.currentJob = { id: 'job-3', status: 'failed' }
    await nextTick()
    expect(w.find('.job-status').attributes('data-type')).toBe('error')
    expect(w.find('.job-status').text()).toContain('恢复作业 job-3：失败')

    // 当前作业：running（warning）与未知状态（info）
    vm.currentJob = { id: 'job-2', status: 'running' }
    await nextTick()
    expect(w.find('.job-status').attributes('data-type')).toBe('warning')
    vm.currentJob = { id: 'job-4', status: 'weird' }
    await nextTick()
    expect(w.find('.job-status').attributes('data-type')).toBe('info')

    // 无当前作业：告警区隐藏
    vm.currentJob = null
    await nextTick()
    expect(w.find('.job-status').exists()).toBe(false)
    expect(w.find('.review-steps').exists()).toBe(false)
  })

  it('复核行：pending 显示批准/停用按钮；非 pending 显示状态文案；成功/错误提示', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    vm.reviewSpaceId = 'space-b'
    m.getSpaceReviews.mockResolvedValueOnce({
      items: [
        { username: 'u1', user_id: 1, status: 'pending' },
        { user_name: 'u2', user_id: 2, status: 'deferred' },
        { user_id: 3, status: 'pending' },
      ],
      total: 3,
    })
    await vm.loadReviews()
    await nextTick()
    const texts = w.findAll('.el-button-stub').map((b: any) => b.text().trim())
    expect(texts.filter((t: string) => t === '批准保留').length).toBe(2)
    expect(texts.filter((t: string) => t === '停用该超管').length).toBe(2)
    expect(w.find('.reviews-card').text()).toContain('deferred')

    vm.reviewSuccessSpaceId = 'space-b'
    await nextTick()
    expect(w.find('.review-success').text()).toContain('复核操作已提交')
    expect(w.find('.review-success').text()).toContain('重新登录目标空间以刷新会话')
  })

  it('无作业/无授权时 el-empty 出现；loading 时隐藏', async () => {
    const w = mountComp()
    await flushPromises()
    const empties = w.findAll('el-empty-stub')
    expect(empties.length).toBe(3)
    expect(w.html()).toContain('暂无恢复作业')
    expect(w.html()).toContain('暂无预授权')
    expect(w.html()).toContain('当前空间暂无待复核记录')

    const vm = w.vm as any
    vm.jobsLoading = true
    vm.authsLoading = true
    vm.reviewsLoading = true
    await nextTick()
    expect(w.findAll('el-empty-stub').length).toBe(0)
  })
})

describe('模板交互（inline handler 全覆盖）', () => {
  it('点击「进入该空间」触发 handleEnter', async () => {
    const w = mountComp()
    await flushPromises()
    const enterBtn = w.findAll('.el-button-stub').find((b: any) => b.text().trim() === '进入该空间')
    expect(enterBtn).toBeTruthy()
    await enterBtn!.trigger('click')
    await flushPromises()
    expect(authStore.enterDataSpace).toHaveBeenCalledWith('space-b')
    expect(m.pushSafe).toHaveBeenCalledWith('/dashboard')
  })

  it('el-input / el-input-number 的 v-model 更新写回 restoreForm / preauthForm / reviewSpaceId', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    const inputs = w.findAllComponents({ name: 'ElInput' })
    expect(inputs.length).toBe(7)
    const values = ['新名称', 'pw1', 'pw2', '恢复备注', 'grantee1', '预授权备注', 'space-b']
    for (let i = 0; i < inputs.length; i++) {
      await inputs[i].vm.$emit('update:modelValue', values[i])
    }
    await nextTick()
    expect(vm.restoreForm).toMatchObject({
      displayName: '新名称',
      backupPassword: 'pw1',
      confirmPassword: 'pw2',
      note: '恢复备注',
    })
    expect(vm.preauthForm).toMatchObject({ granteeUsername: 'grantee1', note: '预授权备注' })
    expect(vm.reviewSpaceId).toBe('space-b')

    const numberInputs = w.findAllComponents({ name: 'ElInputNumber' })
    expect(numberInputs.length).toBe(1)
    await numberInputs[0].vm.$emit('update:modelValue', 24)
    await nextTick()
    expect(vm.preauthForm.hours).toBe(24)
  })

  it('点击「撤销」触发 revokeAuthorization 并调用撤销接口', async () => {
    m.getRestoreAuthorizations.mockResolvedValue({
      items: [{ id: 7, grantee_username: 'alice', expires_at: '2999-01-01T00:00:00Z' }],
      total: 1,
    })
    const w = mountComp()
    await flushPromises()
    const revokeBtn = w.findAll('.el-button-stub').find((b: any) => b.text().trim() === '撤销')
    expect(revokeBtn).toBeTruthy()
    await revokeBtn!.trigger('click')
    await flushPromises()
    expect(m.revokeRestoreAuthorization).toHaveBeenCalledWith(7)
    expect(m.ElMessage.success).toHaveBeenCalledWith('预授权已撤销')
  })

  it('点击「批准保留」「停用该超管」触发 submitReview 并调用复核接口', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    vm.reviewSpaceId = 'space-b'
    m.getSpaceReviews.mockResolvedValueOnce({
      items: [
        { username: 'u1', user_id: 1, status: 'pending' },
        { username: 'u2', user_id: 2, status: 'pending' },
      ],
      total: 2,
    })
    await vm.loadReviews()
    await nextTick()
    const approveBtn = w.findAll('.el-button-stub').find((b: any) => b.text().trim() === '批准保留')
    expect(approveBtn).toBeTruthy()
    await approveBtn!.trigger('click')
    await flushPromises()
    expect(m.reviewRestoredSpaceUser).toHaveBeenCalledWith('space-b', 1, 'approve')
    expect(m.ElMessage.success).toHaveBeenCalledWith('已批准保留')

    // approve 成功后会重载复核列表（默认返回空），重新填充一条 pending 记录再点停用
    m.getSpaceReviews.mockResolvedValueOnce({
      items: [{ username: 'u2', user_id: 2, status: 'pending' }],
      total: 1,
    })
    await vm.loadReviews()
    await nextTick()
    const deactivateBtn = w
      .findAll('.el-button-stub')
      .find((b: any) => b.text().trim() === '停用该超管')
    expect(deactivateBtn).toBeTruthy()
    await deactivateBtn!.trigger('click')
    await flushPromises()
    expect(m.reviewRestoredSpaceUser).toHaveBeenCalledWith('space-b', 2, 'deactivate')
    expect(m.ElMessage.success).toHaveBeenCalledWith('已停用该超管')
  })

  it('点击当前作业 / 复核成功提示里的「重新登录目标空间」触发 reloginSpace', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    vm.currentJob = { id: 'job-1', status: 'completed', target_space_id: 'space-b' }
    await nextTick()
    const jobBtn = w
      .findAll('.el-button-stub')
      .find((b: any) => b.text().trim() === '重新登录目标空间')
    expect(jobBtn).toBeTruthy()
    await jobBtn!.trigger('click')
    await flushPromises()
    expect(authStore.logout).toHaveBeenCalledTimes(1)
    expect(m.pushSafe).toHaveBeenCalledWith('/login')
    expect(m.setSelectedSpaceId).toHaveBeenCalledWith('space-b')
    expect(m.setCurrentSpaceId).toHaveBeenCalledWith('')

    vm.reviewSuccessSpaceId = 'space-c'
    await nextTick()
    const successBtn = w.find('.review-success .el-button-stub')
    expect(successBtn.exists()).toBe(true)
    await successBtn.trigger('click')
    await flushPromises()
    expect(authStore.logout).toHaveBeenCalledTimes(2)
    expect(m.setSelectedSpaceId).toHaveBeenCalledWith('space-c')
  })
})

describe('handleEnter', () => {
  it('取消确认：不调用 enterDataSpace', async () => {
    const w = mountComp()
    await flushPromises()
    m.confirmDanger.mockResolvedValueOnce(false)
    await (w.vm as any).handleEnter({ id: 'space-b', display_name: 'B' })
    expect(m.confirmDanger).toHaveBeenCalledWith(
      expect.objectContaining({ title: '进入其他数据空间', confirmButtonText: '进入该空间' })
    )
    expect(authStore.enterDataSpace).not.toHaveBeenCalled()
    expect(m.pushSafe).not.toHaveBeenCalled()
  })

  it('确认后进入空间并跳转 /dashboard；display_name 缺失用 id', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    await vm.handleEnter({ id: 'space-b', display_name: '第二空间' })
    expect(authStore.enterDataSpace).toHaveBeenCalledWith('space-b')
    expect(m.ElMessage.success).toHaveBeenCalledWith('已进入 第二空间')
    expect(m.pushSafe).toHaveBeenCalledWith('/dashboard')
    expect(vm.enteringId).toBe('')

    m.pushSafe.mockClear()
    await vm.handleEnter({ id: 'space-b' })
    expect(m.ElMessage.success).toHaveBeenLastCalledWith('已进入 space-b')
    expect(m.pushSafe).toHaveBeenCalledWith('/dashboard')
  })

  it('进入失败：详情优先，无详情兜底；loading 状态复位', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    authStore.enterDataSpace.mockRejectedValueOnce({
      response: { data: { detail: '进入失败原因' } },
    })
    await vm.handleEnter({ id: 'space-b', display_name: 'B' })
    expect(m.ElMessage.error).toHaveBeenCalledWith('进入失败原因')
    expect(vm.enteringId).toBe('')
    expect(m.pushSafe).not.toHaveBeenCalled()

    authStore.enterDataSpace.mockRejectedValueOnce({})
    await vm.handleEnter({ id: 'space-b' })
    expect(m.ElMessage.error).toHaveBeenLastCalledWith('进入数据空间失败')
  })
})

describe('submitRestore 恢复为新空间', () => {
  it('表单校验：未选文件 / 无名称 / 无确认密码 逐项 warning', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    await vm.submitRestore()
    expect(m.ElMessage.warning).toHaveBeenLastCalledWith('请先选择备份包')
    expect(m.confirmDanger).not.toHaveBeenCalled()

    vm.selectedFile = new File(['z'], 'b.zip')
    await vm.submitRestore()
    expect(m.ElMessage.warning).toHaveBeenLastCalledWith('请填写新空间名称')

    vm.restoreForm.displayName = '新空间'
    await vm.submitRestore()
    expect(m.ElMessage.warning).toHaveBeenLastCalledWith('请输入当前管理员登录密码以确认本次操作')
    expect(m.restoreAsNewSpace).not.toHaveBeenCalled()
  })

  it('危险确认取消：不调用恢复 API', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    vm.selectedFile = new File(['z'], 'b.zip')
    vm.restoreForm.displayName = '新空间'
    vm.restoreForm.confirmPassword = 'pw'
    m.confirmDanger.mockResolvedValueOnce(false)
    await vm.submitRestore()
    expect(m.confirmDanger).toHaveBeenCalledWith(
      expect.objectContaining({
        title: '确认恢复为新数据空间',
        typedConfirmation: '新空间',
        confirmButtonText: '确认恢复为新空间',
      })
    )
    expect(m.restoreAsNewSpace).not.toHaveBeenCalled()
    expect(vm.restoring).toBe(false)
  })

  it('恢复成功：job_id 优先，清空密码与文件，刷新作业/授权', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    const file = new File(['z'], 'b.zip')
    vm.selectedFile = file
    vm.restoreForm.displayName = '  新空间  '
    vm.restoreForm.backupPassword = 'bp'
    vm.restoreForm.note = '  说明  '
    vm.restoreForm.confirmPassword = 'pw'
    m.restoreAsNewSpace.mockResolvedValueOnce({
      job_id: 'job-1',
      status: 'running',
      target_space_id: 'space-n',
    })
    m.getRestoreJobs.mockClear()
    m.getRestoreAuthorizations.mockClear()
    await vm.submitRestore()
    expect(m.restoreAsNewSpace).toHaveBeenCalledWith({
      display_name: '新空间',
      backup_file: file,
      password: 'bp',
      note: '说明',
      confirmPassword: 'pw',
    })
    expect(vm.currentJob).toEqual({
      id: 'job-1',
      status: 'running',
      target_space_id: 'space-n',
      display_name: '新空间',
    })
    expect(m.ElMessage.success).toHaveBeenCalledWith('恢复任务已受理，正在后台处理')
    expect(vm.restoreForm.confirmPassword).toBe('')
    expect(vm.selectedFile).toBeNull()
    expect(vm.restoring).toBe(false)
    expect(m.getRestoreJobs).toHaveBeenCalledTimes(1)
    expect(m.getRestoreAuthorizations).toHaveBeenCalledTimes(1)
    expect(vm.fileInputEl.value).toBe('')
  })

  it('恢复成功：可选参数空 → password/note 为 undefined；id 回退；status 默认 pending', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    vm.fileInputEl = null
    const file = new File(['z'], 'b.zip')
    vm.selectedFile = file
    vm.restoreForm.displayName = 'N'
    vm.restoreForm.confirmPassword = 'pw'
    m.restoreAsNewSpace.mockResolvedValueOnce({ id: 77 })
    await vm.submitRestore()
    expect(m.restoreAsNewSpace).toHaveBeenCalledWith({
      display_name: 'N',
      backup_file: file,
      password: undefined,
      note: undefined,
      confirmPassword: 'pw',
    })
    expect(vm.currentJob.id).toBe('77')
    expect(vm.currentJob.status).toBe('pending')
    expect(vm.currentJob.target_space_id).toBeUndefined()
  })

  it('恢复结果无 job_id → 抛错并展示；catch 中再次刷新授权', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    vm.selectedFile = new File(['z'], 'b.zip')
    vm.restoreForm.displayName = 'N'
    vm.restoreForm.confirmPassword = 'pw'
    m.restoreAsNewSpace.mockResolvedValueOnce({})
    m.getRestoreAuthorizations.mockClear()
    await vm.submitRestore()
    expect(vm.loadError).toBe('恢复任务已提交但服务端未返回作业编号，请刷新作业列表确认')
    expect(m.ElMessage.error).toHaveBeenCalledWith(vm.loadError)
    expect(m.getRestoreAuthorizations).toHaveBeenCalledTimes(1)
    expect(vm.restoring).toBe(false)
  })

  it('恢复 API 失败为四段式 detail → 弹 ErrorDialog（不弹 toast）', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    vm.selectedFile = new File(['z'], 'b.zip')
    vm.restoreForm.displayName = 'N'
    vm.restoreForm.confirmPassword = 'pw'
    const detail =
      '【发生了什么】恢复没有完成：新空间未启用，当前数据未受影响。\n【下一步怎么做】重新发起恢复。\n' +
      '【找谁求助】技术支持（请附诊断包）\n【能否回退】可以——当前空间保持原样，可继续正常使用'
    m.restoreAsNewSpace.mockRejectedValueOnce({ response: { data: { detail } } })
    m.ElMessage.error.mockClear()
    await vm.submitRestore()
    expect(vm.errorDialogVisible).toBe(true)
    expect(vm.errorDialogMessage).toBe(detail)
    expect(w.find('.error-dialog-stub').text()).toContain('恢复没有完成')
    expect(m.ElMessage.error).not.toHaveBeenCalled()
    w.findComponent({ name: 'ErrorDialog' }).vm.$emit('update:modelValue', false)
    expect(vm.errorDialogVisible).toBe(false)
  })

  it('恢复 API 失败：detail 优先 / 兜底文案，并刷新授权', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    vm.selectedFile = new File(['z'], 'b.zip')
    vm.restoreForm.displayName = 'N'
    vm.restoreForm.confirmPassword = 'pw'
    m.restoreAsNewSpace.mockRejectedValueOnce({ response: { data: { detail: '恢复失败详情' } } })
    m.getRestoreAuthorizations.mockClear()
    await vm.submitRestore()
    expect(vm.loadError).toBe('恢复失败详情')
    expect(m.ElMessage.error).toHaveBeenCalledWith('恢复失败详情')
    expect(m.getRestoreAuthorizations).toHaveBeenCalledTimes(1)

    m.restoreAsNewSpace.mockRejectedValueOnce({})
    await vm.submitRestore()
    expect(vm.loadError).toBe('提交恢复为新空间失败')
    expect(m.ElMessage.error).toHaveBeenLastCalledWith('提交恢复为新空间失败')
    expect(vm.restoring).toBe(false)
  })
})

describe('createPreauthorization', () => {
  it('用户名为空 → warning；确认取消 → 不调用 API', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    await vm.createPreauthorization()
    expect(m.ElMessage.warning).toHaveBeenLastCalledWith('请填写被授权账号')
    vm.preauthForm.granteeUsername = ' alice '
    m.confirmDanger.mockResolvedValueOnce(false)
    await vm.createPreauthorization()
    expect(m.confirmDanger).toHaveBeenCalledWith(
      expect.objectContaining({ title: '创建导入预授权', typedConfirmation: 'alice' })
    )
    expect(m.createRestoreAuthorization).not.toHaveBeenCalled()
  })

  it('创建成功：note 为空传 undefined，clears 表单并刷新授权', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    vm.preauthForm.granteeUsername = ' alice '
    m.getRestoreAuthorizations.mockClear()
    const before = Date.now()
    await vm.createPreauthorization()
    const payload = m.createRestoreAuthorization.mock.calls[0][0]
    expect(payload.grantee_username).toBe('alice')
    expect(payload.note).toBeUndefined()
    const expires = new Date(payload.expires_at).getTime()
    expect(expires).toBeGreaterThanOrEqual(before + 24 * 3600 * 1000 - 1000)
    expect(expires).toBeLessThanOrEqual(Date.now() + 24 * 3600 * 1000 + 1000)
    expect(m.ElMessage.success).toHaveBeenCalledWith('导入预授权已创建')
    expect(vm.preauthForm.granteeUsername).toBe('')
    expect(vm.preauthForm.note).toBe('')
    expect(m.getRestoreAuthorizations).toHaveBeenCalledTimes(1)
    expect(vm.creatingAuth).toBe(false)
  })

  it('创建成功：带 note 与自定义小时；失败 detail / 兜底', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    vm.preauthForm.granteeUsername = 'bob'
    vm.preauthForm.note = '  备注  '
    vm.preauthForm.hours = 2
    const before = Date.now()
    await vm.createPreauthorization()
    const payload = m.createRestoreAuthorization.mock.calls[0][0]
    expect(payload.note).toBe('备注')
    const expires = new Date(payload.expires_at).getTime()
    expect(expires).toBeGreaterThanOrEqual(before + 2 * 3600 * 1000 - 1000)
    expect(expires).toBeLessThanOrEqual(Date.now() + 2 * 3600 * 1000 + 1000)

    vm.preauthForm.granteeUsername = 'carol'
    m.confirmDanger.mockResolvedValue(true)
    m.createRestoreAuthorization.mockRejectedValueOnce({
      response: { data: { detail: '创建炸了' } },
    })
    await vm.createPreauthorization()
    expect(vm.loadError).toBe('创建炸了')
    expect(m.ElMessage.error).toHaveBeenCalledWith('创建炸了')
    expect(vm.creatingAuth).toBe(false)

    vm.preauthForm.granteeUsername = 'carol'
    m.createRestoreAuthorization.mockRejectedValueOnce({})
    await vm.createPreauthorization()
    expect(vm.loadError).toBe('创建预授权失败')
  })
})

describe('revokeAuthorization', () => {
  it('确认取消不撤销；确认成功后撤销并刷新', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    m.confirmDanger.mockResolvedValueOnce(false)
    await vm.revokeAuthorization({ id: 1, grantee_username: 'alice' })
    expect(m.revokeRestoreAuthorization).not.toHaveBeenCalled()

    m.confirmDanger.mockResolvedValueOnce(true)
    m.getRestoreAuthorizations.mockClear()
    await vm.revokeAuthorization({ id: 1, grantee_username: 'alice' })
    expect(m.confirmDanger).toHaveBeenLastCalledWith(
      expect.objectContaining({
        title: '撤销导入预授权',
        confirmButtonText: '撤销预授权',
        message: expect.stringContaining('alice'),
      })
    )
    expect(m.revokeRestoreAuthorization).toHaveBeenCalledWith(1)
    expect(m.ElMessage.success).toHaveBeenCalledWith('预授权已撤销')
    expect(m.getRestoreAuthorizations).toHaveBeenCalledTimes(1)
  })

  it('被授权人只填 user_id 时消息回退；撤销失败 detail / 兜底', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    await vm.revokeAuthorization({ id: 2, grantee_user_id: 7 })
    expect(m.confirmDanger).toHaveBeenLastCalledWith(
      expect.objectContaining({ message: expect.stringContaining('7') })
    )
    m.revokeRestoreAuthorization.mockRejectedValueOnce({
      response: { data: { detail: '撤销炸了' } },
    })
    await vm.revokeAuthorization({ id: 3, grantee_username: 'c' })
    expect(m.ElMessage.error).toHaveBeenCalledWith('撤销炸了')
    m.revokeRestoreAuthorization.mockRejectedValueOnce({})
    await vm.revokeAuthorization({ id: 3, grantee_username: 'c' })
    expect(m.ElMessage.error).toHaveBeenLastCalledWith('撤销预授权失败')
  })
})

describe('submitReview', () => {
  it('未填目标空间 → warning；确认取消不调用 API', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    await vm.submitReview({ user_id: 1, username: 'alice' }, 'approve')
    expect(m.ElMessage.warning).toHaveBeenLastCalledWith('请先填写已恢复的目标空间 ID')
    vm.reviewSpaceId = 'space-b'
    m.confirmDanger.mockResolvedValueOnce(false)
    await vm.submitReview({ user_id: 1, username: 'alice' }, 'approve')
    expect(m.reviewRestoredSpaceUser).not.toHaveBeenCalled()
  })

  it('批准成功：username 优先，设置 reviewSuccessSpaceId 并重载复核列表', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    vm.reviewSpaceId = 'space-b'
    m.getSpaceReviews.mockClear()
    await vm.submitReview({ user_id: 11, username: 'alice', status: 'pending' }, 'approve')
    expect(m.confirmDanger).toHaveBeenLastCalledWith(
      expect.objectContaining({
        title: '批准恢复超级管理员',
        typedConfirmation: 'alice',
        confirmButtonText: '批准保留',
      })
    )
    expect(m.reviewRestoredSpaceUser).toHaveBeenCalledWith('space-b', 11, 'approve')
    expect(m.ElMessage.success).toHaveBeenCalledWith('已批准保留')
    expect(vm.reviewSuccessSpaceId).toBe('space-b')
    expect(m.getSpaceReviews).toHaveBeenCalledWith('space-b')
  })

  it('停用成功：user_name 回退；失败 detail / 兜底', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    vm.reviewSpaceId = 'space-c'
    await vm.submitReview({ user_id: 12, user_name: 'bob', status: 'pending' }, 'deactivate')
    expect(m.reviewRestoredSpaceUser).toHaveBeenCalledWith('space-c', 12, 'deactivate')
    expect(m.ElMessage.success).toHaveBeenCalledWith('已停用该超管')
    expect(vm.reviewSuccessSpaceId).toBe('space-c')

    m.reviewRestoredSpaceUser.mockRejectedValueOnce({ message: '复核炸了' })
    await vm.submitReview({ user_id: 13, status: 'pending' }, 'approve')
    expect(m.ElMessage.error).toHaveBeenCalledWith('复核炸了')
    m.reviewRestoredSpaceUser.mockRejectedValueOnce({})
    await vm.submitReview({ user_id: 13, status: 'pending' }, 'deactivate')
    expect(m.ElMessage.error).toHaveBeenLastCalledWith('提交复核失败')
  })
})

describe('reloginSpace', () => {
  it('空 spaceId 直接返回；确认取消不清理会话', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    await vm.reloginSpace('')
    expect(m.confirmDanger).not.toHaveBeenCalled()
    m.confirmDanger.mockResolvedValueOnce(false)
    await vm.reloginSpace('space-b')
    expect(m.setSelectedSpaceId).not.toHaveBeenCalled()
    expect(authStore.logout).not.toHaveBeenCalled()
  })

  it('确认后设置选中空间、清当前空间、登出并回登录页', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    await vm.reloginSpace('space-b')
    expect(m.confirmDanger).toHaveBeenLastCalledWith(
      expect.objectContaining({ title: '重新登录目标空间', confirmButtonText: '退出并重新登录' })
    )
    expect(m.setSelectedSpaceId).toHaveBeenCalledWith('space-b')
    expect(m.setCurrentSpaceId).toHaveBeenCalledWith('')
    expect(authStore.logout).toHaveBeenCalled()
    expect(m.pushSafe).toHaveBeenCalledWith('/login')
  })

  it('logout 抛错：仍继续跳转登录页', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    authStore.logout.mockRejectedValueOnce(new Error('logout fail'))
    await vm.reloginSpace('space-b')
    expect(m.pushSafe).toHaveBeenCalledWith('/login')
  })
})

describe('3s 轮询与卸载清理', () => {
  it('有活动作业时每 3s 刷新；无活动作业不刷新', async () => {
    vi.useFakeTimers()
    m.getRestoreJobs.mockResolvedValue({
      items: [{ id: 'j1', status: 'running' }],
      total: 1,
    })
    const w = mountComp()
    await flushPromises()
    expect(m.getRestoreJobs).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(3000)
    await flushPromises()
    expect(m.getRestoreJobs).toHaveBeenCalledTimes(2)
    w.unmount()
    await vi.advanceTimersByTimeAsync(9000)
    expect(m.getRestoreJobs).toHaveBeenCalledTimes(2)
  })

  it('作业全部 completed：定时器到点不发起刷新', async () => {
    vi.useFakeTimers()
    m.getRestoreJobs.mockResolvedValue({ items: [{ id: 'j1', status: 'completed' }], total: 1 })
    const w = mountComp()
    await flushPromises()
    await vi.advanceTimersByTimeAsync(3000)
    await flushPromises()
    expect(m.getRestoreJobs).toHaveBeenCalledTimes(1)
    w.unmount()
  })

  it('loading 为 true 时轮询跳过', async () => {
    vi.useFakeTimers()
    m.getRestoreJobs.mockResolvedValue({ items: [{ id: 'j1', status: 'pending' }], total: 1 })
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    vm.loading = true
    await vi.advanceTimersByTimeAsync(3000)
    expect(m.getRestoreJobs).toHaveBeenCalledTimes(1)
    vm.loading = false
    await vi.advanceTimersByTimeAsync(3000)
    await flushPromises()
    expect(m.getRestoreJobs).toHaveBeenCalledTimes(2)
    w.unmount()
  })

  it('上一次刷新未完成（polling=true）时后续定时器跳过；完成后恢复', async () => {
    vi.useFakeTimers()
    m.getRestoreJobs.mockResolvedValueOnce({ items: [{ id: 'j1', status: 'running' }], total: 1 })
    const w = mountComp()
    await flushPromises()
    let resolveNext!: (value: any) => void
    m.getRestoreJobs.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveNext = resolve
        })
    )
    await vi.advanceTimersByTimeAsync(3000)
    expect(m.getRestoreJobs).toHaveBeenCalledTimes(2)
    await vi.advanceTimersByTimeAsync(3000)
    expect(m.getRestoreJobs).toHaveBeenCalledTimes(2)
    resolveNext({ items: [{ id: 'j1', status: 'completed' }], total: 1 })
    await flushPromises()
    await vi.advanceTimersByTimeAsync(3000)
    expect(m.getRestoreJobs).toHaveBeenCalledTimes(2)
    w.unmount()
  })

  it('非控制面管理员：不启动轮询', async () => {
    vi.useFakeTimers()
    authStore = freshAuth({ currentSpaceId: 'space-b' })
    m.useAuthStore.mockReturnValue(authStore)
    const w = mountComp()
    await flushPromises()
    await vi.advanceTimersByTimeAsync(9000)
    expect(m.getRestoreJobs).not.toHaveBeenCalled()
    w.unmount()
  })
})
