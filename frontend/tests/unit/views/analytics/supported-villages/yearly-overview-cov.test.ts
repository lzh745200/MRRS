/**
 * YearlyOverview.vue 覆盖率攻坚
 * 覆盖：板块 stats 构建（有/无数据）、趋势图加载/渲染（含空数据/异常年份）、饼图渲染、
 * 导入导出全分支、编辑弹窗、返回导航、resize/卸载清理
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises, enableAutoUnmount } from '@vue/test-utils'
import { nextTick } from 'vue'

enableAutoUnmount(afterEach)

const mocks = vi.hoisted(() => ({
  getSupportedVillage: vi.fn(),
  getYearlyData: vi.fn(),
  downloadSectionTemplate: vi.fn(),
  importSectionData: vi.fn(),
  downloadAllTemplates: vi.fn(),
  importAllSectionsData: vi.fn(),
  deleteYearlySection: vi.fn(),
  pushSafe: vi.fn(),
  // 委托为可覆盖的 mock，以便临时让 vid 为空（branch@544 真侧）
  safeRouteParam: vi.fn((p: unknown) => p ?? 1),
  setOption: vi.fn(),
  resize: vi.fn(),
  dispose: vi.fn(),
  init: vi.fn(),
  ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
  ElMessageBox: { alert: vi.fn(() => Promise.resolve()) },
}))

vi.mock('@/api/supportedVillage', () => ({
  getSupportedVillage: (...a: any[]) => mocks.getSupportedVillage(...a),
  getYearlyData: (...a: any[]) => mocks.getYearlyData(...a),
  downloadSectionTemplate: (...a: any[]) => mocks.downloadSectionTemplate(...a),
  importSectionData: (...a: any[]) => mocks.importSectionData(...a),
  downloadAllTemplates: (...a: any[]) => mocks.downloadAllTemplates(...a),
  importAllSectionsData: (...a: any[]) => mocks.importAllSectionsData(...a),
  deleteYearlySection: (...a: any[]) => mocks.deleteYearlySection(...a),
  resolveSectionApiKey: (k: string) =>
    (({ force_investment: 'force-investment', party_building: 'party-building' }) as any)[k] ?? k,
}))

vi.mock('@/composables/useRouterSafe', () => ({
  useRouterSafe: () => ({ pushSafe: mocks.pushSafe }),
  safeRouteParam: (...a: any[]) => mocks.safeRouteParam(...a),
}))

vi.mock('vue-router', () => ({
  useRoute: () => ({ params: { id: '1' }, query: {} }),
  useRouter: () => ({
    push: vi.fn(),
    resolve: vi.fn(() => ({ name: 'x', matched: [{ path: '/x' }] })),
  }),
}))

vi.mock('element-plus', () => ({ ElMessage: mocks.ElMessage, ElMessageBox: mocks.ElMessageBox }))

vi.mock('@/utils/echarts', () => ({
  default: {
    init: (...a: any[]) => {
      mocks.init(...a)
      return { setOption: mocks.setOption, resize: mocks.resize, dispose: mocks.dispose }
    },
  },
}))

vi.mock('@element-plus/icons-vue', () => {
  const stub = { template: '<i class="icon-stub" />' }
  return {
    ArrowLeft: stub,
    Edit: stub,
    Download: stub,
    Upload: stub,
    User: stub,
    Money: stub,
    Medal: stub,
    OfficeBuilding: stub,
    Tools: stub,
    Stamp: stub,
    FirstAidKit: stub,
    ShoppingCart: stub,
    Briefcase: stub,
    Reading: stub,
    House: stub,
  }
})

// 「从上年复制」弹窗按需异步加载：本文件只验证入口接线，桩替换真实组件模块，
// 避免同一 .vue 被多个测试文件执行导致 v8 fnMap 分片合并污染（见 vitest.config 注释）。
vi.mock('@/views/analytics/supported-villages/components/YearlyRollforwardDialog.vue', () => ({
  // __esModule 必须显式声明：defineAsyncComponent 依据它把模块命名空间解包成 default，
  // 否则会把模块对象当组件类型并触发 "__isTeleport export is not defined" 崩溃
  __esModule: true,
  default: {
    name: 'YearlyRollforwardDialog',
    emits: ['close', 'applied'],
    template: '<div class="rollforward-dialog-stub">从上年复制弹窗</div>',
  },
}))

// 编辑弹窗内容组件仅用于验证 close/saved 接线，用桩替换避免整表渲染拖慢用例
vi.mock('@/views/analytics/supported-villages/components/SectionDataForm.vue', () => ({
  __esModule: true,
  default: {
    name: 'SectionDataForm',
    emits: ['close', 'saved'],
    template:
      '<div class="section-form-stub">' +
      '<button type="button" class="section-close" @click="$emit(\'close\')">close</button>' +
      '</div>',
  },
}))

// 四段式错误弹窗：本文件只验证「是否弹出」的接线，桩替换真实组件避免同一 .vue 被多个
// 测试文件执行（v8 fnMap 分片合并污染，见 vitest.config 注释）；组件自身行为见 ErrorDialog.test.ts
vi.mock('@/components/common/ErrorDialog.vue', () => ({
  __esModule: true,
  default: {
    name: 'ErrorDialog',
    props: ['modelValue', 'message', 'techDetail', 'canDiagnose'],
    template: '<div v-if="modelValue" class="error-dialog-stub">{{ message }}</div>',
  },
}))

import YearlyOverview from '@/views/analytics/supported-villages/YearlyOverview.vue'

const fullData = {
  villageId: 1,
  year: 2026,
  population: { totalPopulation: 100, totalHouseholds: 30, residentPopulation: 90 },
  income: { perCapitaIncome: 1.2, collectiveIncome: 3.4 },
  'force-investment': { seniorLeaderVisits: 5, unitSoldierVisits: 8 },
  industry: { investment: 10 },
  infrastructure: { investment: 20 },
  'party-building': { investment: 30, jointActivities: 4 },
  medical: { investment: 40, patientsServed: 50 },
  consumption: { villageProductsPurchase: 6 },
  employment: { hiredPopulation: 7, trainedPopulation: 9 },
  education: { investment: 8, aidedStudents: 12 },
  committee: { members: [{ name: 'a' }, { name: 'b' }], collectiveIncomeAmount: 5 },
}

function mountComp(extraStubs: Record<string, any> = {}) {
  return mount(YearlyOverview as any, {
    global: {
      stubs: {
        // 图表容器在 el-card/el-col 内部，必须渲染 slot 才能拿到 ref
        'el-card': { template: '<div class="el-card-stub"><slot name="header" /><slot /></div>' },
        'el-row': { template: '<div class="el-row-stub"><slot /></div>' },
        'el-col': { template: '<div class="el-col-stub"><slot /></div>' },
        'el-icon': { template: '<span class="icon-stub"><slot /></span>' },
        // 局部额外 stub 放末尾，可覆盖上方同名默认 stub
        ...extraStubs,
      },
    },
  })
}

function st(wrapper: ReturnType<typeof mountComp>) {
  return (wrapper.vm as any).$.setupState
}

beforeEach(() => {
  vi.clearAllMocks()
  mocks.getSupportedVillage.mockResolvedValue({ id: 1, villageName: '示范村' })
  mocks.getYearlyData.mockResolvedValue(fullData)
  mocks.downloadSectionTemplate.mockResolvedValue({})
  mocks.downloadAllTemplates.mockResolvedValue({})
  mocks.importSectionData.mockResolvedValue({ imported: 3, failed: 0 })
  mocks.importAllSectionsData.mockResolvedValue({
    imported: 5,
    failed: 0,
    sections: ['population'],
  })
})

describe('YearlyOverview.vue 加载与板块统计', () => {
  it('加载成功：填充村庄名/年度数据/11 个板块 stats', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.villageName).toBe('示范村')
    expect(vm.yearlyData).toEqual(fullData)
    expect(vm.sections).toHaveLength(11)
    expect(vm.sections[0].stats).toHaveLength(3) // population
    expect(vm.sections[0].stats[0].value).toBe(100)
    expect(vm.sections[1].stats[0].value).toBe('1.2') // income toFixed
    expect(vm.sections[10].stats[0].value).toBe(2) // committee members
    expect(vm.loading).toBe(false)
  })

  it('加载失败：error 提示', async () => {
    mocks.getSupportedVillage.mockRejectedValue(new Error('网络错误'))
    const wrapper = mountComp()
    await flushPromises()
    expect(mocks.ElMessage.error).toHaveBeenCalledWith('网络错误')
  })

  it('加载失败且无 message：默认文案', async () => {
    mocks.getSupportedVillage.mockRejectedValue({})
    const wrapper = mountComp()
    await flushPromises()
    expect(mocks.ElMessage.error).toHaveBeenCalledWith('加载数据失败')
  })

  it('yearlyData 未加载(null)时：各板块 stats 为空（?. 空值分支）', async () => {
    const wrapper = mountComp()
    // 不 await flushPromises：loadAllData 未完成，yearlyData 仍为 null
    const vm = wrapper.vm as any
    expect(vm.yearlyData).toBeNull()
    expect(vm.sections).toHaveLength(11)
    expect(vm.sections.every((s: any) => s.stats.length === 0)).toBe(true)
    expect(vm.investmentDistribution).toEqual([])
  })

  it('committee 板块字段缺失：成员数/集体收入 0 兜底', async () => {
    mocks.getYearlyData.mockResolvedValue({ committee: {} })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const committee = vm.sections.find((s: any) => s.key === 'committee')
    expect(committee.stats[0].value).toBe(0)
    expect(committee.stats[1].value).toBe('0')
  })

  it('employment/education 板块字段缺失：0 兜底', async () => {
    mocks.getYearlyData.mockResolvedValue({ employment: {}, education: {} })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const employment = vm.sections.find((s: any) => s.key === 'employment')
    expect(employment.stats[0].value).toBe(0)
    expect(employment.stats[1].value).toBe(0)
    const education = vm.sections.find((s: any) => s.key === 'education')
    expect(education.stats[0].value).toBe('0')
    expect(education.stats[1].value).toBe(0)
  })

  it('party/medical/consumption 板块字段缺失：0 兜底', async () => {
    mocks.getYearlyData.mockResolvedValue({
      'party-building': {},
      medical: {},
      consumption: {},
    })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const party = vm.sections.find((s: any) => s.key === 'party_building')
    expect(party.stats[0].value).toBe('0')
    expect(party.stats[1].value).toBe(0)
    const medical = vm.sections.find((s: any) => s.key === 'medical')
    expect(medical.stats[0].value).toBe('0')
    expect(medical.stats[1].value).toBe(0)
    const consumption = vm.sections.find((s: any) => s.key === 'consumption')
    expect(consumption.stats[0].value).toBe('0')
  })

  it('force/industry/infrastructure 板块字段缺失：0 兜底', async () => {
    mocks.getYearlyData.mockResolvedValue({
      'force-investment': {},
      industry: {},
      infrastructure: {},
    })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const force = vm.sections.find((s: any) => s.key === 'force_investment')
    expect(force.stats[0].value).toBe(0)
    expect(force.stats[1].value).toBe(0)
    const industry = vm.sections.find((s: any) => s.key === 'industry')
    expect(industry.stats[0].value).toBe('0')
    const infra = vm.sections.find((s: any) => s.key === 'infrastructure')
    expect(infra.stats[0].value).toBe('0')
  })

  it('population/income 板块字段缺失：0 兜底', async () => {
    mocks.getYearlyData.mockResolvedValue({ population: {}, income: {} })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const population = vm.sections.find((s: any) => s.key === 'population')
    expect(population.stats.map((x: any) => x.value)).toEqual([0, 0, 0])
    const income = vm.sections.find((s: any) => s.key === 'income')
    expect(income.stats.map((x: any) => x.value)).toEqual(['0', '0'])
  })

  it('无年度数据：各板块 stats 为空数组', async () => {
    mocks.getYearlyData.mockResolvedValue({ villageId: 1, year: 2026 })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.sections.every((s: any) => s.stats.length === 0)).toBe(true)
    expect(vm.investmentDistribution).toEqual([])
  })
})

describe('YearlyOverview.vue 趋势图', () => {
  it('loadTrendData：有收入年份入列、异常年份跳过、渲染图表', async () => {
    const wrapper = mountComp()
    await flushPromises()
    // mount 时的 loadAllData 已消费一次默认 mock，此处为 loadTrendData 的 6 次调用设置序列
    mocks.getYearlyData
      .mockResolvedValueOnce({ income: { perCapitaIncome: 1.5, collectiveIncome: 2.5 } })
      .mockRejectedValueOnce(new Error('no data'))
      .mockResolvedValueOnce({ income: { perCapitaIncome: null, collectiveIncome: null } })
      .mockResolvedValueOnce({ income: { perCapitaIncome: 3 } })
      .mockResolvedValueOnce({ income: { perCapitaIncome: null, collectiveIncome: 4 } })
      .mockResolvedValue({})
    const vm = wrapper.vm as any
    await vm.loadTrendData()
    await nextTick()
    expect(vm.trendData.years.length).toBeGreaterThan(0)
    expect(mocks.setOption).toHaveBeenCalled()
  })

  it('loadTrendData：各年度请求一次性并发发出（Promise.all，非串行）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mocks.getYearlyData.mockClear()
    // 全部年份挂起不 resolve：串行实现此刻只会发出第 1 个请求
    const pending: Array<(value: any) => void> = []
    mocks.getYearlyData.mockImplementation(() => new Promise((resolve) => pending.push(resolve)))
    const loading = vm.loadTrendData()
    const expectYears = new Date().getFullYear() + 1 - 2017 + 1
    expect(mocks.getYearlyData).toHaveBeenCalledTimes(expectYears)
    // 挂起的请求全部 settle 后正常收尾，趋势数据不为空
    pending.forEach((resolve) => resolve({ income: { perCapitaIncome: 1 } }))
    await loading
    await nextTick()
    expect(vm.trendData.years).toHaveLength(expectYears)
  })

  it('renderTrendChart：无趋势数据 → 空态标题', async () => {
    mocks.getYearlyData.mockResolvedValue({})
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    await vm.loadTrendData()
    await nextTick()
    expect(mocks.setOption).toHaveBeenCalled()
    const lastCall = mocks.setOption.mock.calls.at(-1)[0]
    expect(lastCall.title).toBeTruthy() // 暂无收入数据
  })
})

describe('YearlyOverview.vue 饼图与分布', () => {
  it('investmentDistribution：仅统计 >0 的投入', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.investmentDistribution).toEqual([
      { name: '产业帮扶', value: 10 },
      { name: '基础设施', value: 20 },
      { name: '党建帮扶', value: 30 },
      { name: '医疗帮扶', value: 40 },
      { name: '教育帮扶', value: 8 },
    ])
  })

  it('yearlyData 变化 → 饼图重渲染', async () => {
    const wrapper = mountComp()
    await flushPromises()
    mocks.setOption.mockClear()
    mocks.getYearlyData.mockResolvedValue({ ...fullData, industrySupport: { investment: 99 } })
    await (wrapper.vm as any).loadAllData()
    await nextTick()
    expect(mocks.setOption).toHaveBeenCalled()
  })

  it('renderPieChart：图表容器不存在时提前返回', async () => {
    // 不渲染 slot 的 stub → 图表容器 ref 为 null
    const wrapper = mount(YearlyOverview as any, {
      global: {
        stubs: { 'el-card': true, 'el-row': true, 'el-col': true, 'el-icon': true },
      },
    })
    await flushPromises()
    // watch(yearlyData) → renderPieChart → ref 为 null → 提前 return，不创建图表
    expect(mocks.init).not.toHaveBeenCalled()
  })
})

describe('YearlyOverview.vue 导入导出', () => {
  it('handleDownloadTemplate 成功/失败', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    await vm.handleDownloadTemplate('population')
    expect(mocks.downloadSectionTemplate).toHaveBeenCalledWith(
      'population',
      new Date().getFullYear()
    )
    expect(vm.downloadingSection).toBe('')
    mocks.downloadSectionTemplate.mockRejectedValue(new Error('x'))
    await vm.handleDownloadTemplate('population')
    expect(mocks.ElMessage.error).toHaveBeenCalledWith('x')
    mocks.downloadSectionTemplate.mockRejectedValue({})
    await vm.handleDownloadTemplate('population')
    expect(mocks.ElMessage.error).toHaveBeenCalledWith('模板下载失败')
  })

  it('handleDownloadAllTemplates 成功/失败', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    await vm.handleDownloadAllTemplates()
    expect(mocks.downloadAllTemplates).toHaveBeenCalled()
    expect(mocks.ElMessage.success).toHaveBeenCalled()
    mocks.downloadAllTemplates.mockRejectedValue(new Error('网络'))
    await vm.handleDownloadAllTemplates()
    expect(mocks.ElMessage.error).toHaveBeenCalledWith('网络')
    mocks.downloadAllTemplates.mockRejectedValue({})
    await vm.handleDownloadAllTemplates()
    expect(mocks.ElMessage.error).toHaveBeenCalledWith('模板下载失败')
    expect(vm.downloadingAll).toBe(false)
  })

  it('handleImportSection：无文件/非 Excel/超 10MB 拒绝', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    await vm.handleImportSection('population', {})
    expect(mocks.importSectionData).not.toHaveBeenCalled()
    await vm.handleImportSection('population', { raw: { name: 'a.txt', size: 100 } })
    expect(mocks.ElMessage.error).toHaveBeenCalledWith('只能上传 Excel 文件(.xlsx/.xls/.et)')
    await vm.handleImportSection('population', { raw: { name: 'a.xlsx', size: 11 * 1024 * 1024 } })
    expect(mocks.ElMessage.error).toHaveBeenCalledWith('文件大小不能超过 10MB')
    // file 为 null → 提前返回
    await vm.handleImportSection('population', null)
    await vm.handleImportSection('population', undefined)
    expect(mocks.importSectionData).not.toHaveBeenCalled()
  })

  it('handleImportSection：成功（含 failed>0）与失败', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mocks.importSectionData.mockResolvedValue({ imported: 3, failed: 2 })
    await vm.handleImportSection('population', { raw: { name: 'a.xlsx', size: 100 } })
    expect(mocks.ElMessage.success).toHaveBeenCalledWith('导入成功 3 条')
    expect(mocks.ElMessage.warning).toHaveBeenCalledWith('2 条导入失败')
    mocks.importSectionData.mockRejectedValue({ response: { data: { detail: '格式错误' } } })
    await vm.handleImportSection('population', { raw: { name: 'a.xlsx', size: 100 } })
    expect(mocks.ElMessage.error).toHaveBeenCalledWith('格式错误')
    mocks.importSectionData.mockRejectedValue({ message: '失败' })
    await vm.handleImportSection('population', { raw: { name: 'a.xlsx', size: 100 } })
    expect(mocks.ElMessage.error).toHaveBeenCalledWith('失败')
    expect(vm.sectionImporting).toBe('')
  })

  it('导入失败为四段式文案时弹 ErrorDialog（S5 接线）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const detail =
      '【发生了什么】模板用错了年份\n【下一步怎么做】下载 2025 年模板重新填写后再导入。\n' +
      '【找谁求助】本机管理员\n【能否回退】无需回退，未写入任何数据'
    mocks.importSectionData.mockRejectedValue({ response: { status: 500, data: { detail } } })
    await vm.handleImportSection('population', { raw: { name: 'a.xlsx', size: 100 } })
    expect(vm.errorDialogVisible).toBe(true)
    expect(vm.errorDialogMessage).toBe(detail)
    expect(vm.errorDialogTechDetail).toBe('HTTP 500')
    expect(wrapper.find('.error-dialog-stub').text()).toContain('模板用错了年份')
    // 弹窗关闭（v-model 回写）后状态复位
    wrapper.findComponent({ name: 'ErrorDialog' }).vm.$emit('update:modelValue', false)
    expect(vm.errorDialogVisible).toBe(false)
  })

  it('导入返回空行/示例行计数与全部告警时逐条提示（S6）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const warn = {
      code: 'DUPLICATE_ROW',
      row: 3,
      message: '第 3 行与第 2 行重复（同一村同一年），只应保留一行',
    }
    mocks.importSectionData.mockResolvedValue({
      imported: 1,
      failed: 0,
      skipped_empty_rows: 2,
      skipped_example_rows: 1,
      warnings: [
        warn,
        {
          section_key: 'population',
          code: 'TEMPLATE_META_MISSING',
          message: '模板缺少年度标记，已按 2026 年导入',
        },
      ],
    })
    await vm.handleImportSection('population', { raw: { name: 'a.xlsx', size: 100 } })
    expect(mocks.ElMessage.info).toHaveBeenCalledWith('跳过空行 2 行')
    expect(mocks.ElMessage.info).toHaveBeenCalledWith('跳过示例行 1 行')
    expect(mocks.ElMessage.warning).not.toHaveBeenCalled()
    expect(mocks.ElMessageBox.alert).toHaveBeenCalledWith(
      expect.anything(),
      '导入已完成，但有需要确认的提示',
      { confirmButtonText: '知道了' }
    )
    const warningContent = mocks.ElMessageBox.alert.mock.calls.at(-1)?.[0] as any
    expect(warningContent.children).toContain(warn.message)
    expect(warningContent.children).toContain('模板缺少年度标记，已按 2026 年导入')

    mocks.importAllSectionsData.mockResolvedValue({
      imported: 1,
      failed: 0,
      sections: ['a'],
      total_skipped_empty_rows: 4,
      warnings: [warn],
    })
    await vm.handleImportAll({ raw: { name: 'all.xlsx', size: 100 } })
    expect(mocks.ElMessage.info).toHaveBeenCalledWith('跳过空行 4 行')
  })

  it('导入返回逐行错误时弹窗展示，不能只报失败数量', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const errors = [
      { section_key: 'population', row: 4, message: '常住人口不能大于总人口' },
      { row: null, message: '总户数缺失' },
      { section_key: 'income', message: '人均收入格式错误' },
      ...Array.from({ length: 11 }, (_, index) => ({
        section_key: 'education',
        row: index + 5,
        message: `第 ${index + 1} 条校验失败`,
      })),
    ]
    mocks.importSectionData.mockResolvedValue({
      imported: 1,
      failed: errors.length,
      errors,
    })
    await vm.handleImportSection('population', { raw: { name: 'a.xlsx', size: 100 } })
    await flushPromises()
    expect(mocks.ElMessageBox.alert).toHaveBeenCalledWith(expect.anything(), '部分数据未导入', {
      confirmButtonText: '知道了',
    })
    const alertContent = mocks.ElMessageBox.alert.mock.calls.at(-1)?.[0] as any
    expect(alertContent.children).toContain('[population] 第 4 行：常住人口不能大于总人口')
    expect(alertContent.children).toContain('识别特征：这一格不符合模板要求')
    expect(alertContent.children).toContain('怎么改：对照模板的填写说明修改后重新导入')
    expect(alertContent.children).toContain('另有 2 条错误未展开')
  })

  it('handleImportSection：rows/0 兜底、无 message 失败、非字符串 message', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    // imported 缺失 → rows 兜底
    mocks.importSectionData.mockResolvedValue({ rows: 6 })
    await vm.handleImportSection('population', { raw: { name: 'a.xlsx', size: 100 } })
    expect(mocks.ElMessage.success).toHaveBeenCalledWith('导入成功 6 条')
    // 全缺失 → 0 兜底
    mocks.importSectionData.mockResolvedValue({})
    await vm.handleImportSection('population', { raw: { name: 'a.xlsx', size: 100 } })
    expect(mocks.ElMessage.success).toHaveBeenCalledWith('导入成功 0 条')
    // 失败无任何 message → 默认文案
    mocks.importSectionData.mockRejectedValue({})
    await vm.handleImportSection('population', { raw: { name: 'a.xlsx', size: 100 } })
    expect(mocks.ElMessage.error).toHaveBeenCalledWith('导入失败，请检查文件格式')
    // message 非字符串 → 提示检查文件格式
    mocks.importSectionData.mockRejectedValue({ message: { code: 500 } })
    await vm.handleImportSection('population', { raw: { name: 'a.xlsx', size: 100 } })
    expect(mocks.ElMessage.error).toHaveBeenCalledWith('导入失败，请检查文件格式')
  })

  it('handleImportAll：成功（含 failed>0 与失败）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mocks.importAllSectionsData.mockResolvedValue({ imported: 5, failed: 1, sections: ['a', 'b'] })
    await vm.handleImportAll({ raw: { name: 'all.xlsx', size: 100 } })
    expect(mocks.ElMessage.success).toHaveBeenCalledWith('全部导入完成：成功 5 条（2 个板块）')
    expect(mocks.ElMessage.warning).toHaveBeenCalledWith('1 条数据导入失败')
    mocks.importAllSectionsData.mockResolvedValue({
      imported: 2,
      failed: 1,
      sections: ['a'],
      errors: [{ section_key: 'population', row: 3, message: '总人口格式错误' }],
    })
    await vm.handleImportAll({ raw: { name: 'all.xlsx', size: 100 } })
    expect(mocks.ElMessageBox.alert).toHaveBeenCalledWith(expect.anything(), '部分数据未导入', {
      confirmButtonText: '知道了',
    })
    mocks.importAllSectionsData.mockRejectedValue(new Error('全部导入失败'))
    await vm.handleImportAll({ raw: { name: 'all.xlsx', size: 100 } })
    expect(mocks.ElMessage.error).toHaveBeenCalledWith('全部导入失败')
    expect(vm.importingAll).toBe(false)
  })

  it('handleImportAll：无 raw 取 file、sheets/rows/0 兜底、无 message 失败', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    // 无 raw → 直接用 file；sections 缺失 → sheets 兜底
    mocks.importAllSectionsData.mockResolvedValue({ imported: 0, failed: 0, sheets: 3 })
    await vm.handleImportAll({ name: 'all.xlsx', size: 100 })
    expect(mocks.ElMessage.success).toHaveBeenCalledWith('全部导入完成：成功 0 条（3 个板块）')
    // 全部缺失 → 0 兜底
    mocks.importAllSectionsData.mockResolvedValue({})
    await vm.handleImportAll({ raw: { name: 'a.xlsx', size: 100 } })
    expect(mocks.ElMessage.success).toHaveBeenCalledWith('全部导入完成：成功 0 条（0 个板块）')
    // imported 缺失 → rows 兜底
    mocks.importAllSectionsData.mockResolvedValue({ rows: 7, sections: ['x'] })
    await vm.handleImportAll({ raw: { name: 'a.xlsx', size: 100 } })
    expect(mocks.ElMessage.success).toHaveBeenCalledWith('全部导入完成：成功 7 条（1 个板块）')
    // 失败无 message → 默认文案
    mocks.importAllSectionsData.mockRejectedValue({})
    await vm.handleImportAll({ raw: { name: 'a.xlsx', size: 100 } })
    expect(mocks.ElMessage.error).toHaveBeenCalledWith('全部导入失败')
  })
})

describe('YearlyOverview.vue 交互与生命周期', () => {
  it('openEditDialog：找到板块标题并打开弹窗', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.openEditDialog('population')
    expect(vm.editSectionKey).toBe('population')
    expect(vm.editSectionTitle).toBe('人口数据')
    expect(vm.editDialogVisible).toBe(true)
  })

  it('openEditDialog：未知板块 key → 标题空字符串兜底', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.openEditDialog('unknown_key')
    expect(vm.editSectionKey).toBe('unknown_key')
    expect(vm.editSectionTitle).toBe('')
    expect(vm.editDialogVisible).toBe(true)
  })

  it('返回详情：页头返回按钮跳转村庄详情页', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const back = wrapper.find('.back-btn')
    expect(back.exists()).toBe(true)
    await back.trigger('click')
    expect(mocks.pushSafe).toHaveBeenCalledWith('/supported-villages/1')
  })

  it('一户一档入口：年度数据页内渲染入口卡，跳转该村户档案（v1.15.15 入口迁移）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const entry = wrapper.find('[data-test="household-entry"]')
    expect(entry.exists()).toBe(true)
    expect(entry.text()).toContain('一户一档')
    // 入口动作按钮由模板固定渲染（未解析的 el-button 插槽文本在 jsdom 中不展开，故按 class 断言）
    expect(entry.find('.btn-households').exists()).toBe(true)
    const vm = wrapper.vm as any
    vm.goHouseholds()
    expect(mocks.pushSafe).toHaveBeenCalledWith('/households?village_id=1')
  })

  it('resize：防抖后 resize 图表', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleChartResize()
    vm.handleChartResize()
    await new Promise((r) => setTimeout(r, 250))
    expect(mocks.resize).toHaveBeenCalled()
  })

  it('年份选择变更：v-model 更新并触发 loadAllData', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const select = wrapper.findComponent({ name: 'ElSelect' })
    select.vm.$emit('update:modelValue', 2024)
    await nextTick()
    expect(vm.selectedYear).toBe(2024)
    select.vm.$emit('change', 2024)
    await flushPromises()
    expect(mocks.getYearlyData).toHaveBeenCalled()
  })

  it('板块卡片按钮：填写/模板按钮点击触发对应函数', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    // 自动 stub 渲染 el-button-stub 标签（不渲染 slot 文本），DOM click 转发给父级 @click
    const buttons = wrapper.findAll('el-button-stub')
    expect(buttons.length).toBeGreaterThan(0)
    // 遍历触发：其中包含"填写"(@click=openEditDialog)与"模板"(@click=handleDownloadTemplate)按钮
    for (const b of buttons) {
      await b.trigger('click')
    }
    expect(vm.editDialogVisible).toBe(true)
    expect(vm.editSectionKey).toBeTruthy()
    expect(vm.editSectionTitle).toBeTruthy()
    expect(mocks.downloadSectionTemplate).toHaveBeenCalled()
  })

  it('上传组件：before-upload 拦截 + on-change 触发导入', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const uploads = wrapper.findAllComponents({ name: 'ElUpload' })
    expect(uploads.length).toBeGreaterThan(0)
    const allUpload = uploads[0]
    // 自动 stub 保留原始 kebab-case 键
    const before = (allUpload.vm.$attrs as any)['before-upload']
    expect(typeof before).toBe('function')
    expect(before()).toBe(false)
    const onChange = (allUpload.vm.$attrs as any)['on-change']
    onChange({ raw: { name: 'all.xlsx', size: 100 } })
    await flushPromises()
    expect(mocks.importAllSectionsData).toHaveBeenCalled()
    // 板块级上传：before-upload 拦截 + on-change → handleImportSection
    const sectionUpload = uploads[1]
    const secBefore = (sectionUpload.vm.$attrs as any)['before-upload']
    expect(secBefore()).toBe(false)
    const secOnChange = (sectionUpload.vm.$attrs as any)['on-change']
    secOnChange({ raw: { name: 'sec.xlsx', size: 100 } })
    await flushPromises()
    expect(mocks.importSectionData).toHaveBeenCalled()
  })

  it('编辑弹窗关闭：触发 v-model 更新', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.openEditDialog('income')
    await nextTick()
    const dialog = wrapper.findComponent({ name: 'ElDialog' })
    dialog.vm.$emit('update:modelValue', false)
    await nextTick()
    expect(vm.editDialogVisible).toBe(false)
  })

  it('tooltip formatter：趋势图与饼图格式化逻辑', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    // availableYears computed 求值（模板 stub 不渲染 option，需直接访问）
    expect(vm.availableYears.length).toBeGreaterThan(0)
    expect(vm.availableYears[0]).toBeGreaterThan(2017)
    await vm.loadTrendData()
    await nextTick()
    const trendOption = mocks.setOption.mock.calls
      .map((c: any[]) => c[0])
      .find((o: any) => o.series?.[0]?.type === 'line')
    const trendFmt = trendOption.tooltip.formatter
    const trendHtml = trendFmt([
      { marker: 'm', seriesName: '人均纯收入', value: 1.234 },
      { marker: 'm', seriesName: '集体收入', value: 2.5 },
    ])
    expect(trendHtml).toContain('万元')
    // 单对象参数（非数组）与 value 为空的兜底分支
    const singleHtml = trendFmt({ marker: 'm', seriesName: '集体收入', value: null })
    expect(singleHtml).toContain('万元')
    const pieOption = mocks.setOption.mock.calls
      .map((c: any[]) => c[0])
      .find((o: any) => o.series?.[0]?.type === 'pie')
    const pieFmt = pieOption.tooltip.formatter
    const pieHtml = pieFmt({ marker: 'm', name: '产业帮扶', value: 10, percent: 25 })
    expect(pieHtml).toContain('25%')
  })

  it('卸载：移除监听并 dispose 图表', async () => {
    const wrapper = mountComp()
    await flushPromises()
    // 触发图表创建
    await (wrapper.vm as any).loadTrendData()
    await nextTick()
    wrapper.unmount()
    expect(mocks.dispose).toHaveBeenCalled()
  })
})

describe('YearlyOverview.vue deleteSection 板块 key 映射（H4）', () => {
  beforeEach(() => {
    mocks.deleteYearlySection.mockResolvedValue({})
  })

  it('删除「力量投入」时下划线 key force_investment 转为连字符 force-investment 传后端', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = st(wrapper)
    await vm.deleteSection('force_investment')
    expect(mocks.deleteYearlySection).toHaveBeenCalledWith(1, vm.selectedYear, 'force-investment')
  })

  it('删除「党建帮扶」时下划线 key party_building 转为连字符 party-building 传后端', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = st(wrapper)
    await vm.deleteSection('party_building')
    expect(mocks.deleteYearlySection).toHaveBeenCalledWith(1, vm.selectedYear, 'party-building')
  })

  it('删除单单词板块（population）key 原样透传', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = st(wrapper)
    await vm.deleteSection('population')
    expect(mocks.deleteYearlySection).toHaveBeenCalledWith(1, vm.selectedYear, 'population')
  })

  it('删除失败时提示错误且不抛出', async () => {
    mocks.deleteYearlySection.mockRejectedValueOnce(new Error('400'))
    const wrapper = mountComp()
    await flushPromises()
    const vm = st(wrapper)
    await vm.deleteSection('force_investment')
    expect(mocks.ElMessage.error).toHaveBeenCalled()
  })

  // branch@544 真侧：safeRouteParam 返回空值时直接 return
  it('vid 为空 → deleteSection 提前返回，不调用删除接口', async () => {
    mocks.deleteYearlySection.mockResolvedValue({})
    const wrapper = mountComp()
    await flushPromises()
    const vm = st(wrapper)
    // 挂载完成后再注入一次空返回值，避免影响 loadAllData 中的 villageId 解析
    mocks.safeRouteParam.mockReturnValueOnce('')
    await vm.deleteSection('population')
    expect(mocks.deleteYearlySection).not.toHaveBeenCalled()
    expect(mocks.ElMessage.success).not.toHaveBeenCalled()
    expect(mocks.ElMessage.error).not.toHaveBeenCalled()
  })

  // funcs@61：el-popconfirm 的 @confirm="deleteSection(section.key)" 内联产物
  it('模板 el-popconfirm 确认 → 转发到 deleteSection(section.key)', async () => {
    mocks.deleteYearlySection.mockResolvedValue({})
    const wrapper = mountComp({
      'el-popconfirm': {
        emits: ['confirm'],
        template:
          '<span class="el-popconfirm-stub">' +
          '<button type="button" class="pc-confirm" @click="$emit(\'confirm\')">del</button>' +
          '<slot name="reference" /></span>',
      },
      'el-button': { template: '<button class="el-button-stub"><slot /></button>' },
      'el-upload': { template: '<div class="el-upload-stub"><slot /></div>' },
    })
    await flushPromises()
    const vm = st(wrapper)
    const confirms = wrapper.findAll('.pc-confirm')
    // 仅 stats.length > 0 的板块才渲染删除气泡
    expect(confirms.length).toBeGreaterThan(0)
    await confirms[0].trigger('click')
    await flushPromises()
    expect(mocks.deleteYearlySection).toHaveBeenCalledTimes(1)
    const [vid, year, key] = mocks.deleteYearlySection.mock.calls[0]
    expect(vid).toBe(1)
    expect(year).toBe(vm.selectedYear)
    expect(typeof key).toBe('string')
    expect(key.length).toBeGreaterThan(0)
  })
})

// 未解析的 el-dialog 会把插槽当组件 slot 丢弃，需用渲染插槽的桩承接弹窗内容
const dialogStub = {
  'el-dialog': {
    name: 'StubElDialog',
    props: ['modelValue'],
    emits: ['update:modelValue'],
    template:
      '<div class="el-dialog-stub">' +
      '<button type="button" class="dialog-model-toggle" @click="$emit(\'update:modelValue\', false)">' +
      'close</button><slot /></div>',
  },
}

describe('YearlyOverview.vue 「从上年复制」入口', () => {
  it('点击按钮打开弹窗，close/applied 事件接线正确', async () => {
    const wrapper = mountComp(dialogStub)
    await flushPromises()
    const vm = st(wrapper)
    expect(vm.rollforwardVisible).toBe(false)

    const button = wrapper.find('.btn-rollforward')
    expect(button.exists()).toBe(true)
    await button.trigger('click')
    await flushPromises()

    expect(vm.rollforwardVisible).toBe(true)
    expect(wrapper.find('.rollforward-dialog-stub').exists()).toBe(true)
    const dialog = wrapper.findComponent({ name: 'YearlyRollforwardDialog' })
    expect(dialog.exists()).toBe(true)

    const callsBefore = mocks.getYearlyData.mock.calls.length
    dialog.vm.$emit('applied')
    await flushPromises()
    expect(mocks.getYearlyData.mock.calls.length).toBeGreaterThan(callsBefore)

    // v-model: 弹窗自身 update:modelValue → rollforwardVisible=false
    const toggles = wrapper.findAll('.dialog-model-toggle')
    expect(toggles).toHaveLength(2)
    await toggles[1].trigger('click')
    await flushPromises()
    expect(vm.rollforwardVisible).toBe(false)

    // 重新打开，验证 @close 接线（重新查询：异步组件重建后旧实例已卸载，emit 会被忽略）
    await button.trigger('click')
    await flushPromises()
    expect(vm.rollforwardVisible).toBe(true)
    const reopened = wrapper.findComponent({ name: 'YearlyRollforwardDialog' })
    expect(reopened.exists()).toBe(true)
    reopened.vm.$emit('close')
    await flushPromises()
    expect(vm.rollforwardVisible).toBe(false)
  })

  it('编辑弹窗 SectionDataForm @close → editDialogVisible=false', async () => {
    const wrapper = mountComp(dialogStub)
    await flushPromises()
    const vm = st(wrapper)
    vm.openEditDialog('population')
    await nextTick()
    expect(vm.editDialogVisible).toBe(true)
    expect(wrapper.find('.section-form-stub').exists()).toBe(true)
    wrapper.findComponent({ name: 'SectionDataForm' }).vm.$emit('close')
    await flushPromises()
    expect(vm.editDialogVisible).toBe(false)
  })
})
