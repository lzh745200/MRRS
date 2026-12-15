import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

const { replaceMock, routeState, getMock } = vi.hoisted(() => ({
  replaceMock: vi.fn(),
  routeState: { query: {} as Record<string, unknown> },
  getMock: vi.fn(),
}))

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
    routeState.query = {}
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
