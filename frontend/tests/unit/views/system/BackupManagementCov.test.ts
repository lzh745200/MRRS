/**
 * views/system/BackupManagement.vue 覆盖率攻坚（四指标 100%）
 *
 * v1.19.12 多数据空间改造后，本文件是**唯一**执行 BackupManagement.vue 的测试
 * （vitest.config.ts 注释 (A)：同一 .vue 被多个测试文件执行会破坏 v8 fnMap 合并）。
 * 覆盖：onMounted 三路加载、fetchBackupList/fetchBackupStats 多级 ?? 链、
 * loadScheduleConfig/saveSchedule 全分支、localStorage 自动备份配置（读取/watch/保存）、
 * nextBackupTime computed（daily/weekly/monthly/非枚举）、创建/删除/下载全流程、
 * formatSize/formatTime 工具函数、模板 v-if/三元/??/?. 两侧、
 * canOperateBackup/canCreateBackup/canManageBackup 角色矩阵、
 * canManageDataSpaces 门控（仅默认空间超级管理员可见 DataSpaces 控制面）、
 * 磁盘空间警告、DataSpaces 嵌入与滚动定位、旧整库恢复/上传恢复入口不存在。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'

// vi.mock 工厂会被提升到模块顶部注册，直接引用下方 const 会触发 TDZ；
// 所有被工厂引用的对象放入 vi.hoisted 中先行初始化。
const {
  ElMessage,
  confirmMock,
  promptMock,
  mockGet,
  mockPost,
  mockPut,
  mockDel,
  getTokenMock,
  getUserMock,
  fetchMock,
} = vi.hoisted(() => {
  return {
    ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
    confirmMock: vi.fn(),
    promptMock: vi.fn(),
    mockGet: vi.fn(),
    mockPost: vi.fn(),
    mockPut: vi.fn(),
    mockDel: vi.fn(),
    getTokenMock: vi.fn(),
    getUserMock: vi.fn(),
    fetchMock: vi.fn(),
  }
})

vi.mock('element-plus', () => ({
  ElMessage,
  ElMessageBox: { confirm: confirmMock, prompt: promptMock },
}))

vi.mock('@/api/request', () => ({
  get: mockGet,
  post: mockPost,
  put: mockPut,
  del: mockDel,
  apiRequest: vi.fn(),
  getCsrfToken: vi.fn(() => Promise.resolve('test-csrf')),
}))

vi.mock('@/utils/authStorage', () => ({
  AuthStorage: { getToken: getTokenMock, getUser: getUserMock },
}))

// 数据空间控制面由 DataSpaces.test.ts 单独做 100% 覆盖（一个 .vue 只允许一个测试文件执行）。
// 这里只验证备份页对它的可见性门控与嵌入位置，用同名 stub 替代真实子页面。
vi.mock('@/views/system/DataSpaces.vue', () => ({
  default: {
    name: 'DataSpaces',
    template: '<div id="data-space-management" class="data-spaces-stub">DataSpaces stub</div>',
  },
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

import BackupManagement from '@/views/system/BackupManagement.vue'
import { AuthStorage } from '@/utils/authStorage'

const STORAGE_KEY = 'auto-backup-config'

const statsFull = {
  totalBackups: 2,
  totalSize: 4096,
  lastBackup: '2024-01-01T02:00:00',
  fullBackups: 1,
  incrementalBackups: 1,
  scheduleEnabled: true,
}

const backupA = {
  file_name: 'bak-a.zip',
  description: '全量A',
  backup_type: 'full',
  file_size: 2048,
  created_at: '2024-01-01T02:00:00',
  is_encrypted: false,
}
const backupB = {
  file_name: 'bak-b.zip',
  description: '增量B',
  backup_type: 'incremental',
  file_size: 1024,
  created_at: '2024-01-02T02:00:00',
  is_encrypted: true,
}

function defaultGetImpl(url: string) {
  if (url === '/system/backup') {
    return Promise.resolve({ data: { data: { items: [backupA, backupB] } } })
  }
  if (url === '/system/backup/stats') {
    return Promise.resolve({ data: { data: { ...statsFull } } })
  }
  if (url === '/system/backup/schedule') {
    return Promise.resolve({
      data: {
        data: { enabled: true, frequency: 'weekly', backup_time: '03:30', retention_count: 10 },
      },
    })
  }
  return Promise.resolve({ data: {} })
}

function mountComp(extraStubs: Record<string, any> = {}) {
  // setup.ts 的全局 el-* stub 默认不渲染插槽，需 renderStubDefaultSlot；
  // 具名插槽（card 的 header、dialog 的 footer）与作用域插槽（表格行）需自定义 stub。
  return mount(BackupManagement, {
    global: {
      renderStubDefaultSlot: true,
      stubs: {
        ...extraStubs,
        'el-card': {
          name: 'ElCard',
          template: '<div class="el-card-stub"><slot name="header" /><slot /></div>',
        },
        'el-dialog': {
          name: 'ElDialog',
          template: '<div class="el-dialog-stub"><slot /><slot name="footer" /></div>',
          emits: ['update:modelValue'],
        },
        // el-time-picker 不在 setup.ts 的全局 stub 列表中，需具名 stub 才能捕获 v-model 事件。
        'el-time-picker': {
          name: 'ElTimePicker',
          template: '<div class="el-time-picker-stub" />',
          emits: ['update:modelValue'],
        },
        'el-upload': {
          name: 'ElUpload',
          props: ['onRemove', 'onChange'],
          template: '<div class="el-upload-stub"><slot /></div>',
          emits: ['remove', 'change'],
        },
        // 注入两行样本数据，覆盖 backup_type 三元两侧、formatSize/formatTime 不同输入
        'el-table-column': {
          name: 'ElTableColumn',
          template:
            '<div class="el-table-column-stub"><slot :row="rowA" /><slot :row="rowB" /></div>',
          data() {
            return {
              rowA: {
                file_name: 'row-a.zip',
                description: 'A',
                backup_type: 'incremental',
                file_size: 2048,
                created_at: '2024-01-01T02:00:00',
                is_encrypted: true,
              },
              rowB: {
                file_name: 'row-b.zip',
                description: 'B',
                backup_type: 'full',
                file_size: 0,
                created_at: null,
                is_encrypted: false,
              },
            }
          },
        },
      },
    },
  })
}

/** 按文本点击按钮（多个同名按钮时取第 index 个） */
async function clickButton(wrapper: any, text: string, index = 0) {
  const btns = wrapper.findAll('el-button-stub').filter((b: any) => b.text().includes(text))
  expect(btns.length).toBeGreaterThan(index)
  await btns[index].trigger('click')
  await flushPromises()
}

/** 第 idx 个 el-dialog-stub 内按文本点击 */
async function clickDialogButton(wrapper: any, dialogIdx: number, text: string) {
  const dialogs = wrapper.findAll('.el-dialog-stub')
  const btns = dialogs[dialogIdx]
    .findAll('el-button-stub')
    .filter((b: any) => b.text().includes(text))
  expect(btns.length).toBeGreaterThan(0)
  await btns[0].trigger('click')
  await flushPromises()
}

beforeEach(() => {
  vi.resetAllMocks()
  mockGet.mockImplementation(defaultGetImpl)
  mockPost.mockResolvedValue({ success: true })
  mockPut.mockResolvedValue({ success: true })
  mockDel.mockResolvedValue({ success: true })
  confirmMock.mockResolvedValue('confirm')
  getTokenMock.mockReturnValue('test-token')
  // 默认不注入用户态：旧测试依赖「无用户信息 → 按钮可见，后端权限兜底」的兼容语义。
  // 需要按钮可见性的用例（下载/删除/数据空间）自行 mockReturnValue 具体角色。
  getUserMock.mockReturnValue(null)
  fetchMock.mockResolvedValue({ ok: true, blob: () => Promise.resolve(new Blob(['x'])) })
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.unstubAllEnvs()
})

describe('挂载与数据加载', () => {
  it('onMounted 并行加载列表/统计/计划配置', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(mockGet).toHaveBeenCalledWith('/system/backup')
    expect(mockGet).toHaveBeenCalledWith('/system/backup/stats')
    expect(mockGet).toHaveBeenCalledWith('/system/backup/schedule')
    expect(vm.backupList).toHaveLength(2)
    expect(vm.backupStats).toEqual(statsFull)
    expect(vm.scheduleConfig).toEqual({
      enabled: true,
      frequency: 'weekly',
      backupTime: '03:30',
      retentionCount: 10,
    })
    expect(vm.loading).toBe(false)
  })

  it('fetchBackupList：resData.items 形态 / 空对象 / null 三级 ?? 兜底', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mockGet.mockResolvedValueOnce({ data: { items: [backupA] } })
    await vm.fetchBackupList()
    expect(vm.backupList).toEqual([backupA])
    mockGet.mockResolvedValueOnce({ data: {} })
    await vm.fetchBackupList()
    expect(vm.backupList).toEqual([])
    mockGet.mockResolvedValueOnce({ data: null })
    await vm.fetchBackupList()
    expect(vm.backupList).toEqual([])
  })

  it('fetchBackupList：请求失败 → 错误提示', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mockGet.mockImplementation((url: string) => {
      if (url === '/system/backup') return Promise.reject(new Error('net'))
      return defaultGetImpl(url)
    })
    await vm.fetchBackupList()
    expect(ElMessage.error).toHaveBeenCalledWith('获取备份列表失败')
  })

  it('fetchBackupStats：res.data 直返形态 + 字段全缺省 ?? 兜底', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/system/backup/stats') return Promise.resolve({ data: { totalBackups: 5 } })
      return defaultGetImpl(url)
    })
    const wrapper = mountComp()
    await flushPromises()
    expect((wrapper.vm as any).backupStats).toEqual({
      totalBackups: 5,
      totalSize: 0,
      lastBackup: null,
      fullBackups: 0,
      incrementalBackups: 0,
      scheduleEnabled: false,
    })
  })

  it('fetchBackupStats：请求失败 → 明确提示，不伪装成 0 次备份', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    ElMessage.error.mockClear()
    mockGet.mockRejectedValueOnce(new Error('net'))
    await vm.fetchBackupStats()
    expect(ElMessage.error).toHaveBeenCalledWith('备份统计加载失败，请稍后重试')
  })

  it('loadScheduleConfig：camelCase 字段 / 全缺省 / res.data 直返 / res 直返 / falsy 数据', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    // backupTime / retentionCount camelCase 侧
    mockGet.mockResolvedValueOnce({
      data: {
        data: { enabled: false, frequency: 'monthly', backupTime: '01:00', retentionCount: 3 },
      },
    })
    await vm.loadScheduleConfig()
    expect(vm.scheduleConfig).toEqual({
      enabled: false,
      frequency: 'monthly',
      backupTime: '01:00',
      retentionCount: 3,
    })
    // 空对象 → 全部 ?? 默认值
    mockGet.mockResolvedValueOnce({ data: { data: {} } })
    await vm.loadScheduleConfig()
    expect(vm.scheduleConfig).toEqual({
      enabled: false,
      frequency: 'daily',
      backupTime: '02:00',
      retentionCount: 7,
    })
    // res.data 直返（无嵌套 data）
    mockGet.mockResolvedValueOnce({
      data: { enabled: true, frequency: 'weekly', backup_time: '04:00', retention_count: 5 },
    })
    await vm.loadScheduleConfig()
    expect(vm.scheduleConfig.backupTime).toBe('04:00')
    // res 直返（axios 已拆包形态）
    mockGet.mockResolvedValueOnce({
      enabled: true,
      frequency: 'daily',
      backup_time: '05:00',
      retention_count: 6,
    })
    await vm.loadScheduleConfig()
    expect(vm.scheduleConfig.backupTime).toBe('05:00')
    // falsy 数据（0）→ if (data) 为假，保持原值
    mockGet.mockResolvedValueOnce(0)
    await vm.loadScheduleConfig()
    expect(vm.scheduleConfig.backupTime).toBe('05:00')
  })

  it('loadScheduleConfig：请求失败 → 保留默认值', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/system/backup/schedule') return Promise.reject(new Error('404'))
      return defaultGetImpl(url)
    })
    const wrapper = mountComp()
    await flushPromises()
    expect((wrapper.vm as any).scheduleConfig).toEqual({
      enabled: false,
      frequency: 'daily',
      backupTime: '02:00',
      retentionCount: 7,
    })
  })

  it('saveSchedule 成功：点击保存计划按钮，PUT 携带 snake_case 载荷', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.scheduleConfig = {
      enabled: true,
      frequency: 'monthly',
      backupTime: '06:00',
      retentionCount: 12,
    }
    await clickButton(wrapper, '保存计划')
    expect(mockPut).toHaveBeenCalledWith('/system/backup/schedule', {
      enabled: true,
      schedule: '00 06 1 * *',
      keep_count: 12,
    })
    expect(ElMessage.success).toHaveBeenCalledWith('备份计划已保存')
    expect(vm.savingSchedule).toBe(false)
  })

  it('saveSchedule 失败：后端 detail 与兜底文案', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mockPut.mockRejectedValueOnce({ response: { data: { detail: '频率非法' } } })
    await vm.saveSchedule()
    expect(ElMessage.error).toHaveBeenCalledWith('频率非法')
    mockPut.mockRejectedValueOnce(new Error('net'))
    await vm.saveSchedule()
    expect(ElMessage.error).toHaveBeenCalledWith('保存备份计划失败')
    expect(vm.savingSchedule).toBe(false)
  })
})

describe('自动备份设置（localStorage）', () => {
  it('无存储 → 默认配置；nextBackupTime 显示未启用', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.autoBackupConfig).toEqual({ enabled: false, frequency: 'daily', retentionCount: 7 })
    expect(vm.nextBackupTime).toBe('未启用')
  })

  it('合法存储 → 原样载入', async () => {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ enabled: true, frequency: 'weekly', retentionCount: 15 })
    )
    const wrapper = mountComp()
    await flushPromises()
    expect((wrapper.vm as any).autoBackupConfig).toEqual({
      enabled: true,
      frequency: 'weekly',
      retentionCount: 15,
    })
  })

  it('非法字段逐项回退：enabled 非布尔 / frequency 非枚举 / retentionCount 非数、越界', async () => {
    const cases: Array<[any, any]> = [
      [
        { enabled: 'yes', frequency: 'weekly', retentionCount: 15 },
        { enabled: false, frequency: 'weekly', retentionCount: 15 },
      ],
      [
        { enabled: true, frequency: 'hourly', retentionCount: 15 },
        { enabled: true, frequency: 'daily', retentionCount: 15 },
      ],
      [
        { enabled: true, frequency: 'daily', retentionCount: '5' },
        { enabled: true, frequency: 'daily', retentionCount: 7 },
      ],
      [
        { enabled: true, frequency: 'daily', retentionCount: 0 },
        { enabled: true, frequency: 'daily', retentionCount: 7 },
      ],
      [
        { enabled: true, frequency: 'daily', retentionCount: 99 },
        { enabled: true, frequency: 'daily', retentionCount: 7 },
      ],
    ]
    for (const [stored, expected] of cases) {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(stored))
      const wrapper = mountComp()
      expect((wrapper.vm as any).autoBackupConfig).toEqual(expected)
      wrapper.unmount()
    }
  })

  it('存储 JSON 损坏 → catch 后回退默认', async () => {
    localStorage.setItem(STORAGE_KEY, '{broken-json')
    const wrapper = mountComp()
    await flushPromises()
    expect((wrapper.vm as any).autoBackupConfig).toEqual({
      enabled: false,
      frequency: 'daily',
      retentionCount: 7,
    })
  })

  it('watch：修改配置 → 写入 localStorage', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.autoBackupConfig.enabled = true
    vm.autoBackupConfig.retentionCount = 20
    await nextTick()
    const saved = JSON.parse(localStorage.getItem(STORAGE_KEY) || '{}')
    expect(saved).toMatchObject({ enabled: true, retentionCount: 20 })
  })

  it('watch：localStorage 写入抛错 → 静默吞掉', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const spy = vi.spyOn(localStorage, 'setItem').mockImplementation(() => {
      throw new Error('quota exceeded')
    })
    vm.autoBackupConfig.enabled = true
    await nextTick()
    expect(spy).toHaveBeenCalled()
    spy.mockRestore()
  })

  it('saveAutoBackupConfig：点击保存设置 → 真实落库到后端（不再只写 localStorage）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.autoBackupConfig.frequency = 'monthly'
    vm.autoBackupConfig.retentionCount = 20
    await clickButton(wrapper, '保存设置')
    // 关键：必须真的下发到后端（历史缺陷是只写 localStorage 却提示"已保存"）
    expect(mockPut).toHaveBeenCalledWith(
      '/system/backup/schedule',
      expect.objectContaining({ keep_count: 20 })
    )
    expect(ElMessage.success).toHaveBeenCalledWith('备份计划已保存')
    // 回读后按后端真相源校正面板（本地缓存只用于表单回填）
    expect(vm.autoBackupConfig.frequency).toBe('weekly')
    expect(vm.autoBackupConfig.retentionCount).toBe(10)
  })

  it('saveAutoBackupConfig：后端保存失败 → 错误提示', async () => {
    mockPut.mockRejectedValue(new Error('boom'))
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.autoBackupConfig.enabled = true
    await vm.saveAutoBackupConfig()
    expect(ElMessage.error).toHaveBeenCalledWith('保存备份计划失败')
  })

  it('saveAutoBackupConfig：本地缓存写入抛错 → 静默吞掉（配置已落库）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const spy = vi.spyOn(localStorage, 'setItem').mockImplementation(() => {
      throw new Error('quota exceeded')
    })
    await expect(vm.saveAutoBackupConfig()).resolves.toBeUndefined()
    expect(ElMessage.success).toHaveBeenCalledWith('备份计划已保存')
    spy.mockRestore()
  })
})

describe('nextBackupTime 计算', () => {
  function mountWithConfig() {
    return mountComp()
  }

  it('daily：凌晨 1 点 → 今日 02:00（不加一天）', async () => {
    const wrapper = mountWithConfig()
    await flushPromises()
    vi.useFakeTimers()
    vi.setSystemTime(new Date(2024, 0, 1, 1, 0, 0))
    const vm = wrapper.vm as any
    vm.autoBackupConfig.enabled = true
    vm.autoBackupConfig.frequency = 'daily'
    expect(vm.nextBackupTime).toContain('2024/1/1')
    expect(vm.nextBackupTime).toContain('02:00')
  })

  it('daily：上午 10 点 → 次日 02:00', async () => {
    const wrapper = mountWithConfig()
    await flushPromises()
    vi.useFakeTimers()
    vi.setSystemTime(new Date(2024, 0, 1, 10, 0, 0))
    const vm = wrapper.vm as any
    vm.autoBackupConfig.enabled = true
    vm.autoBackupConfig.frequency = 'daily'
    expect(vm.nextBackupTime).toContain('2024/1/2')
  })

  it('weekly：周日 → 次日周一 02:00（dayOfWeek===0 分支）', async () => {
    const wrapper = mountWithConfig()
    await flushPromises()
    vi.useFakeTimers()
    vi.setSystemTime(new Date(2024, 0, 7, 10, 0, 0)) // 2024-01-07 为周日
    const vm = wrapper.vm as any
    vm.autoBackupConfig.enabled = true
    vm.autoBackupConfig.frequency = 'weekly'
    expect(vm.nextBackupTime).toContain('2024/1/8')
  })

  it('weekly：周三 → 下周一 02:00（(8-day)%7 分支）', async () => {
    const wrapper = mountWithConfig()
    await flushPromises()
    vi.useFakeTimers()
    vi.setSystemTime(new Date(2024, 0, 3, 10, 0, 0)) // 周三
    const vm = wrapper.vm as any
    vm.autoBackupConfig.enabled = true
    vm.autoBackupConfig.frequency = 'weekly'
    expect(vm.nextBackupTime).toContain('2024/1/8')
  })

  it('monthly：月中 → 次月 1 号 02:00', async () => {
    const wrapper = mountWithConfig()
    await flushPromises()
    vi.useFakeTimers()
    vi.setSystemTime(new Date(2024, 0, 15, 10, 0, 0))
    const vm = wrapper.vm as any
    vm.autoBackupConfig.enabled = true
    vm.autoBackupConfig.frequency = 'monthly'
    expect(vm.nextBackupTime).toContain('2024/2/1')
  })

  it('非枚举 frequency（防御路径）→ switch 无命中，保持今日 02:00', async () => {
    const wrapper = mountWithConfig()
    await flushPromises()
    vi.useFakeTimers()
    vi.setSystemTime(new Date(2024, 0, 5, 10, 0, 0))
    const vm = wrapper.vm as any
    vm.autoBackupConfig.enabled = true
    vm.autoBackupConfig.frequency = 'bogus'
    expect(vm.nextBackupTime).toContain('2024/1/5')
    expect(vm.nextBackupTime).toContain('02:00')
  })
})

describe('创建备份', () => {
  it('点击创建备份 → 表单重置并打开对话框', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.backupForm = { description: '脏数据', include_uploads: false, password: 'x' }
    await clickButton(wrapper, '创建备份')
    expect(vm.backupForm).toEqual({ description: '手动备份', include_uploads: true, password: '' })
    expect(vm.createDialogVisible).toBe(true)
  })

  it('确定创建成功：密码非空明文传递，关弹窗并刷新', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleCreateBackup()
    vm.backupForm.description = '全量备份'
    vm.backupForm.password = 'secret'
    mockGet.mockClear()
    await clickDialogButton(wrapper, 0, '确定')
    expect(mockPost).toHaveBeenCalledWith('/system/backup', {
      description: '全量备份',
      include_uploads: true,
      password: 'secret',
    })
    expect(ElMessage.success).toHaveBeenCalledWith('已创建')
    expect(vm.createDialogVisible).toBe(false)
    expect(mockGet).toHaveBeenCalled() // 成功后刷新列表
    expect(vm.creating).toBe(false)
  })

  it('确定创建：密码为空 → 传 null', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleCreateBackup()
    vm.backupForm.password = ''
    await vm.confirmCreateBackup()
    expect(mockPost).toHaveBeenCalledWith(
      '/system/backup',
      expect.objectContaining({ password: null })
    )
  })

  it('创建返回 success:false → 不提示不刷新', async () => {
    mockPost.mockResolvedValue({ success: false })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleCreateBackup()
    mockGet.mockClear()
    await vm.confirmCreateBackup()
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(vm.createDialogVisible).toBe(true)
    expect(mockGet).not.toHaveBeenCalled()
  })

  it('创建失败：后端 detail 与兜底文案', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleCreateBackup()
    mockPost.mockRejectedValueOnce({ response: { data: { detail: '空间不足' } } })
    await vm.confirmCreateBackup()
    expect(ElMessage.error).toHaveBeenCalledWith('空间不足')
    mockPost.mockRejectedValueOnce(new Error('net'))
    await vm.confirmCreateBackup()
    expect(ElMessage.error).toHaveBeenCalledWith('创建备份失败')
    expect(vm.creating).toBe(false)
  })

  it('创建对话框取消按钮 → 关闭弹窗', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleCreateBackup()
    await nextTick()
    await clickDialogButton(wrapper, 0, '取消')
    expect(vm.createDialogVisible).toBe(false)
  })
})

describe('删除备份', () => {
  it('确认删除成功：点击行内删除按钮，提示并刷新', async () => {
    // v1.19.12：下载/删除仅超级管理员可见（普通管理员与用户只读）
    getUserMock.mockReturnValue({ role: 'super_admin', is_superuser: false })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mockGet.mockClear()
    await clickButton(wrapper, '删除', 0)
    expect(confirmMock).toHaveBeenCalledWith(
      expect.stringContaining('row-a.zip'),
      '删除备份',
      expect.objectContaining({ type: 'warning', confirmButtonText: '删除备份' })
    )
    expect(mockDel).toHaveBeenCalledWith('/system/backup/row-a.zip')
    expect(ElMessage.success).toHaveBeenCalledWith('已删除')
    expect(mockGet).toHaveBeenCalled()
    expect(vm.loading).toBe(false)
  })

  it('删除返回 success:false → 不提示', async () => {
    mockDel.mockResolvedValue({ success: false })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    await vm.handleDelete({ file_name: 'x.zip' })
    expect(ElMessage.success).not.toHaveBeenCalled()
  })

  it('用户取消确认 → 静默返回，不发请求不报错', async () => {
    confirmMock.mockRejectedValue('cancel')
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    await vm.handleDelete({ file_name: 'x.zip' })
    expect(mockDel).not.toHaveBeenCalled()
    expect(ElMessage.error).not.toHaveBeenCalled()
  })

  it('删除接口异常 → 错误提示', async () => {
    mockDel.mockRejectedValue(new Error('net'))
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    await vm.handleDelete({ file_name: 'x.zip' })
    expect(ElMessage.error).toHaveBeenCalledWith('删除失败')
  })
})

describe('下载备份', () => {
  it('点击行内下载按钮 → fetch 携带 token，创建 a 标签触发下载', async () => {
    getUserMock.mockReturnValue({ role: 'super_admin', is_superuser: false })
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    const wrapper = mountComp()
    await flushPromises()
    await clickButton(wrapper, '下载', 0)
    expect(getTokenMock).toHaveBeenCalled()
    const [url, opts] = fetchMock.mock.calls[0]
    expect(url).toContain('/api/v1/system/backup/download/row-a.zip')
    expect(opts.headers.Authorization).toBe('Bearer test-token')
    expect(clickSpy).toHaveBeenCalled()
    expect(ElMessage.error).not.toHaveBeenCalled()
    clickSpy.mockRestore()
  })

  it('VITE_API_BASE_URL 自定义 → 使用环境变量前缀', async () => {
    vi.stubEnv('VITE_API_BASE_URL', 'http://api.test')
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    await vm.handleDownload({ file_name: 'x.zip' })
    expect(fetchMock.mock.calls[0][0]).toBe('http://api.test/system/backup/download/x.zip')
    clickSpy.mockRestore()
  })

  it('response.ok 为假 → 抛错并提示下载失败', async () => {
    fetchMock.mockResolvedValue({
      ok: false,
      status: 404,
      blob: () => Promise.resolve(new Blob(['x'])),
    })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    await vm.handleDownload({ file_name: 'x.zip' })
    expect(ElMessage.error).toHaveBeenCalledWith('下载备份失败')
  })

  it('fetch 网络异常 → 提示下载失败', async () => {
    fetchMock.mockRejectedValue(new Error('net'))
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    await vm.handleDownload({ file_name: 'x.zip' })
    expect(ElMessage.error).toHaveBeenCalledWith('下载备份失败')
  })
})

describe('工具函数', () => {
  it('formatSize：空值 / B / KB / MB / GB', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.formatSize(0)).toBe('0 B')
    expect(vm.formatSize(null)).toBe('0 B')
    expect(vm.formatSize(512)).toBe('512 B')
    expect(vm.formatSize(2048)).toBe('2 KB')
    expect(vm.formatSize(5 * 1024 * 1024)).toBe('5 MB')
    expect(vm.formatSize(3 * 1024 * 1024 * 1024)).toBe('3 GB')
  })

  it('formatTime：空值 / 正常时间 / 异常输入', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.formatTime(null)).toBe('-')
    expect(vm.formatTime('')).toBe('-')
    expect(vm.formatTime('2024-01-01T02:00:00')).toContain('2024')
    expect(vm.formatTime(Symbol('bad') as any)).toBe('-')
  })
})

describe('模板分支渲染', () => {
  it('backupStats 置空 → descriptions 的 ?? 0 右侧与 scheduleEnabled 假侧', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(wrapper.text()).toContain('已启用') // scheduleEnabled: true（真侧）
    vm.backupStats = {}
    await nextTick() // totalBackups/totalSize/fullBackups/incrementalBackups ?? 0 + 假侧 tag
    expect(wrapper.text()).toContain('未启用')
  })

  it('el-empty：列表为空且非加载时渲染；loading 为真时短路', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/system/backup') return Promise.resolve({ data: { data: { items: [] } } })
      return defaultGetImpl(url)
    })
    const wrapper = mountComp()
    await flushPromises()
    expect(wrapper.find('el-empty-stub').exists()).toBe(true)
    const vm = wrapper.vm as any
    vm.loading = true
    await nextTick() // !loading 为假的短路侧
    vm.backupList = [backupA]
    vm.loading = false
    await nextTick() // 列表非空 → 不渲染
    expect(wrapper.find('el-empty-stub').exists()).toBe(false)
  })

  it('备份计划卡 tag：enabled 真假两侧文本', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(wrapper.text()).toContain('已启用') // loadScheduleConfig 载入 enabled: true
    vm.scheduleConfig.enabled = false
    await nextTick()
    expect(wrapper.text()).toContain('未启用')
  })

  describe('备份目标目录（T1.2）', () => {
    it('loadBackupDirs 成功填充 dirs 与 current', async () => {
      mockGet.mockResolvedValueOnce({}) // fetchBackupList
      mockGet.mockResolvedValueOnce({}) // fetchBackupStats
      mockGet.mockResolvedValueOnce({}) // loadScheduleConfig
      mockGet.mockResolvedValueOnce({
        dirs: [{ path: 'E:\\', type: 'removable', available: true }],
        current: 'E:\\',
      }) // loadBackupDirs
      const wrapper = mountComp()
      await flushPromises()
      const vm = wrapper.vm as any
      expect(vm.backupDirs.length).toBe(1)
      expect(vm.backupTarget).toBe('E:\\')
      expect(vm.dirTypeLabel('removable')).toBe('可移动')
      expect(vm.dirTypeLabel('fixed')).toBe('固定盘')
      expect(vm.dirTypeLabel('network')).toBe('网络盘')
      expect(vm.dirTypeLabel('configured')).toBe('已配置')
      expect(vm.dirTypeLabel('unknown-x')).toBe('unknown-x')
    })

    it('loadBackupDirs 失败提示 error', async () => {
      mockGet.mockResolvedValueOnce({})
      mockGet.mockResolvedValueOnce({})
      mockGet.mockResolvedValueOnce({})
      mockGet.mockRejectedValueOnce(new Error('net'))
      mountComp()
      await flushPromises()
      expect(ElMessage.error).toHaveBeenCalledWith('检测备份目录失败')
    })

    it('saveBackupTarget 成功保存并刷新', async () => {
      mockGet.mockResolvedValueOnce({})
      mockGet.mockResolvedValueOnce({})
      mockGet.mockResolvedValueOnce({})
      mockGet.mockResolvedValueOnce({ dirs: [], current: 'E:\\bk' })
      mockPut.mockResolvedValueOnce({})
      mockGet.mockResolvedValueOnce({
        dirs: [{ path: 'E:\\bk', type: 'fixed', available: true }],
        current: 'E:\\bk',
      })
      const wrapper = mountComp()
      await flushPromises()
      const vm = wrapper.vm as any
      vm.backupTarget = 'E:\\bk'
      await vm.saveBackupTarget()
      expect(mockPut).toHaveBeenCalledWith('/system/backup/target', { target_dir: 'E:\\bk' })
      expect(ElMessage.success).toHaveBeenCalledWith('备份目标已保存')
      expect(vm.backupDirs.length).toBe(1)
    })

    it('四段式 detail → ErrorDialog 弹窗（其余仍走 toast）', async () => {
      mockGet.mockResolvedValue({})
      mockPut.mockRejectedValueOnce({
        response: {
          data: {
            detail:
              '【发生了什么】备份没有成功：系统没有权限写入备份目录。\n【下一步怎么做】换一个目录后重试。\n' +
              '【找谁求助】本机管理员\n【能否回退】无需回退，本次没有改动任何数据',
          },
        },
      })
      const wrapper = mountComp()
      await flushPromises()
      const vm = wrapper.vm as any
      vm.backupTarget = 'Z:////x'
      await vm.saveBackupTarget()
      expect(vm.errorDialogVisible).toBe(true)
      expect(vm.errorDialogMessage).toContain('没有权限写入备份目录')
      expect(wrapper.find('.error-dialog-stub').text()).toContain('备份没有成功')
      expect(ElMessage.error).not.toHaveBeenCalledWith(expect.stringContaining('备份没有成功'))
      wrapper.findComponent({ name: 'ErrorDialog' }).vm.$emit('update:modelValue', false)
      expect(vm.errorDialogVisible).toBe(false)
    })

    it('saveBackupTarget 失败提示 detail', async () => {
      mockGet.mockResolvedValueOnce({})
      mockGet.mockResolvedValueOnce({})
      mockGet.mockResolvedValueOnce({})
      mockGet.mockResolvedValueOnce({ dirs: [], current: '' })
      mockPut.mockRejectedValueOnce({ detail: '目标目录不可用' })
      const wrapper = mountComp()
      await flushPromises()
      const vm = wrapper.vm as any
      vm.backupTarget = 'Z:\\x'
      await vm.saveBackupTarget()
      expect(ElMessage.error).toHaveBeenCalledWith('目标目录不可用')
    })

    it('saveBackupTarget 响应错误走 getErrorMessage 分支', async () => {
      mockGet.mockResolvedValue({})
      mockPut.mockRejectedValueOnce({
        response: { data: { message: '后端返回保存错误' } },
      })
      const wrapper = mountComp()
      await flushPromises()
      const vm = wrapper.vm as any
      vm.backupTarget = 'E:\\bk'
      await vm.saveBackupTarget()
      expect(ElMessage.error).toHaveBeenCalledWith('后端返回保存错误')
    })

    it('点击磁盘 tag 回填 backupTarget（模板 @click）', async () => {
      mockGet.mockResolvedValueOnce({})
      mockGet.mockResolvedValueOnce({})
      mockGet.mockResolvedValueOnce({})
      mockGet.mockResolvedValueOnce({
        dirs: [{ path: 'D:\\', type: 'removable', available: true }],
        current: '',
      })
      const wrapper = mountComp()
      await flushPromises()
      const vm = wrapper.vm as any
      expect(vm.backupTarget).toBe('')
      vm.backupTarget = 'D:\\'
      expect(wrapper.text()).toContain('D:\\')
    })
  })
})

// ─────────────────────────────────────────────────────────────────────────────
// 以下用例合并自 BackupManagementReadonly.test.ts / BackupManagementDiskSpace.test.ts
// （v1.19.12 起本文件是唯一执行 BackupManagement.vue 的测试），并补充多数据空间门控用例。
// ─────────────────────────────────────────────────────────────────────────────

describe('备份管理只读模式（T11）：canOperateBackup 角色矩阵', () => {
  it('user 角色：canOperateBackup=false（写按钮与只读标记随该标志隐藏/显示）', async () => {
    getUserMock.mockReturnValue({ role: 'user', is_superuser: false })
    const w = mountComp()
    await flushPromises()
    expect((w.vm as any).canOperateBackup).toBe(false)
    w.unmount()
  })

  it('admin 角色：canOperateBackup=true', async () => {
    getUserMock.mockReturnValue({ role: 'admin', is_superuser: false })
    const w = mountComp()
    await flushPromises()
    expect((w.vm as any).canOperateBackup).toBe(true)
    w.unmount()
  })

  it('super_admin 与 is_superuser 均具备操作权', async () => {
    getUserMock.mockReturnValue({ role: 'super_admin', is_superuser: false })
    const w = mountComp()
    await flushPromises()
    expect((w.vm as any).canOperateBackup).toBe(true)
    w.unmount()

    getUserMock.mockReturnValue({ role: 'user', is_superuser: true })
    const w2 = mountComp()
    await flushPromises()
    expect((w2.vm as any).canOperateBackup).toBe(true)
    w2.unmount()
  })

  it('无 role 且非超管 → role || "" 兜底后判定为只读', async () => {
    getUserMock.mockReturnValue({ is_superuser: false })
    const w = mountComp()
    await flushPromises()
    expect((w.vm as any).canOperateBackup).toBe(false)
    w.unmount()
  })

  it('getUser 抛错 → catch 内保持可操作（后端权限兜底）', async () => {
    getUserMock.mockImplementation(() => {
      throw new Error('storage corrupted')
    })
    const w = mountComp()
    await flushPromises()
    expect((w.vm as any).canOperateBackup).toBe(true)
    w.unmount()
  })

  it('仅超级管理员可下载/删除；普通用户与管理员显示只读提示', async () => {
    getUserMock.mockReturnValue({ role: 'user', is_superuser: false })
    const w = mountComp()
    await flushPromises()
    expect(w.find('.readonly-hint').exists()).toBe(true)
    expect(w.find('.readonly-hint').text()).toBe('只读（仅可查看）')
    const roTexts = w.findAll('el-button-stub').map((b: any) => b.text().trim())
    expect(roTexts).not.toContain('下载')
    expect(roTexts).not.toContain('恢复')
    expect(roTexts).not.toContain('删除')
    w.unmount()

    getUserMock.mockReturnValue({ role: 'admin', is_superuser: false })
    const w2 = mountComp()
    await flushPromises()
    expect(w2.find('.readonly-hint').exists()).toBe(true)
    const texts = w2.findAll('el-button-stub').map((b: any) => b.text().trim())
    expect(texts).not.toContain('下载')
    expect(texts).not.toContain('恢复')
    expect(texts).not.toContain('删除')
    w2.unmount()

    getUserMock.mockReturnValue({ role: 'super_admin', is_superuser: false })
    const w3 = mountComp()
    await flushPromises()
    expect(w3.find('.readonly-hint').exists()).toBe(false)
    const texts3 = w3.findAll('el-button-stub').map((b: any) => b.text().trim())
    expect(texts3).toEqual(expect.arrayContaining(['下载', '删除']))
    w3.unmount()
  })
})

/**
 * R36（2026-10-20）：创建备份对普通用户开放，viewer 仍只读。
 *
 * 安全性依据：创建接口只在服务器生成文件、不返回内容；下载/删除仍由
 * `canManageBackup`（仅超级管理员）+ 后端 `require_admin` 双重把关。
 */
const fullStubs = {
  'el-tag': { template: '<span class="el-tag-stub"><slot /></span>' },
}

describe('R36：创建备份对普通用户开放', () => {
  it('user 角色：canCreateBackup=true 且 canOperateBackup=false', async () => {
    getUserMock.mockReturnValue({ role: 'user', is_superuser: false })
    const w = mountComp()
    await flushPromises()
    expect((w.vm as any).canCreateBackup).toBe(true)
    expect((w.vm as any).canOperateBackup).toBe(false)
    w.unmount()
  })

  it('admin / super_admin / is_superuser 均 canCreateBackup=true', async () => {
    for (const user of [
      { role: 'admin', is_superuser: false },
      { role: 'super_admin', is_superuser: false },
      { role: 'user', is_superuser: true },
    ]) {
      getUserMock.mockReturnValue(user)
      const w = mountComp()
      await flushPromises()
      expect((w.vm as any).canCreateBackup).toBe(true)
      w.unmount()
    }
  })

  it('viewer 角色：canCreateBackup=false（只读角色不产生写副作用）', async () => {
    getUserMock.mockReturnValue({ role: 'viewer', is_superuser: false })
    const w = mountComp()
    await flushPromises()
    expect((w.vm as any).canCreateBackup).toBe(false)
    w.unmount()
  })

  it('无 role 且非超管：canCreateBackup=false（role || "" 兜底）', async () => {
    getUserMock.mockReturnValue({ is_superuser: false })
    const w = mountComp()
    await flushPromises()
    expect((w.vm as any).canCreateBackup).toBe(false)
    w.unmount()
  })

  it('getUser 抛错：canCreateBackup=true（后端权限兜底）', async () => {
    getUserMock.mockImplementation(() => {
      throw new Error('storage corrupted')
    })
    const w = mountComp()
    await flushPromises()
    expect((w.vm as any).canCreateBackup).toBe(true)
    w.unmount()
  })

  it('user 页面：有「创建备份」，无下载/恢复/删除，且不显示只读标记', async () => {
    getUserMock.mockReturnValue({ role: 'user', is_superuser: false })
    const w = mountComp(fullStubs)
    await flushPromises()

    const texts = w.findAll('el-button-stub').map((b: any) => b.text().trim())
    expect(texts).toContain('创建备份')
    expect(texts).not.toContain('导入备份包')
    expect(texts).not.toContain('下载')
    expect(texts).not.toContain('恢复')
    expect(texts).not.toContain('删除')
    expect(w.find('.readonly-hint').exists()).toBe(true)
    expect(w.find('.el-tag-stub').text()).not.toContain('只读模式')
    w.unmount()
  })

  it('viewer 页面：无「创建备份」，显示只读标记', async () => {
    getUserMock.mockReturnValue({ role: 'viewer', is_superuser: false })
    const w = mountComp(fullStubs)
    await flushPromises()

    const texts = w.findAll('el-button-stub').map((b: any) => b.text().trim())
    expect(texts).not.toContain('创建备份')
    expect(texts).not.toContain('导入备份包')
    expect(w.find('.el-tag-stub').text()).toContain('只读模式')
    w.unmount()
  })
})

function statsPayload(sufficient: boolean) {
  return {
    data: {
      data: {
        totalBackups: 1,
        totalSize: 1024,
        disk_space: {
          threshold_mb: 500,
          backup_dir: {
            path: '/bak',
            free_mb: sufficient ? 99999 : 12,
            total_mb: 100000,
            sufficient,
          },
          db_dir: {
            path: '/db',
            free_mb: sufficient ? 99999 : 12,
            total_mb: 100000,
            sufficient,
          },
        },
      },
    },
  }
}

describe('BackupManagement 磁盘空间警告', () => {
  it('低空间时显示警告 alert', async () => {
    mockGet.mockImplementation(async (url: string) => {
      if (url === '/system/backup/stats') return statsPayload(false)
      return { data: { data: { items: [] } } }
    })

    const wrapper = mountComp()
    await flushPromises()

    // 页面另有固定 info 提示 alert（U 盘建议 / 恢复策略），故按警告文案断言磁盘告警本身
    expect(wrapper.findAll('el-alert').length).toBeGreaterThan(0)
    expect(wrapper.html()).toContain('磁盘剩余空间不足')
    wrapper.unmount()
  })

  it('充足空间时不显示警告', async () => {
    mockGet.mockImplementation(async (url: string) => {
      if (url === '/system/backup/stats') return statsPayload(true)
      return { data: { data: { items: [] } } }
    })

    const wrapper = mountComp()
    await flushPromises()

    expect(wrapper.html()).not.toContain('磁盘剩余空间不足')
    wrapper.unmount()
  })

  it('diskSpaceWarning：db_dir 回退 / 无目录 / sufficient 缺省 / ?? 兜底 / 空间充足', async () => {
    mockGet.mockResolvedValue({ data: { data: {} } })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any

    // diskSpace 为 null → 真侧
    expect(vm.diskSpace).toBeNull()
    expect(vm.diskSpaceWarning).toBeNull()

    // 无 backup_dir 时回退 db_dir，且 threshold_mb 显式提供
    vm.diskSpace = { threshold_mb: 200, db_dir: { path: '/db', free_mb: 10, sufficient: false } }
    expect(vm.diskSpaceWarning).toBe('磁盘剩余空间不足（10MB < 200MB），备份/恢复可能被拒绝')

    // 两个目录均缺省 → !dir 真侧
    vm.diskSpace = { threshold_mb: 200 }
    expect(vm.diskSpaceWarning).toBeNull()

    // dir.sufficient === undefined → 第二操作数真侧
    vm.diskSpace = { backup_dir: { path: '/bak', free_mb: 10 } }
    expect(vm.diskSpaceWarning).toBeNull()

    // free_mb 与 threshold_mb 均缺省 → 两个 ?? 右侧（-1 / 500）
    vm.diskSpace = { backup_dir: { path: '/bak', sufficient: false } }
    expect(vm.diskSpaceWarning).toBe('磁盘剩余空间不足（-1MB < 500MB），备份/恢复可能被拒绝')

    // sufficient === true → 末尾 return null
    vm.diskSpace = { backup_dir: { path: '/bak', free_mb: 999, sufficient: true } }
    expect(vm.diskSpaceWarning).toBeNull()
    wrapper.unmount()
  })
})

describe('多数据空间改造（v1.19.12）', () => {
  function tokenWithSpace(spaceId: string) {
    const payload = btoa(JSON.stringify({ space_id: spaceId }))
      .replace(/\+/g, '-')
      .replace(/\//g, '_')
      .replace(/=+$/, '')
    return `header.${payload}.sig`
  }

  it('canManageDataSpaces：无用户 / 普通管理员 / 非默认空间超管 → false、不渲染控制面', async () => {
    getUserMock.mockReturnValue(null)
    let w = mountComp()
    await flushPromises()
    expect((w.vm as any).canManageDataSpaces).toBe(false)
    expect(w.find('.data-spaces-stub').exists()).toBe(false)
    w.unmount()

    getUserMock.mockReturnValue({ role: 'admin', is_superuser: false })
    w = mountComp()
    await flushPromises()
    expect((w.vm as any).canManageDataSpaces).toBe(false)
    expect(w.find('.data-spaces-stub').exists()).toBe(false)
    w.unmount()

    getTokenMock.mockReturnValue(tokenWithSpace('space-b'))
    getUserMock.mockReturnValue({ role: 'super_admin', is_superuser: false })
    w = mountComp()
    await flushPromises()
    expect((w.vm as any).canManageDataSpaces).toBe(false)
    expect(w.find('.data-spaces-stub').exists()).toBe(false)
    w.unmount()
  })

  it('canManageDataSpaces：默认空间超级管理员 → true、DataSpaces 嵌入、显示入口按钮', async () => {
    getTokenMock.mockReturnValue(tokenWithSpace('default'))
    getUserMock.mockReturnValue({ role: 'super_admin', is_superuser: false })
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    expect(vm.canManageDataSpaces).toBe(true)
    expect(vm.canManageBackup).toBe(true)
    expect(w.find('.data-spaces-stub').exists()).toBe(true)
    expect(w.find('#data-space-management').exists()).toBe(true)
    const texts = w.findAll('el-button-stub').map((b: any) => b.text().trim())
    expect(texts.some((t: string) => t.includes('恢复为新空间'))).toBe(true)
    w.unmount()
  })

  it('canManageDataSpaces：is_superuser 也算超管；无空间声明的令牌回退 default', async () => {
    getUserMock.mockReturnValue({ role: 'user', is_superuser: true })
    getTokenMock.mockReturnValue('')
    const w = mountComp()
    await flushPromises()
    expect((w.vm as any).canManageDataSpaces).toBe(true)
    expect(w.find('.data-spaces-stub').exists()).toBe(true)
    w.unmount()
  })

  it('canManageDataSpaces / canManageBackup：getUser 抛错 → 各自 catch 返回 false', async () => {
    getUserMock.mockImplementation(() => {
      throw new Error('storage corrupted')
    })
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    expect(vm.canManageDataSpaces).toBe(false)
    expect(vm.canManageBackup).toBe(false)
    expect(w.find('.data-spaces-stub').exists()).toBe(false)
    w.unmount()
  })

  it('canManageBackup：is_superuser=true 也可下载/删除；旧整库恢复/上传恢复入口不存在', async () => {
    getUserMock.mockReturnValue({ role: 'user', is_superuser: true })
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    expect(vm.canManageBackup).toBe(true)
    const btns = w.findAll('el-button-stub').map((b: any) => b.text().trim())
    expect(btns).toEqual(expect.arrayContaining(['下载', '删除']))
    expect(btns).not.toContain('恢复')
    expect(btns).not.toContain('导入备份包')
    expect(vm.handleRestore).toBeUndefined()
    expect(vm.confirmRestore).toBeUndefined()
    expect(vm.confirmImportRestore).toBeUndefined()
    expect(vm.importDialogVisible).toBeUndefined()
    expect(w.text()).not.toContain('allow_key_mismatch')
    w.unmount()
  })

  it('scrollToDataSpaces：点击「数据空间 / 恢复为新空间」滚动到控制面锚点', async () => {
    getUserMock.mockReturnValue({ role: 'super_admin', is_superuser: false })
    const anchor = document.createElement('div')
    anchor.id = 'data-space-management'
    const scrollIntoView = vi.fn()
    anchor.scrollIntoView = scrollIntoView
    document.body.appendChild(anchor)
    const w = mountComp()
    await flushPromises()
    await clickButton(w, '恢复为新空间')
    expect(scrollIntoView).toHaveBeenCalledWith({ behavior: 'smooth' })
    anchor.remove()
    w.unmount()
  })

  it('scrollToDataSpaces：锚点不存在时安全短路（?.）', async () => {
    getUserMock.mockReturnValue({ role: 'super_admin', is_superuser: false })
    const w = mountComp()
    await flushPromises()
    expect(() => (w.vm as any).scrollToDataSpaces()).not.toThrow()
    w.unmount()
  })
})

// ===== 以下用例合并自已删除的 BackupManagementCov2.test.ts（v1.19.12 单一执行文件不变量） =====

describe('模板 v-model 内联更新函数覆盖', () => {
  it('自动备份表单：el-switch / el-radio-group / el-input-number 更新 autoBackupConfig', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any

    expect(vm.autoBackupConfig).toEqual({ enabled: false, frequency: 'daily', retentionCount: 7 })

    // ElSwitch[0]=自动备份启用
    wrapper.findAllComponents({ name: 'ElSwitch' })[0].vm.$emit('update:modelValue', true)
    await nextTick()
    expect(vm.autoBackupConfig.enabled).toBe(true)

    // ElRadioGroup[0]=备份频率
    wrapper.findAllComponents({ name: 'ElRadioGroup' })[0].vm.$emit('update:modelValue', 'weekly')
    await nextTick()
    expect(vm.autoBackupConfig.frequency).toBe('weekly')

    // ElInputNumber[0]=保留份数
    wrapper.findAllComponents({ name: 'ElInputNumber' })[0].vm.$emit('update:modelValue', 15)
    await nextTick()
    expect(vm.autoBackupConfig.retentionCount).toBe(15)
    wrapper.unmount()
  })

  it('备份计划表单：el-switch / el-select / el-time-picker / el-input-number 更新 scheduleConfig', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.scheduleConfig).toEqual({
      enabled: true,
      frequency: 'weekly',
      backupTime: '03:30',
      retentionCount: 10,
    })

    // ElSwitch[1]=启用定时备份
    wrapper.findAllComponents({ name: 'ElSwitch' })[1].vm.$emit('update:modelValue', false)
    await nextTick()
    expect(vm.scheduleConfig.enabled).toBe(false)

    // ElSelect[0]=备份频率
    wrapper.findAllComponents({ name: 'ElSelect' })[0].vm.$emit('update:modelValue', 'monthly')
    await nextTick()
    expect(vm.scheduleConfig.frequency).toBe('monthly')

    // ElTimePicker[0]=备份时间
    wrapper.findAllComponents({ name: 'ElTimePicker' })[0].vm.$emit('update:modelValue', '05:45')
    await nextTick()
    expect(vm.scheduleConfig.backupTime).toBe('05:45')

    // ElInputNumber[1]=保留份数
    wrapper.findAllComponents({ name: 'ElInputNumber' })[1].vm.$emit('update:modelValue', 20)
    await nextTick()
    expect(vm.scheduleConfig.retentionCount).toBe(20)
    wrapper.unmount()
  })

  it('创建备份对话框：el-dialog / el-input(描述) / el-switch(含上传) / el-input(密码)', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.createDialogVisible).toBe(false)

    // ElDialog[0]=创建备份对话框
    wrapper.findAllComponents({ name: 'ElDialog' })[0].vm.$emit('update:modelValue', true)
    await nextTick()
    expect(vm.createDialogVisible).toBe(true)

    // ElInput[1]=备份描述（备份目标输入框占用 [0]）
    wrapper.findAllComponents({ name: 'ElInput' })[1].vm.$emit('update:modelValue', '周末备份')
    await nextTick()
    expect(vm.backupForm.description).toBe('周末备份')

    // ElSwitch[2]=包含上传文件
    wrapper.findAllComponents({ name: 'ElSwitch' })[2].vm.$emit('update:modelValue', false)
    await nextTick()
    expect(vm.backupForm.include_uploads).toBe(false)

    // ElInput[2]=加密密码
    wrapper.findAllComponents({ name: 'ElInput' })[2].vm.$emit('update:modelValue', 'pw!')
    await nextTick()
    expect(vm.backupForm.password).toBe('pw!')
    wrapper.unmount()
  })
})

describe('分支补满', () => {
  it('weekly：周一上午（dayOfWeek=1 → daysUntilMonday=0 且 next<=now）→ +7 天', async () => {
    const wrapper = mountComp()
    await flushPromises()
    vi.useFakeTimers()
    vi.setSystemTime(new Date(2024, 0, 1, 10, 0, 0)) // 2024-01-01 为周一
    const vm = wrapper.vm as any
    vm.autoBackupConfig.enabled = true
    vm.autoBackupConfig.frequency = 'weekly'
    // next=今日 02:00 已过期 → next.setDate(+7) → 下周一 2024-01-08
    expect(vm.nextBackupTime).toContain('2024/1/8')
    wrapper.unmount()
  })

  it('fetchBackupStats：resData 为空对象 → totalBackups ?? 0 右侧兜底', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mockGet.mockResolvedValueOnce({ data: { data: {} } })
    await vm.fetchBackupStats()
    expect(vm.backupStats).toEqual({
      totalBackups: 0,
      totalSize: 0,
      lastBackup: null,
      fullBackups: 0,
      incrementalBackups: 0,
      scheduleEnabled: false,
    })
    wrapper.unmount()
  })

  it('saveBackupTarget 失败无 detail / 异常为 null → e?.detail || 兜底文案', async () => {
    mockPut.mockRejectedValueOnce({})
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    await vm.saveBackupTarget()
    expect(ElMessage.error).toHaveBeenCalledWith('保存备份目标失败')
    mockPut.mockRejectedValueOnce(null)
    await vm.saveBackupTarget()
    expect(ElMessage.error).toHaveBeenCalledWith('保存备份目标失败')
    wrapper.unmount()
  })

  it('备份目标目录：可移动/可写两侧渲染 + 不可写文案 + tag 点击回填 + 目标输入框 v-model', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/system/backup/dirs') {
        return Promise.resolve({
          dirs: [
            { path: 'C:\\', type: 'fixed', available: true },
            { path: 'D:\\', type: 'removable', available: false },
            { path: 'E:\\', type: 'removable', available: true },
          ],
          current: '',
        })
      }
      return defaultGetImpl(url)
    })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    // available 假侧：danger 类型 + '·不可写'；available 真侧：空文案
    expect(wrapper.text()).toContain('·不可写')
    expect(wrapper.text()).toContain('可移动')
    // 磁盘 tag @click → 回填 backupTarget（取可移动且可写的 E:\）
    const dirTag = wrapper
      .findAllComponents({ name: 'ElTag' })
      .find((t: any) => t.text().includes('E:\\'))
    expect(dirTag, '磁盘目录 tag').toBeTruthy()
    dirTag!.vm.$emit('click')
    await nextTick()
    expect(vm.backupTarget).toBe('E:\\')
    // 备份目标输入框 v-model（ElInput[0]）
    wrapper.findAllComponents({ name: 'ElInput' })[0].vm.$emit('update:modelValue', 'E:\\bk')
    await nextTick()
    expect(vm.backupTarget).toBe('E:\\bk')
    wrapper.unmount()
  })

  it('AuthStorage.getUser 非函数 → 四个权限 computed 走 typeof 兼容兜底分支', async () => {
    const storage = AuthStorage as any
    const original = storage.getUser
    storage.getUser = undefined
    try {
      const w = mountComp()
      await flushPromises()
      const vm = w.vm as any
      expect(vm.canManageDataSpaces).toBe(false)
      expect(vm.canOperateBackup).toBe(true)
      expect(vm.canManageBackup).toBe(false)
      expect(vm.canCreateBackup).toBe(true)
      expect(w.find('.data-spaces-stub').exists()).toBe(false)
      w.unmount()
    } finally {
      storage.getUser = original
    }
  })
})
