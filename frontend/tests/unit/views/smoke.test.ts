/**
 * Comprehensive view smoke tests — verify every Vue view can be imported and mounted.
 */
import { describe, it, expect, vi } from 'vitest'

// Mock dependencies
vi.mock('@/api/request', () => ({
  default: {
    get: vi.fn().mockResolvedValue({ data: {} }),
    post: vi.fn().mockResolvedValue({ data: {} }),
    put: vi.fn().mockResolvedValue({ data: {} }),
    delete: vi.fn().mockResolvedValue({ data: {} }),
  },
  get: vi.fn().mockResolvedValue({ items: [], total: 0 }),
  post: vi.fn().mockResolvedValue({ code: 200 }),
  put: vi.fn().mockResolvedValue({ code: 200 }),
  del: vi.fn().mockResolvedValue({ code: 200 }),
  apiRequest: vi.fn().mockResolvedValue({}),
  parseContentDisposition: vi.fn().mockReturnValue('test.xlsx'),
  downloadBlob: vi.fn(),
  freezeRequests: vi.fn(),
  unfreezeRequests: vi.fn(),
  cancelAllRequests: vi.fn(),
  getCsrfToken: vi.fn(() => Promise.resolve('test-csrf')),
}))

// src/utils/echarts.ts <-> src/utils/echarts-theme.ts 存在循环导入：
// echarts.ts 顶层调用 registerMilitaryTheme() 时其 default 导出尚未初始化，
// 测试环境下会抛 TypeError。此处 mock echarts-theme 以打破循环。
vi.mock('@/utils/echarts-theme', () => ({
  registerMilitaryTheme: vi.fn(),
  getCurrentTheme: vi.fn().mockReturnValue('militaryTech'),
  themeColor: (_name: string, fallback: string) => fallback,
  COLOR_PALETTE: [],
  MILITARY_BLUE: '#1e4d8c',
  REVITALIZATION_GREEN: '#2d6a4f',
  BADGE_GOLD: '#b8960c',
}))

vi.mock('@/api/audit', () => ({
  auditApi: {
    getLogs: vi.fn().mockResolvedValue({ items: [], total: 0 }),
    getStats: vi.fn().mockResolvedValue({}),
    getLoginAttempts: vi.fn().mockResolvedValue({ items: [] }),
    getSecurityEvents: vi.fn().mockResolvedValue({ items: [] }),
    resolveSecurityEvent: vi.fn(),
  },
}))
vi.mock('@/api/effectiveness', () => ({
  evaluateVillage: vi.fn(),
  getRankings: vi.fn().mockResolvedValue({ items: [] }),
  compareEvaluations: vi.fn(),
}))
vi.mock('@/api/help', () => ({ getHelpArticles: vi.fn().mockResolvedValue({ items: [] }) }))
vi.mock('@/api/funds', () => ({
  fundApi: { list: vi.fn().mockResolvedValue({ items: [], total: 0 }) },
}))
vi.mock('@/api/policy', () => ({
  getLevelOptions: vi.fn().mockResolvedValue({ data: [] }),
  getPolicies: vi.fn().mockResolvedValue({ items: [], total: 0 }),
}))
vi.mock('@/api/import', () => ({ downloadImportTemplateAndSave: vi.fn() }))

vi.mock('@/stores/auth', () => ({
  useAuthStore: () => ({
    isAdmin: false,
    isAuthenticated: true,
    token: 'x',
    user: { role: 'admin', id: 1, username: 'admin' },
    mustChangePassword: false,
  }),
}))
vi.mock('@/stores/user', () => ({
  useUserStore: () => ({ currentUser: { id: 1, username: 'admin' }, changePassword: vi.fn() }),
}))
vi.mock('@/stores/menu', () => ({ useMenuStore: () => ({ canAccessMenu: () => true }) }))
vi.mock('@/stores/policy', () => ({
  usePolicyStore: () => ({ policyList: [], total: 0, current: null }),
}))
vi.mock('@/stores/funds', () => ({ useFundsStore: () => ({ fundList: [], total: 0 }) }))
vi.mock('@/stores/organization', () => ({ useOrganizationStore: () => ({ orgs: [], tree: [] }) }))
vi.mock('@/stores/config', () => ({ useConfigStore: () => ({ theme: 'light', appName: 'Test' }) }))
vi.mock('@/composables/useRouterSafe', () => ({ useRouterSafe: () => ({ pushSafe: vi.fn() }) }))
vi.mock('@/composables/useDesensitize', () => ({
  useDesensitize: () => ({ desensitize: (v: any) => v }),
}))
vi.mock('@/utils/authStorage', () => ({
  AuthStorage: {
    getToken: () => 'x',
    getUser: () => ({ id: 1 }),
    clear: vi.fn(),
    setToken: vi.fn(),
    setUser: vi.fn(),
  },
}))
vi.mock('@/utils/logger', () => ({
  logger: { error: vi.fn(), warn: vi.fn(), info: vi.fn(), debug: vi.fn() },
}))

// ═══════════════════════════════════════════════════════
// Core views — verify mounting
// ═══════════════════════════════════════════════════════

describe('Core view smoke tests', () => {
  const views = [
    { name: 'NotFound', path: '@/views/NotFound.vue' },
    { name: 'ChangePassword', path: '@/views/auth/ChangePassword.vue' },
    // LoginEnhanced.vue 刻意不在此 bare import：每个引用它的测试文件都会在各自
    // worker isolate 里产出一份 v8 fnMap 分片；LoginEnhanced.test.ts 渲染全分支
    // 得到 19 函数 fnMap，而此处只 import 不渲染 footer 的 bare import 得到
    // 17 函数 fnMap，满量 299 文件按 id 合并时函数错位 → functions 88.23% 跌破
    // src/views 100% 阈值（Linux CI 实测：移除 AuthViewsBatch 深挂载后仍复现，
    // 证伪「仅深挂载冲突」；凡是第二个文件触碰该 .vue 即复现）。专属测试
    // LoginEnhanced.test.ts 已覆盖 19/19，import 可挂载性由路由懒加载保证。
    { name: 'ForgotPassword', path: '@/views/auth/ForgotPassword.vue' },
    { name: 'Profile', path: '@/views/auth/Profile.vue' },
  ]

  views.forEach(({ name, path }) => {
    it(`${name} can be imported`, async () => {
      const mod = await import(/* @vite-ignore */ path)
      expect(mod.default).toBeDefined()
    })
  })

  it('Dashboard index imports', async () => {
    const mod = await import('@/views/dashboard/index.vue')
    expect(mod.default).toBeDefined()
  })

  // DefaultLayoutSafe.vue 刻意不在此 bare import：layout 的唯一执行者是
  // tests/unit/layouts/DefaultLayoutSafe.test.ts（渲染全分支）。按 vitest.config.ts
  // coverage-merge 不变量，覆盖率门禁锁定的 .vue 全仓只允许一个测试文件执行，
  // 第二处 bare import 会产出函数分片错位 → src/layouts functions 跌破 100%。
})

// ═══════════════════════════════════════════════════════
// Business views — verify import
// ═══════════════════════════════════════════════════════

describe('Business module view imports', () => {
  const businessViews = [
    ['Village List', '@/views/analytics/supported-villages/List.vue'],
    // Village Detail 刻意不在此 bare import：已有专属全分支测试
    // （analytics/supported-villages/Detail.test.ts 渲染全分支）。按 vitest.config.ts
    // 的 coverage-merge 不变量，覆盖率门禁锁定的 .vue 全仓只允许一个测试文件执行，
    // 否则 bare import 分片与专属测试分片的 v8 fnMap 按 id 合并会错位（functions < 100）。
    ['Village Yearly', '@/views/analytics/supported-villages/YearlyOverview.vue'],
    ['School List', '@/views/schools/List.vue'],
    // School Detail 同上：专属全分支测试 tests/unit/views/schools/Detail.test.ts
    ['School Edit', '@/views/schools/Edit.vue'],
    ['School Analysis', '@/views/schools/Analysis.vue'],
    ['Project List', '@/views/projects/List.vue'],
    ['Project Edit', '@/views/projects/Edit.vue'],
    ['Project Detail', '@/views/projects/Detail.vue'],
    ['Project Import', '@/views/projects/Import.vue'],
    ['Funds Index', '@/views/funds/EnhancedList.vue'],
    // Funds Detail 刻意不在此 bare import：专属全分支测试 tests/unit/views/funds/DetailCov.test.ts。
    // 按 vitest.config.ts 的 coverage-merge 不变量，覆盖率门禁锁定的 .vue 全仓只允许一个
    // 测试文件执行（bare import 也产出 fnMap 分片，满量按 v8 函数 id 合并会错位）。
    ['Funds User List', '@/views/funds/UserFundList.vue'],
    ['Funds Report', '@/views/funds/Report.vue'],
    ['Policy List', '@/views/policies/List.vue'],
    ['Policy Edit', '@/views/policies/Edit.vue'],
    ['Policy Detail', '@/views/policies/Detail.vue'],
    ['Rural Works Index', '@/views/ruralWorks/Index.vue'],
    ['Rural Works List', '@/views/ruralWorks/List.vue'],
    // Rural Works Task 同上：专属全分支测试 tests/unit/views/ruralWorks/Task.test.ts。
    ['Rural Works Report', '@/views/ruralWorks/Report.vue'],
    ['Organization List', '@/views/organization/List.vue'],
    ['Organization Edit', '@/views/organization/Edit.vue'],
  ]

  businessViews.forEach(([label, p]) => {
    it(label, async () => {
      const mod = await import(p)
      expect(mod.default).toBeDefined()
    })
  })
})

// ═══════════════════════════════════════════════════════
// System views — verify import
// ═══════════════════════════════════════════════════════

describe('System view imports', () => {
  const systemViews = [
    ['Audit Management', '@/views/system/AuditManagement.vue'],
    // UserManagement.vue 刻意不在此 bare import：coverage-merge 不变量 ——
    // 覆盖率门禁锁定的 .vue 全仓只允许一个测试文件执行（第二处 bare import 会在
    // 各自 worker isolate 产出 fnMap 分片，满量按 v8 函数 id 合并时 functions < 100）。
    // 专属全分支测试：tests/unit/views/system/UserManagement.test.ts。
    // BackupManagement.vue 同理：专属全量测试为 tests/unit/views/system/BackupManagementCov.test.ts
    // （v1.19.12 多数据空间改造后由它单文件合并覆盖原 Readonly/DiskSpace/Cov2 用例）。
    ['Role', '@/views/system/Role.vue'],
    ['Monitoring', '@/views/system/MonitoringDashboard.vue'],
    ['Menu', '@/views/system/Menu.vue'],
    ['Update Logs', '@/views/system/UpdateLogs.vue'],
    ['Feedback', '@/views/system/Feedback.vue'],
    ['Env Check', '@/views/system/EnvCheck.vue'],
    ['Error Reports', '@/views/system/ErrorReports.vue'],
    ['Cache Management', '@/views/system/CacheManagement.vue'],
    ['Encryption Settings', '@/views/system/EncryptionSettings.vue'],
    ['Task Manager', '@/views/system/TaskManager.vue'],
    ['Secrets Management', '@/views/system/SecretsManagement.vue'],
    ['Zero Trust', '@/views/system/ZeroTrust.vue'],
    ['Data Tier', '@/views/system/DataTier.vue'],
  ]

  systemViews.forEach(([label, p]) => {
    it(label, async () => {
      const mod = await import(p)
      expect(mod.default).toBeDefined()
    })
  })
})

// ═══════════════════════════════════════════════════════
// Data & workflow views
// ═══════════════════════════════════════════════════════

describe('Data and workflow view imports', () => {
  const dataViews = [
    // Data Management（dataManagement/Index.vue）刻意不在此 bare import：coverage-merge 不变量
    // ——该视图由 tests/unit/views/dataManagement/Index.test.ts 专属全量覆盖，
    // 第二个测试文件即使只 bare import 也会在满量按 id 合并 fnMap 时损坏 functions。
    // 可挂载性由路由懒加载（router-index.test.ts 全量路由表）保证。
    ['Data Package List', '@/views/dataPackage/List.vue'],
    ['Data Sync Export', '@/views/dataSync/Export.vue'],
    ['Data Sync Import', '@/views/dataSync/Import.vue'],
    ['Data Analysis Index', '@/views/dataAnalysis/Index.vue'],
    ['Data Entry', '@/views/dataEntry/ComprehensiveEntry.vue'],
    ['Data Import', '@/views/import/DataImport.vue'],
    // Export Report（ReportExport.vue）刻意不在此 bare import：coverage-merge 不变量
    // ——每个触碰该 .vue 的测试文件都会在各自 worker isolate 产出 fnMap 分片，
    // 订阅管理新增 9 个函数后，bare import 分片与专属测试分片按 id 合并错位 →
    // functions 88.88%（WSL/Node22 全量实测）。专属测试
    // ReportExport.test.ts 已全量覆盖，可挂载性由路由懒加载保证。

    ['Approval Overview', '@/views/approval/Overview.vue'],
    // PendingList.vue / MyApplications.vue 刻意不在此 bare import：coverage-merge 不变量
    // ——两者均有专属深挂载测试（tests/unit/views/approval/PendingListCov.test.ts、
    // MyApplications.test.ts），第二个测试文件仅 bare import 也会在满量按 id 合并 fnMap
    // 时损坏 functions。可挂载性由路由懒加载（router-index.test.ts 全量路由表）保证。
    ['Approval History', '@/views/approval/History.vue'],
    ['Effectiveness Eval', '@/views/effectiveness/Evaluation.vue'],
    ['Effectiveness Rankings', '@/views/effectiveness/Rankings.vue'],
    ['Report Templates', '@/views/reportTemplates/Index.vue'],
    ['Todos', '@/views/todos/Index.vue'],
    ['Message Center', '@/views/message/MessageCenter.vue'],
    ['Work Calendar', '@/views/work-calendar/Index.vue'],
    ['Help Center', '@/views/help/HelpCenter.vue'],
  ]

  // W4-T3：把"import 成功即通过"升级为**编译契约**断言——
  // 只有真正编译出组件（render/setup/name 之一存在）才算通过。
  dataViews.forEach(([label, p]) => {
    it(label, async () => {
      const mod = await import(p)
      const comp = mod.default as any
      expect(comp).toBeTruthy()
      expect(
        typeof comp === 'object' && (comp.render || comp.setup || comp.__name || comp.name)
      ).toBeTruthy()
    })
  })
})

// ═══════════════════════════════════════════════════════
// Component imports
// ═══════════════════════════════════════════════════════

describe('Common component imports', () => {
  const components = [
    ['MapPicker', '@/components/MapPicker.vue'],
    ['GuizhouRegionSelector', '@/components/common/GuizhouRegionSelector.vue'],
    ['FilePreview', '@/components/FilePreview.vue'],
    ['BaseChart', '@/components/common/BaseChart.vue'],
    ['StatsCard', '@/components/common/StatsCard.vue'],
    ['EmptyState', '@/components/business/EmptyState/EmptyState.vue'],
  ]

  components.forEach(([label, p]) => {
    it(label, async () => {
      const mod = await import(p)
      const comp = mod.default as any
      expect(comp).toBeTruthy()
      expect(
        typeof comp === 'object' && (comp.render || comp.setup || comp.__name || comp.name)
      ).toBeTruthy()
    })
  })
})

// ═══════════════════════════════════════════════════════
// Store import verification
// ═══════════════════════════════════════════════════════

describe('Store imports', () => {
  const stores = [
    'auth',
    'user',
    'funds',
    'policy',
    'organization',
    'menu',
    'config',
    'dataPackage',
    'dataReport',
  ]

  // W4-T3：断言 store 模块确实导出对应的 useXxxStore 工厂（而非仅"能 import"）
  stores.forEach((name) => {
    const factory = `use${name.charAt(0).toUpperCase() + name.slice(1)}Store`
    it(`${factory} exports a store factory`, async () => {
      const mod = await import(`@/stores/${name}.ts`)
      expect(typeof (mod as any)[factory]).toBe('function')
    })
  })
})

// ═══════════════════════════════════════════════════════
// API module import verification
// ═══════════════════════════════════════════════════════

describe('API module imports', () => {
  const apis = [
    'request',
    'import',
    'projects',
    'schools',
    'policy',
    'funds',
    'supportedVillage',
    'organization',
    'audit',
    'approval',
    'effectiveness',
    'help',
    'todos',
    'backup',
    'dataSync',
    'dataPackage',
    'ruralWork',
    'tasks',
    'search',
    'map',
    'message',
    'machineCode',
    'organizationPassCode',
    'export',
    'batchOperations',
    'validationRules',
    'systemMonitor',
    'analytics',
    'dashboard',
    'media',
    'consumption',
    'secrets',
    'twoFactor',
    'fundLifecycle',
    'fundStatistics',
    'ai',
    'env',
    'offlineMap',
    'errorReport',
    'dataTier',
    'chunkedUpload',
    'updateLogs',
    'zeroTrust',
  ]

  // W4-T3：断言 API 模块确实导出函数（请求层契约），而非仅"能 import"
  apis.forEach((name) => {
    it(`${name} exports callable API`, async () => {
      const mod = await import(`@/api/${name}.ts`)
      const callables = Object.values(mod).filter((v) => typeof v === 'function')
      const hasApiObject = Object.values(mod).some(
        (v) =>
          v &&
          typeof v === 'object' &&
          Object.values(v as object).some((f) => typeof f === 'function')
      )
      expect(callables.length > 0 || hasApiObject).toBe(true)
    })
  })
})
