import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { nextTick, reactive } from 'vue'

const { replaceMock, getMock } = vi.hoisted(() => ({
  replaceMock: vi.fn(),
  getMock: vi.fn(),
}))

let routeState = reactive<{ query: Record<string, unknown> }>({ query: {} })

vi.mock('vue-router', () => ({
  useRoute: () => routeState,
  useRouter: () => ({ replace: replaceMock }),
}))

vi.mock('@/api/request', () => ({
  get: getMock,
}))

vi.mock('@/views/system/AccountPackage.vue', () => ({
  default: { name: 'AccountPackageStub', template: '<div class="stub-quick">快速开通内容</div>' },
}))
vi.mock('@/views/system/UserManagement.vue', () => ({
  default: {
    name: 'UserManagementStub',
    template: '<div class="stub-accounts">本机账户内容</div>',
  },
}))

import SettingsCenter from '@/views/system/SettingsCenter.vue'

const catalog = {
  pages: [
    { key: 'dashboard', label: '工作台', can_edit: false },
    { key: 'projects', label: '项目管理', can_edit: true },
  ],
  presets: [
    {
      key: 'business_edit',
      label: '业务员（推荐）',
      description: '业务页面',
      edit_count: 49,
      view_count: 5,
    },
    {
      key: 'all_edit',
      label: '超级管理员',
      description: '全部页面',
      edit_count: 70,
      view_count: 5,
    },
  ],
}

function mountComp() {
  return mount(SettingsCenter, {
    global: { stubs: { RouterLink: { template: '<a><slot /></a>' } } },
  })
}

describe('三页签账号与权限设置中心', () => {
  beforeEach(() => {
    replaceMock.mockClear()
    getMock.mockReset()
    getMock.mockResolvedValue(catalog)
    routeState = reactive({ query: {} })
  })

  it('三个页签均渲染：快速开通 / 本机账户 / 权限口径', async () => {
    const w = mountComp()
    await flushPromises()
    const text = w.text()
    expect(text).toContain('快速开通')
    expect(text).toContain('本机账户')
    expect(text).toContain('权限口径')
    expect(w.find('.stub-quick').exists()).toBe(true)
  })

  it('默认激活 quick；query.tab=accounts 时激活本机账户', async () => {
    routeState.query = { tab: 'accounts' }
    const w = mountComp()
    await flushPromises()
    expect((w.vm as any).activeTab).toBe('accounts')
  })

  it('非法 tab 回落 quick', async () => {
    routeState.query = { tab: 'nonsense' }
    const w = mountComp()
    await flushPromises()
    expect((w.vm as any).activeTab).toBe('quick')
  })

  it('切换页签同步到路由 query，且保留其它 query 参数', async () => {
    routeState.query = { foo: '1' }
    const w = mountComp()
    await flushPromises()
    ;(w.vm as any).onTabChange('policy')
    expect(replaceMock).toHaveBeenCalledWith({ query: { foo: '1', tab: 'policy' } })
  })

  it('重复切换到当前页签不触发路由跳转', async () => {
    routeState.query = { tab: 'quick' }
    const w = mountComp()
    await flushPromises()
    ;(w.vm as any).onTabChange('quick')
    expect(replaceMock).not.toHaveBeenCalled()
  })

  it('路由 query 变化时同步激活页签（含相同值不重复赋值）', async () => {
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    expect(vm.activeTab).toBe('quick')
    routeState.query = { tab: 'accounts' }
    await nextTick()
    expect(vm.activeTab).toBe('accounts')
    routeState.query = { tab: 'accounts' }
    await nextTick()
    expect(vm.activeTab).toBe('accounts')
    routeState.query = { tab: 'policy' }
    await nextTick()
    expect(vm.activeTab).toBe('policy')
  })

  it('路由 query 已是目标 tab 时切页签不重复 replace；模板点击切换也生效', async () => {
    routeState.query = { tab: 'accounts' }
    const w = mountComp()
    await flushPromises()
    const vm = w.vm as any
    // 不等待 watch flush：activeTab 仍为 accounts，但 route.query.tab 已改为 quick
    routeState.query = { tab: 'quick' }
    vm.onTabChange('quick')
    expect(vm.activeTab).toBe('quick')
    expect(replaceMock).not.toHaveBeenCalled()

    await nextTick()
    const buttons = w.findAll('button.settings-tab')
    await buttons[2].trigger('click')
    await flushPromises()
    expect(vm.activeTab).toBe('policy')
    expect(replaceMock).toHaveBeenCalled()
  })

  it('权限口径目录返回空值时回落空目录对象', async () => {
    routeState.query = { tab: 'policy' }
    getMock.mockResolvedValueOnce(null)
    const w = mountComp()
    await flushPromises()
    expect(w.find('.permission-policy-tab').exists()).toBe(true)
    expect(w.text()).not.toContain('仅支持只读的页面列表')
  })

  it('权限口径目录加载失败时静默降级为空目录', async () => {
    routeState.query = { tab: 'policy' }
    getMock.mockRejectedValueOnce(new Error('catalog unavailable'))
    const w = mountComp()
    await flushPromises()
    expect(w.find('.permission-policy-tab').exists()).toBe(true)
    expect(w.text()).not.toContain('仅支持只读的页面列表')
  })

  it('权限口径页签加载目录并列出只读页', async () => {
    routeState.query = { tab: 'policy' }
    const w = mountComp()
    await flushPromises()
    expect(getMock).toHaveBeenCalledWith('/account-packages/authorization-catalog')
    expect(w.text()).toContain('仅支持只读的页面')
    expect(w.text()).toContain('工作台')
    expect(w.text()).toContain('业务员（推荐）')
  })
})
