/**
 * 系统管理合并入口（v1.18.68）：
 * - ConsoleTabs：子 Tab 由 ?sub= 驱动、切换写回 query、invalid 回退、空 tabs 兜底；
 * - 4 个 Center：只负责把「一个入口」映射到 2 个子页，并声明默认子 Tab。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises, mount, config } from '@vue/test-utils'
import { markRaw } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'

// setup.ts 注入了全局 stub router；本文件每个用例自建真实 router。
config.global.plugins = []

const hoisted = vi.hoisted(() => {
  const makeStub = (name: string) => ({ name: `${name}Stub`, render: () => null })
  return { makeStub }
})

vi.mock('@/views/system/consoles/ConsoleTabs.vue', () => ({
  __esModule: true,
  default: {
    name: 'ConsoleTabsStub',
    props: ['testId', 'tabs', 'defaultKey'],
    template:
      '<div class="ct-stub" :data-testid="testId">' +
      '<span v-for="tab in tabs" :key="tab.key" class="ct-key">{{ tab.key }}</span></div>',
  },
}))

vi.mock('@/views/system/PermissionPacks.vue', () => ({
  __esModule: true,
  default: hoisted.makeStub('PermissionPacks'),
}))
vi.mock('@/views/system/Role.vue', () => ({ __esModule: true, default: hoisted.makeStub('Role') }))
vi.mock('@/views/system/OrgGrant.vue', () => ({
  __esModule: true,
  default: hoisted.makeStub('OrgGrant'),
}))
vi.mock('@/views/system/GrantImport.vue', () => ({
  __esModule: true,
  default: hoisted.makeStub('GrantImport'),
}))
vi.mock('@/views/system/SettingsOverview.vue', () => ({
  __esModule: true,
  default: hoisted.makeStub('SettingsOverview'),
}))
vi.mock('@/views/system/HealthCheck.vue', () => ({
  __esModule: true,
  default: hoisted.makeStub('HealthCheck'),
}))
vi.mock('@/views/system/SecretsManagement.vue', () => ({
  __esModule: true,
  default: hoisted.makeStub('SecretsManagement'),
}))
vi.mock('@/views/system/EncryptionSettings.vue', () => ({
  __esModule: true,
  default: hoisted.makeStub('EncryptionSettings'),
}))

import PermissionCenter from '@/views/system/consoles/PermissionCenter.vue'
import OrgGrantCenter from '@/views/system/consoles/OrgGrantCenter.vue'
import HealthCenter from '@/views/system/consoles/HealthCenter.vue'
import CryptoCenter from '@/views/system/consoles/CryptoCenter.vue'

/** 上面的 vi.mock 只服务 4 个 Center；ConsoleTabs 自身的行为测试用真实组件 */
const RealConsoleTabs = (
  (await vi.importActual('@/views/system/consoles/ConsoleTabs.vue')) as any
).default

const AStub = markRaw({ name: 'AStub', props: ['embedded'], render: () => null })
const BStub = markRaw({ name: 'BStub', props: ['embedded'], render: () => null })

const ElTabsStub = {
  name: 'ElTabsStub',
  props: ['modelValue'],
  emits: ['update:modelValue'],
  template: '<div class="tabs"><slot /></div>',
}
const ElTabPaneStub = {
  name: 'ElTabPaneStub',
  props: ['label', 'name'],
  template: '<div class="pane" :data-name="name">{{ label }}</div>',
}

const STUBS = { 'el-tabs': ElTabsStub, 'el-tab-pane': ElTabPaneStub }

function makeRouter() {
  const Noop = { name: 'Noop', render: () => null }
  return createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/system/console/:group', name: 'Console', component: Noop }],
  })
}

async function mountTabs(path: string, tabs: any[], defaultKey = 'a') {
  const router = makeRouter()
  await router.push(path)
  await router.isReady()
  const wrapper = mount(RealConsoleTabs, {
    props: { testId: 'x', tabs, defaultKey },
    global: { plugins: [router], stubs: STUBS },
  })
  await flushPromises()
  return { wrapper, router }
}

describe('Consoles / ConsoleTabs', () => {
  beforeEach(() => vi.clearAllMocks())

  it('?sub= 合法时选中对应子 Tab，并把 embedded 传给子页', async () => {
    const { wrapper } = await mountTabs('/system/console/org?tab=system-permission-packs&sub=b', [
      { key: 'a', label: 'A', component: AStub },
      { key: 'b', label: 'B', component: BStub },
    ])
    expect(wrapper.find('[data-testid="x-pane-b"]').exists()).toBe(true)
    expect(wrapper.findComponent(BStub).props('embedded')).toBe(true)
  })

  it('?sub= 缺失/非法时回退 defaultKey；切换子 Tab 写回 query.sub', async () => {
    const { wrapper, router } = await mountTabs('/system/console/org?tab=system-permission-packs', [
      { key: 'a', label: 'A', component: AStub },
      { key: 'b', label: 'B', component: BStub },
    ])
    expect(wrapper.find('[data-testid="x-pane-a"]').exists()).toBe(true)

    const replaceSpy = vi.spyOn(router, 'replace')
    wrapper.findComponent(ElTabsStub).vm.$emit('update:modelValue', 'b')
    await flushPromises()

    expect(replaceSpy).toHaveBeenCalledTimes(1)
    expect(replaceSpy.mock.calls[0][0]).toMatchObject({
      path: '/system/console/org',
      query: { tab: 'system-permission-packs', sub: 'b' },
    })
    expect(router.currentRoute.value.query.sub).toBe('b')
    expect(wrapper.find('[data-testid="x-pane-b"]').exists()).toBe(true)
  })

  it('defaultKey 不在 tabs 中时，activeComponent 回退首个 tab；空 tabs 不崩溃', async () => {
    const fallback = await mountTabs('/system/console/org?tab=system-permission-packs', [
      { key: 'a', label: 'A', component: AStub },
    ], 'missing')
    expect(fallback.wrapper.findComponent(AStub).exists()).toBe(true)

    const empty = await mountTabs('/system/console/org?tab=system-permission-packs', [], 'a')
    expect(empty.wrapper.find('[data-testid="x-pane-a"]').exists()).toBe(true)
  })
})

describe('Consoles / Center 映射', () => {
  const cases: Array<[string, any, string, string[]]> = [
    ['permission-center', PermissionCenter, 'packs', ['packs', 'roles']],
    ['org-grant-center', OrgGrantCenter, 'matrix', ['matrix', 'import']],
    ['health-center', HealthCenter, 'overview', ['overview', 'check']],
    ['crypto-center', CryptoCenter, 'keys', ['keys', 'database']],
  ]

  it.each(cases)('%s 声明默认子 Tab 与两个子页', (testId, Comp, defaultKey, keys) => {
    const wrapper = mount(Comp)
    const tabs = wrapper.find('.ct-stub')
    expect(tabs.attributes('data-testid')).toBe(testId)
    expect(wrapper.findAll('.ct-key').map((n) => n.text())).toEqual(keys)
    expect(wrapper.findComponent({ name: 'ConsoleTabsStub' }).props('defaultKey')).toBe(defaultKey)
  })
})
