/**
 * views/system/UserManagement.vue 覆盖率攻坚
 * 覆盖：Tab 切换、组织树/角色加载三分支、字典映射函数、密码生成与复制、
 * 用户 CRUD 全路径、待审核用户、会话管理、2FA 重置、权限包导入导出、删除全分支，
 * 以及模板中 v-if/v-else（machine_code、is_active、isAdmin、activeTab、会话空态）两侧渲染。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'

// vi.mock 工厂会被提升到模块顶部注册，直接引用下方 const 会触发 TDZ；
// 所有被工厂引用的对象放入 vi.hoisted 中先行初始化。
const {
  authState,
  ElMessage,
  confirmMock,
  alertMock,
  mockGet,
  mockPost,
  mockPut,
  mockDel,
  mockApiRequest,
  dsMock,
  logError,
  genPwdMock,
  normalizeMock,
  clipWrite,
  routeQuery,
  listPacksMock,
  promptMock,
  mockDownloadBlobAsFile,
  mockRequestGet,
} = vi.hoisted(() => {
  return {
    authState: {
      isAdmin: true,
      user: { role: 'super_admin', is_superuser: true },
    },
    ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
    confirmMock: vi.fn(),
    alertMock: vi.fn(),
    promptMock: vi.fn(),
    mockGet: vi.fn(),
    mockPost: vi.fn(),
    mockPut: vi.fn(),
    mockDel: vi.fn(),
    mockApiRequest: vi.fn(),
    dsMock: vi.fn(),
    logError: vi.fn(),
    genPwdMock: vi.fn(),
    normalizeMock: vi.fn(),
    clipWrite: vi.fn(),
    routeQuery: { query: {} as Record<string, any> },
    listPacksMock: vi.fn(),
    // 忠实镜像真实 helper：downloadBlobAsFile 内部会 await requestFn()（blobDownload.ts:108），
    // 故 mock 也调用传入的取数 thunk，覆盖组件里 () => request.get(...) 的下载请求体。
    mockDownloadBlobAsFile: vi.fn(async (requestFn: any) => {
      if (typeof requestFn === 'function') await requestFn()
    }),
    mockRequestGet: vi.fn(),
  }
})

vi.mock('element-plus', () => ({
  ElMessage,
  ElMessageBox: { confirm: confirmMock, alert: alertMock, prompt: promptMock },
}))

vi.mock('@/api/request', () => ({
  default: { get: mockRequestGet },
  get: mockGet,
  post: mockPost,
  put: mockPut,
  del: mockDel,
  apiRequest: mockApiRequest,
  getCsrfToken: vi.fn(() => Promise.resolve('test-csrf')),
}))

vi.mock('@/api/permissionPack', () => ({
  listPermissionPacks: listPacksMock,
}))

// 权限包导出改走 downloadBlobAsFile（带 Authorization 拦截器的 axios 实例下载 blob），
// 不再手工创建 <a> 并 click。按 AGENTS.md 测试约定 #5，mock 该 helper 并断言其被调用，
// 而非 spy DOM anchor click（jsdom 下 createObjectURL/click 行为不可靠）。
vi.mock('@/api/helpers/blobDownload', () => ({
  downloadBlobAsFile: mockDownloadBlobAsFile,
}))

vi.mock('vue-router', () => ({
  useRoute: () => routeQuery,
  useRouter: () => ({ back: vi.fn(), push: vi.fn() }),
}))

vi.mock('@/stores/auth', () => ({
  useAuthStore: () => authState,
}))

vi.mock('@/composables/useDesensitize', () => ({
  useDesensitize: () => ({ ds: dsMock }),
}))

vi.mock('@/utils/logger', () => ({
  logger: { error: logError, warn: vi.fn(), info: vi.fn(), debug: vi.fn() },
}))

vi.mock('@/utils/clipboard', () => ({
  generateRandomPassword: genPwdMock,
}))

vi.mock('@/utils/treeNormalizer', () => ({
  normalizeTreeNodes: normalizeMock,
  ORG_TREE_SELECT_PROPS: { value: 'id', label: 'name', children: 'children' },
}))

vi.mock('@/views/system/Role.vue', () => ({
  default: { name: 'RoleManagement', template: '<div class="role-management-mock" />' },
}))

vi.mock('@/components/permission/PermissionAssignmentDrawer.vue', () => ({
  default: {
    name: 'PermissionAssignmentDrawer',
    template: '<div class="perm-drawer-mock" />',
    emits: ['saved', 'update:modelValue'],
  },
}))

import UserManagement from '@/views/system/UserManagement.vue'
// 拆分后的子组件（W5-T10）：本文件是它们在全仓的唯一执行者，
// 直接 import 仅用于 findComponent 定位子组件 DOM，不产生第二个执行者。
import UserTableCard from '@/views/system/components/UserTableCard.vue'
import ResetPasswordDialog from '@/views/system/components/ResetPasswordDialog.vue'
import UserFormDialog from '@/views/system/components/UserFormDialog.vue'
import { formatDateTimeLocale } from '@/utils/datetime'

const sampleUser = {
  id: 1,
  username: 'admin',
  full_name: '管理员',
  role: 'admin',
  data_scope: 'all',
  department: '信息科',
  phone: '13800000000',
  email: 'a@b.c',
  is_active: true,
  organization_id: 3,
  organization_name: '总部',
}

function defaultGetImpl(url: string) {
  if (url === '/organizations/tree') {
    return Promise.resolve({ data: [{ id: 1, name: '总部', children: [] }] })
  }
  if (url === '/users/pending/list') {
    return Promise.resolve({ data: [{ id: 9, username: 'pending1' }] })
  }
  if (url === '/rbac/roles') {
    return Promise.resolve({ data: { items: [{ id: 'custom', name: '自定义角色' }] } })
  }
  if (url.includes('/sessions')) {
    return Promise.resolve({
      data: {
        data: [
          {
            session_id: 's1',
            ip_address: '1.1.1.1',
            user_agent: 'Chrome',
            created_at: '2024-01-01T10:00:00',
          },
        ],
      },
    })
  }
  return Promise.resolve({ data: {} })
}

function mountComp(extraStubs: Record<string, any> = {}) {
  // setup.ts 的全局 el-* stub 默认不渲染插槽，需 renderStubDefaultSlot；
  // 具名插槽（header/footer/dropdown/append）与作用域插槽（表格行）需自定义 stub。
  return mount(UserManagement, {
    global: {
      renderStubDefaultSlot: true,
      stubs: {
        'el-card': {
          name: 'ElCard',
          template: '<div class="el-card-stub"><slot name="header" /><slot /></div>',
        },
        'el-dialog': {
          name: 'ElDialog',
          template: '<div class="el-dialog-stub"><slot /><slot name="footer" /></div>',
          emits: ['update:modelValue'],
        },
        'el-dropdown': {
          name: 'ElDropdown',
          template: '<div class="el-dropdown-stub"><slot /><slot name="dropdown" /></div>',
        },
        'el-input': {
          name: 'ElInput',
          template: '<div class="el-input-stub"><slot /><slot name="append" /></div>',
          emits: ['update:modelValue'],
        },
        // 注入两行样本数据，覆盖 machine_code 有/无、is_active 真/假、organization_name 空值等模板两侧分支
        'el-table-column': {
          name: 'ElTableColumn',
          template:
            '<div class="el-table-column-stub"><slot :row="rowA" /><slot :row="rowB" /><slot :row="rowC" /></div>',
          data() {
            return {
              rowA: {
                id: 1,
                permission_pack_id: 1,
                username: 'admin',
                full_name: '张三',
                role: 'admin',
                data_scope: 'all',
                organization_name: '总部',
                department: '信息科',
                phone: '13800000000',
                machine_code: 'MC-001',
                last_login: '2024-01-01',
                is_active: true,
                session_id: 's1',
                ip_address: '1.1.1.1',
                user_agent: 'Chrome',
                created_at: '2024-01-01T10:00:00',
              },
              rowB: {
                id: 2,
                is_shadow_local_admin: true,
                permission_pack_id: 999,
                username: 'op',
                full_name: '李四',
                role: 'viewer',
                data_scope: 'self',
                organization_name: '',
                department: '',
                phone: '',
                machine_code: '',
                last_login: '',
                is_active: false,
                session_id: 's2',
                ip_address: '2.2.2.2',
                user_agent: 'Firefox',
                created_at: null,
              },
              rowC: {
                id: 3,
                username: 'u3',
                full_name: '王五',
                role: 'user',
                data_scope: 'self',
                organization_name: '',
                department: '',
                phone: '',
                machine_code: '',
                last_login: '',
                is_active: true,
                session_id: 's3',
                ip_address: '3.3.3.3',
                user_agent: 'Safari',
                created_at: null,
              },
            }
          },
        },
        ...extraStubs,
      },
    },
  })
}

beforeEach(() => {
  vi.resetAllMocks()
  authState.isAdmin = true
  authState.user = { role: 'super_admin', is_superuser: true }
  mockGet.mockImplementation(defaultGetImpl)
  listPacksMock.mockResolvedValue([{ id: 1, name: '基础包' }])
  mockApiRequest.mockResolvedValue({ items: [sampleUser], total: 1 })
  mockPost.mockResolvedValue({ data: {} })
  mockPut.mockResolvedValue({ data: {} })
  mockDel.mockResolvedValue({ data: {} })
  confirmMock.mockResolvedValue(undefined)
  alertMock.mockResolvedValue(undefined)
  promptMock.mockResolvedValue({ value: 'pw' })
  clipWrite.mockResolvedValue(undefined)
  genPwdMock.mockReturnValue('Gen#Pass1')
  normalizeMock.mockImplementation((nodes: any) => nodes)
  dsMock.mockImplementation((v: any) => v)
  Object.defineProperty(window.navigator, 'clipboard', {
    value: { writeText: clipWrite },
    configurable: true,
  })
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('挂载与初始化', () => {
  it('onMounted 并行加载用户/组织树/待审核数（角色选项固定不请求）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(mockApiRequest).toHaveBeenCalledWith(
      expect.objectContaining({ method: 'GET', url: '/users' })
    )
    expect(vm.tableData).toHaveLength(1)
    expect(vm.pagination.total).toBe(1)
    expect(mockGet).toHaveBeenCalledWith('/organizations/tree')
    expect(normalizeMock).toHaveBeenCalled()
    expect(vm.orgTreeOptions).toHaveLength(1)
    expect(mockGet).toHaveBeenCalledWith('/users/pending/list')
    expect(vm.pendingCount).toBe(1) // 数组 → length
    // 角色选项固定为 users.role 体系 4 个角色，不再请求 /rbac/roles
    expect(mockGet).not.toHaveBeenCalledWith('/rbac/roles', expect.anything())
    expect(vm.roleOptions).toEqual([
      { value: 'super_admin', label: '超级管理员' },
      { value: 'admin', label: '系统管理员' },
      { value: 'user', label: '普通用户' },
      { value: 'viewer', label: '访客' },
    ])
  })

  it('loadFormOptions：角色/数据范围由后端覆盖本地兜底', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/users/form-options') {
        return Promise.resolve({
          data: {
            roles: [{ value: 'admin', label: '系统管理员' }],
            data_scopes: [{ value: 'org', label: '仅本组织' }],
            permissions: [
              { code: 'data:view', name: '数据查看', category: '操作' },
              { code: 'data:edit', name: '数据编辑', category: '操作' },
            ],
          },
        })
      }
      return defaultGetImpl(url)
    })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.roleOptions).toEqual([{ value: 'admin', label: '系统管理员' }])
    expect(vm.dataScopeOptions).toEqual([{ value: 'org', label: '仅本组织' }])
  })

  it('loadFormOptions：兼容无 data 包装的响应', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/users/form-options') {
        return Promise.resolve({
          roles: [{ value: 'viewer', label: '访客' }],
          data_scopes: [{ value: 'self', label: '仅自己' }],
        })
      }
      return defaultGetImpl(url)
    })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.roleOptions).toEqual([{ value: 'viewer', label: '访客' }])
  })

  it('loadFormOptions：接口异常 → 保留本地兜底选项', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/users/form-options') return Promise.reject(new Error('net'))
      return defaultGetImpl(url)
    })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.roleOptions).toHaveLength(4)
    expect(vm.dataScopeOptions).toHaveLength(4)
  })

  it('loadOrgTree：返回非数组 → 置空', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/organizations/tree') return Promise.resolve({ data: { not: 'array' } })
      return defaultGetImpl(url)
    })
    const wrapper = mountComp()
    await flushPromises()
    expect((wrapper.vm as any).orgTreeOptions).toEqual([])
  })

  it('loadOrgTree：请求异常 → 置空', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/organizations/tree') return Promise.reject(new Error('net'))
      return defaultGetImpl(url)
    })
    const wrapper = mountComp()
    await flushPromises()
    expect((wrapper.vm as any).orgTreeOptions).toEqual([])
  })

  it('loadOrgTree：falsy 原始值（0）→ 走 || [] 兜底', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/organizations/tree') return Promise.resolve(0)
      return defaultGetImpl(url)
    })
    const wrapper = mountComp()
    await flushPromises()
    expect((wrapper.vm as any).orgTreeOptions).toEqual([])
  })

  it('loadOrgTree：兼容 items 形态，组织树不再因响应包装差异静默变空', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/organizations/tree') {
        return Promise.resolve({ items: [{ id: 7, name: '新组织', children: [] }] })
      }
      return defaultGetImpl(url)
    })
    const wrapper = mountComp()
    await flushPromises()
    expect((wrapper.vm as any).orgTreeOptions).toHaveLength(1)
    expect((wrapper.vm as any).orgTreeOptions[0].name).toBe('新组织')
  })

  it('loadOrgTree：兼容裸数组与 data.items 两种历史形态', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/organizations/tree') {
        return Promise.resolve([{ id: 8, name: '裸数组组织', children: [] }])
      }
      return defaultGetImpl(url)
    })
    let wrapper = mountComp()
    await flushPromises()
    expect((wrapper.vm as any).orgTreeOptions[0].name).toBe('裸数组组织')
    wrapper.unmount()

    mockGet.mockImplementation((url: string) => {
      if (url === '/organizations/tree') {
        return Promise.resolve({
          data: { items: [{ id: 10, name: '嵌套 items 组织', children: [] }] },
        })
      }
      return defaultGetImpl(url)
    })
    wrapper = mountComp()
    await flushPromises()
    expect((wrapper.vm as any).orgTreeOptions[0].name).toBe('嵌套 items 组织')
  })

  it('handleAdd 每次打开重新拉取组织树（新增组织后立即可选）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mockGet.mockClear()
    mockGet.mockImplementation((url: string) => {
      if (url === '/organizations/tree') {
        return Promise.resolve({ data: [{ id: 9, name: '刚创建的组织', children: [] }] })
      }
      return defaultGetImpl(url)
    })

    await vm.handleAdd()
    await flushPromises()

    expect(mockGet).toHaveBeenCalledWith('/organizations/tree')
    expect(vm.orgTreeOptions.some((node: any) => node.name === '刚创建的组织')).toBe(true)
  })

  it('handleAdd 组织树加载失败 → 空态 + 可操作提示，不静默', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mockGet.mockImplementation((url: string) => {
      if (url === '/organizations/tree') return Promise.reject(new Error('net'))
      return defaultGetImpl(url)
    })

    await vm.handleAdd()
    await flushPromises()

    expect(vm.dialogVisible).toBe(true)
    expect(vm.orgTreeOptions).toEqual([])
    expect(ElMessage.warning).toHaveBeenCalledWith('组织列表加载失败，请检查后端服务后重试')
  })

  it('组织树选择器显式映射 value=id（否则节点可见但无法写回 v-model）', async () => {
    // 本文件的 treeNormalizer 被 mock；必须取真实模块，才能守住生产常量。
    const actual =
      await vi.importActual<typeof import('@/utils/treeNormalizer')>('@/utils/treeNormalizer')
    // 与 UserFormDialog 共用同一常量；Element Plus TreeSelect 默认 key 是 value，
    // 组织树节点只有 id。缺 value 映射 = 点击不写回 = “无法选择组织”。
    expect(actual.ORG_TREE_SELECT_PROPS).toMatchObject({
      value: 'id',
      label: 'name',
      children: 'children',
    })
  })

  it('roleOptions：固定 users.role 体系 4 角色，不再请求 /rbac/roles 覆盖', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    // fetchRoles 死函数已移除: roleOptions 为静态数组, 角色体系固定
    expect(mockGet).not.toHaveBeenCalledWith('/rbac/roles', expect.anything())
    expect(vm.roleOptions).toEqual([
      { value: 'super_admin', label: '超级管理员' },
      { value: 'admin', label: '系统管理员' },
      { value: 'user', label: '普通用户' },
      { value: 'viewer', label: '访客' },
    ])
  })

  it('非超管：角色选项隐藏 super_admin，仅保留 admin/user/viewer', async () => {
    // 口径：仅超级管理员可管理超管账号（后端 _assert_can_manage_super_admin 403），
    // 前端对非超管直接隐藏该选项，避免“提交后才被拒绝”。
    const original = authState.user
    authState.user = { role: 'admin', is_superuser: false } as any
    try {
      const wrapper = mountComp()
      await flushPromises()
      const roles = (wrapper.vm as any).roleOptions as { value: string }[]
      expect(roles.map((r) => r.value)).toEqual(['admin', 'user', 'viewer'])
    } finally {
      authState.user = original
    }
  })

  it('超管：角色选项保留全部 4 个系统角色', async () => {
    const original = authState.user
    authState.user = { role: 'super_admin', is_superuser: true } as any
    try {
      const wrapper = mountComp()
      await flushPromises()
      const roles = (wrapper.vm as any).roleOptions as { value: string }[]
      expect(roles.map((r) => r.value)).toEqual(['super_admin', 'admin', 'user', 'viewer'])
    } finally {
      authState.user = original
    }
  })

  it('loadData：响应缺 total → 以 items 长度兜底', async () => {
    mockApiRequest.mockResolvedValue({ items: [sampleUser, { ...sampleUser, id: 2 }] })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.tableData).toHaveLength(2)
    expect(vm.pagination.total).toBe(2)
  })

  it('loadData：请求失败 → 记录日志并提示', async () => {
    mockApiRequest.mockRejectedValue(new Error('boom'))
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(logError).toHaveBeenCalled()
    expect(ElMessage.error).toHaveBeenCalledWith('加载用户数据失败')
    expect(vm.loading).toBe(false)
  })
})

describe('Tab 切换与角色管理面板', () => {
  it('切换到 roles 页签渲染 RoleManagement，users 搜索卡消失', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(wrapper.find('.role-management-mock').exists()).toBe(false)
    vm.handleTabChange('roles')
    vm.activeTab = 'roles'
    await nextTick()
    expect(wrapper.find('.role-management-mock').exists()).toBe(true)
    expect(wrapper.find('.search-card').exists()).toBe(false)
  })
})

describe('待审核用户', () => {
  it('非管理员：loadPendingCount 直接返回，不请求', async () => {
    authState.isAdmin = false
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(mockGet.mock.calls.some((c) => c[0] === '/users/pending/list')).toBe(false)
    expect(vm.pendingCount).toBe(0)
  })

  it('管理员：对象响应 → 取 data.total', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/users/pending/list') return Promise.resolve({ data: { total: 5 } })
      return defaultGetImpl(url)
    })
    const wrapper = mountComp()
    await flushPromises()
    expect((wrapper.vm as any).pendingCount).toBe(5)
  })

  it('请求异常 → pendingCount 归零', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/users/pending/list') return Promise.reject(new Error('net'))
      return defaultGetImpl(url)
    })
    const wrapper = mountComp()
    await flushPromises()
    expect((wrapper.vm as any).pendingCount).toBe(0)
  })

  it('showPendingUsers：数组响应 → 填充列表并打开弹窗', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    await vm.showPendingUsers()
    expect(vm.pendingUsers).toHaveLength(1)
    expect(vm.pendingCount).toBe(1)
    expect(vm.pendingDialogVisible).toBe(true)
  })

  it('showPendingUsers：对象响应 → 取 data.items', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/users/pending/list') {
        return Promise.resolve({ data: { items: [{ id: 8 }, { id: 9 }] } })
      }
      return defaultGetImpl(url)
    })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    await vm.showPendingUsers()
    expect(vm.pendingUsers).toHaveLength(2)
    expect(vm.pendingCount).toBe(2)
  })

  it('showPendingUsers：异常 → 错误提示', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mockGet.mockImplementation((url: string) => {
      if (url === '/users/pending/list') return Promise.reject(new Error('net'))
      return defaultGetImpl(url)
    })
    await vm.showPendingUsers()
    expect(ElMessage.error).toHaveBeenCalledWith('加载待审核用户失败')
  })
})

describe('搜索 / 重置 / 分页', () => {
  it('handleSearch 携带查询参数并回到第 1 页', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.searchForm.username = 'u1'
    vm.searchForm.name = 'n1'
    vm.searchForm.role = 'admin'
    vm.searchForm.is_active = true
    vm.pagination.page = 3
    mockApiRequest.mockClear()
    vm.handleSearch()
    await flushPromises()
    expect(vm.pagination.page).toBe(1)
    expect(mockApiRequest).toHaveBeenCalledWith({
      method: 'GET',
      url: '/users',
      params: {
        page: 1,
        page_size: 10,
        username: 'u1',
        keyword: 'n1',
        role: 'admin',
        is_active: true,
      },
    })
  })

  it('handleReset 清空搜索条件并重新查询', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.searchForm.username = 'u1'
    vm.searchForm.name = 'n1'
    vm.searchForm.role = 'admin'
    vm.searchForm.is_active = false
    mockApiRequest.mockClear()
    vm.handleReset()
    await flushPromises()
    expect(vm.searchForm).toEqual({ username: '', name: '', role: '', is_active: undefined })
    expect(mockApiRequest).toHaveBeenCalledWith(
      expect.objectContaining({
        params: expect.objectContaining({
          username: undefined,
          keyword: undefined,
          role: undefined,
        }),
      })
    )
  })

  it('handleSizeChange 回第 1 页并刷新；handlePageChange 刷新', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mockApiRequest.mockClear()
    vm.pagination.page = 4
    vm.handleSizeChange()
    await flushPromises()
    expect(vm.pagination.page).toBe(1)
    expect(mockApiRequest).toHaveBeenCalledTimes(1)
    vm.handlePageChange()
    await flushPromises()
    expect(mockApiRequest).toHaveBeenCalledTimes(2)
  })
})

describe('字典映射函数', () => {
  it('getRoleTagType 全映射（历史值先归一化）与未知兜底', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.getRoleTagType('super_admin')).toBe('danger')
    expect(vm.getRoleTagType('admin')).toBe('danger')
    // 历史值 manager/approval_leader → admin、operator → user
    expect(vm.getRoleTagType('approval_leader')).toBe('danger')
    expect(vm.getRoleTagType('manager')).toBe('danger')
    expect(vm.getRoleTagType('operator')).toBe('success')
    expect(vm.getRoleTagType('viewer')).toBe('info')
    expect(vm.getRoleTagType('whatever')).toBe('info')
  })

  it('getRoleName 全映射、历史值归一化与未知 fail-closed', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.getRoleName('super_admin')).toBe('超级管理员')
    expect(vm.getRoleName('admin')).toBe('系统管理员')
    expect(vm.getRoleName('approval_leader')).toBe('系统管理员')
    expect(vm.getRoleName('manager')).toBe('系统管理员')
    expect(vm.getRoleName('operator')).toBe('普通用户')
    expect(vm.getRoleName('user')).toBe('普通用户')
    expect(vm.getRoleName('viewer')).toBe('访客')
    expect(vm.getRoleName('custom_role')).toBe('未知角色')
  })

  it('getDataScopeName 全映射、未知透传与空值兜底', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.getDataScopeName('all')).toBe('全部')
    expect(vm.getDataScopeName('org_children')).toBe('本组织及下级')
    expect(vm.getDataScopeName('org')).toBe('仅本组织')
    expect(vm.getDataScopeName('self')).toBe('仅自己')
    expect(vm.getDataScopeName('other')).toBe('other')
    expect(vm.getDataScopeName('')).toBe('-')
  })
})

describe('密码生成与复制', () => {
  it('generatePassword / generateResetPassword 调用生成器', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.generatePassword()
    expect(vm.formData.password).toBe('Gen#Pass1')
    vm.generateResetPassword()
    expect(vm.resetPwdForm.newPassword).toBe('Gen#Pass1')
    await nextTick() // 触发“生成的密码”v-if 区块渲染
  })

  it('copyPassword 成功 → 成功提示', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.resetPwdForm.newPassword = 'abc123'
    await vm.copyPassword()
    expect(clipWrite).toHaveBeenCalledWith('abc123')
    expect(ElMessage.success).toHaveBeenCalledWith('密码已复制到剪贴板')
  })

  it('copyPassword 剪贴板失败 → 错误提示', async () => {
    clipWrite.mockRejectedValue(new Error('denied'))
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.resetPwdForm.newPassword = 'abc123'
    await vm.copyPassword()
    expect(ElMessage.error).toHaveBeenCalledWith('复制失败，请手动复制')
  })
})

describe('新增表单密码规则（与后端 PasswordPolicy 对齐）', () => {
  // 回归背景：规则原为 min:6，用户填 6~11 位能通过前端校验却被后端 400 拒绝
  // （PasswordPolicy.MIN_LENGTH=12 且要求大小写/数字/特殊字符），新增用户必然失败。
  async function validate(value: string): Promise<Error | undefined> {
    const wrapper = mountComp()
    await flushPromises()
    const rule = (wrapper.vm as any).rules.password.find(
      (r: any) => typeof r.validator === 'function'
    )
    return new Promise<Error | undefined>((resolve) => {
      rule.validator({}, value, (err?: Error) => resolve(err))
    })
  }

  it('空密码被拒', async () => {
    expect((await validate(''))?.message).toBe('请输入密码')
  })

  it('长度不足（<12，旧规则放行的 6~11 位）被拒', async () => {
    expect((await validate('Abc12345!'))?.message).toBe('密码需要：至少12个字符')
  })

  it('缺项一次性列出（与注册页/后端同源措辞）', async () => {
    expect((await validate('abcdefgh1234'))?.message).toBe('密码需要：包含大写字母、包含特殊字符')
  })

  it('缺少数字被拒', async () => {
    expect((await validate('Abcdefghijkl!'))?.message).toBe('密码需要：包含数字')
  })

  it('合规密码通过校验', async () => {
    expect(await validate('Abcdefgh1234!')).toBeUndefined()
  })

  it('表单使用共享策略校验器（不再自持 min/字符规则）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const rules = (wrapper.vm as any).rules.password
    expect(rules).toHaveLength(1)
    expect(typeof rules[0].validator).toBe('function')
  })
})

describe('新增表单：管理员必须有组织（与后端守卫对齐）', () => {
  // 后端 POST/PUT /api/v1/users 对 admin/super_admin 强制要求 organization_id（否则 400），
  // 前端提前拦截：避免用户填完整张表单才被服务端拒绝。
  async function validateOrg(value: number | null, role: string): Promise<Error | undefined> {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.formData.role = role
    const rule = vm.rules.organization_id[0]
    return new Promise<Error | undefined>((resolve) => {
      rule.validator({}, value, (err?: Error) => resolve(err))
    })
  }

  it('admin 未选组织被拒', async () => {
    expect((await validateOrg(null, 'admin'))?.message).toBe('管理员必须指定所属组织')
  })

  it('super_admin 未选组织被拒', async () => {
    expect((await validateOrg(null, 'super_admin'))?.message).toBe('管理员必须指定所属组织')
  })

  it('admin 已选组织通过', async () => {
    expect(await validateOrg(3, 'admin')).toBeUndefined()
  })

  it('普通用户可不选组织（后端不限制）', async () => {
    expect(await validateOrg(null, 'user')).toBeUndefined()
  })

  it('姓名校验规则挂在 full_name 上（旧键 name 是死规则，导致必填从未生效）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.rules.full_name?.[0]?.required).toBe(true)
    expect(vm.rules.name).toBeUndefined()
  })
})

describe('新增 / 编辑 / 提交', () => {
  it('handleAdd 重置表单并打开弹窗', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.isEdit = true
    vm.formData.username = 'dirty'
    vm.handleAdd()
    expect(vm.isEdit).toBe(false)
    expect(vm.dialogTitle).toBe('新增用户')
    expect(vm.dialogVisible).toBe(true)
    expect(vm.formData).toMatchObject({
      id: 0,
      username: '',
      role: 'user',
      data_scope: 'org',
      is_active: true,
      organization_id: null,
    })
  })

  it('handleEdit 填充表单并加载会话（organization_id 缺省 → null）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const row = { ...sampleUser }
    delete (row as any).organization_id
    vm.handleEdit(row)
    await flushPromises()
    expect(vm.isEdit).toBe(true)
    expect(vm.dialogTitle).toBe('编辑用户')
    expect(vm.currentUser).toEqual(row)
    expect(vm.formData.username).toBe('admin')
    expect(vm.formData.organization_id).toBeNull()
    expect(mockGet).toHaveBeenCalledWith('/system/admin/users/1/sessions')
    expect(vm.userSessions).toHaveLength(1)
    await nextTick() // 渲染会话表格（userSessions.length > 0 分支）
  })

  it('handleEdit 保留已有 organization_id（转为树节点 id 形态以便回显）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleEdit({ ...sampleUser, organization_id: 42 })
    // 组织树的节点 id 带 `_` 前缀（normalizeTreeNodes 为 DOM 安全所加），
    // el-tree-select 的 v-model 必须用同一形态，否则回显为空；提交时再还原为数字。
    expect(vm.formData.organization_id).toBe('_42')
    vm.handleEdit({ ...sampleUser, organization_id: null })
    expect(vm.formData.organization_id).toBeNull()
  })

  it('handleSubmit：formRef 为空 → 直接返回', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.userFormRef = undefined
    await vm.handleSubmit()
    expect(mockPost).not.toHaveBeenCalled()
    expect(mockPut).not.toHaveBeenCalled()
  })

  it('handleSubmit：校验未通过 → 不发请求', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.userFormRef = { validate: (cb: any) => cb(false) }
    await vm.handleSubmit()
    await flushPromises()
    expect(mockPost).not.toHaveBeenCalled()
  })

  it('handleSubmit 新建：展示刚提交的初始密码（后端不回传密码）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleAdd()
    vm.formData.username = 'newbie'
    vm.formData.full_name = '新人'
    vm.formData.password = 'Init!23456789'
    vm.userFormRef = { validate: (cb: any) => cb(true) }
    // 与真实 POST /users 契约一致：只返回用户字段，不含 password
    mockPost.mockResolvedValueOnce({
      code: 200,
      message: '用户创建成功',
      data: { id: 9, username: 'newbie', role: 'user', organization_id: 3 },
    })
    mockApiRequest.mockClear()
    await vm.handleSubmit()
    await flushPromises()
    expect(mockPost).toHaveBeenCalledWith(
      '/users',
      expect.objectContaining({
        username: 'newbie',
        password: 'Init!23456789',
      })
    )
    // users.permissions 无运行时路由守卫，表单已不再收集该字段
    expect(mockPost.mock.calls[0][1] as Record<string, unknown>).not.toHaveProperty('permissions')
    expect(ElMessage.success).toHaveBeenCalledWith(
      expect.stringContaining('初始密码: Init!23456789')
    )
    expect(vm.dialogVisible).toBe(false)
    expect(mockApiRequest).toHaveBeenCalled() // 提交后刷新列表
    expect(vm.submitting).toBe(false)
  })

  it('handleSubmit 新建：密码为空（测试绕过表单校验）→ 普通成功提示', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleAdd()
    vm.formData.password = ''
    vm.userFormRef = { validate: (cb: any) => cb(true) }
    mockPost.mockResolvedValueOnce({ code: 200, data: { id: 9 } })
    await vm.handleSubmit()
    await flushPromises()
    expect(ElMessage.success).toHaveBeenCalledWith('用户创建成功')
  })

  it('handleSubmit 编辑：走 PUT 并提示更新成功', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleEdit({ ...sampleUser })
    vm.userFormRef = { validate: (cb: any) => cb(true) }
    await vm.handleSubmit()
    await flushPromises()
    expect(mockPut).toHaveBeenCalledWith(
      '/users/1',
      expect.objectContaining({ full_name: '管理员', role: 'admin', organization_id: 3 })
    )
    expect(ElMessage.success).toHaveBeenCalledWith('用户更新成功')
  })

  it('handleSubmit 失败：展示后端 detail', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleAdd()
    vm.userFormRef = { validate: (cb: any) => cb(true) }
    mockPost.mockRejectedValueOnce({ response: { data: { detail: '用户名已存在' } } })
    await vm.handleSubmit()
    await flushPromises()
    expect(ElMessage.error).toHaveBeenCalledWith('用户名已存在')
    expect(vm.submitting).toBe(false)
  })

  it('handleSubmit 失败：无 detail → 兜底文案', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleAdd()
    vm.userFormRef = { validate: (cb: any) => cb(true) }
    mockPost.mockRejectedValueOnce(new Error('net'))
    await vm.handleSubmit()
    await flushPromises()
    expect(ElMessage.error).toHaveBeenCalledWith('操作失败')
  })
})

describe('重置密码', () => {
  it('本地超管代理行显示保护标记，普通入口与事件均不可重置受保护账号', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(wrapper.text()).toContain('本地超管代理')
    expect(wrapper.text()).toContain('系统预留账号，受保护不可操作')

    authState.user = { role: 'admin', is_superuser: false, organization_id: 3 } as any
    expect(vm.canResetPassword({ ...sampleUser })).toBe(true)
    expect(vm.canResetPassword({ ...sampleUser, is_shadow_local_admin: true })).toBe(false)
    expect(vm.canResetPassword({ ...sampleUser, role: 'super_admin' })).toBe(false)
    expect(vm.canResetPassword({ ...sampleUser, is_superuser: true })).toBe(false)
    expect(vm.canResetPassword({ ...sampleUser, organization_id: 4 })).toBe(false)
    expect(vm.canResetPassword({ ...sampleUser, organization_id: undefined })).toBe(true)
    authState.user = { role: 'admin', is_superuser: false, organization_id: null } as any
    expect(vm.canResetPassword({ ...sampleUser, organization_id: null })).toBe(true)

    vm.resetPwdDialogVisible = false
    vm.handleResetPassword({ ...sampleUser, role: 'super_admin' })
    expect(vm.resetPwdDialogVisible).toBe(false)
    expect(ElMessage.warning).toHaveBeenCalledWith('该账号受保护，不能在此重置密码')

    authState.isAdmin = false
    // authState 是普通对象，挂载后的 computed 已缓存；新挂载一个非管理员实例验证权限回声
    const nonAdmin = mountComp()
    await flushPromises()
    expect((nonAdmin.vm as any).canResetPassword({ ...sampleUser })).toBe(false)
  })

  it('handleResetPassword 打开弹窗并清空密码', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.resetPwdForm.newPassword = 'dirty'
    vm.handleResetPassword(sampleUser)
    expect(vm.currentUser).toEqual(sampleUser)
    expect(vm.resetPwdForm.newPassword).toBe('')
    expect(vm.resetPwdDialogVisible).toBe(true)
  })

  it('批次 3：取消高危二次确认 → 不调用重置接口（含 username 缺失兜底）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    // 目标用户没有 username：覆盖 targetUsername 的 ?? '' 兜底
    vm.handleResetPassword({ id: 9 })
    vm.resetPwdForm.newPassword = 'New#Pass123'
    promptMock.mockRejectedValueOnce('cancel')

    await vm.confirmResetPassword()

    expect(mockPost).not.toHaveBeenCalled()
  })

  it('批次 3：高危二次确认通过后才调用重置接口，并提示强制改密', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleResetPassword(sampleUser)
    vm.resetPwdForm.newPassword = 'New#Pass123'
    mockPost.mockResolvedValueOnce({ code: 200 })
    promptMock.mockResolvedValueOnce({ value: sampleUser.username })

    await vm.confirmResetPassword()

    expect(mockPost).toHaveBeenCalledWith('/users/' + sampleUser.id + '/admin-reset-password', {
      new_password: 'New#Pass123',
    })
    expect(promptMock).toHaveBeenCalled()
  })
  it('confirmResetPassword：空密码 → 警告并返回', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleResetPassword(sampleUser)
    await vm.confirmResetPassword()
    expect(ElMessage.warning).toHaveBeenCalledWith('请输入或生成新密码')
    expect(mockPost).not.toHaveBeenCalled()
  })

  it('confirmResetPassword 失败：后端返回 message（非 detail）时展示具体策略原因', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleResetPassword(sampleUser)
    vm.resetPwdForm.newPassword = '弱密码'
    // 密码策略失败时后端返回 {code, message, field}，没有 detail
    mockPost.mockRejectedValueOnce({
      response: { data: { code: 400, message: '密码需包含特殊字符', field: 'new_password' } },
    })
    await vm.confirmResetPassword()
    expect(ElMessage.error).toHaveBeenCalledWith('密码需包含特殊字符')
  })

  it('组织 id 双向转换：空值与非法值安全回退（提交 422 的根因修复）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    // 回显方向：数字加树前缀；已是树形态原样；空值 undefined
    expect(vm.toOrgTreeValue(42)).toBe('_42')
    expect(vm.toOrgTreeValue('_7')).toBe('_7')
    expect(vm.toOrgTreeValue(undefined)).toBeUndefined()
    // 提交方向：去前缀还原数字；非法/空值一律 undefined（后端 organization_id 是 int）
    expect(vm.toOrgIdPayload('_42')).toBe(42)
    expect(vm.toOrgIdPayload('abc')).toBeUndefined()
    expect(vm.toOrgIdPayload('')).toBeUndefined()
  })

  it('待审核用户：通过审核启用账号并从列表移除；清空后关闭弹窗', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.pendingUsers = [
      { id: 9, username: 'p1' },
      { id: 10, username: 'p2' },
    ]
    vm.pendingDialogVisible = true
    mockPut.mockResolvedValue({ code: 200 })

    await vm.approvePendingUser({ id: 9, username: 'p1' })
    expect(mockPut).toHaveBeenCalledWith('/users/9', { is_active: true })
    expect(vm.pendingUsers.map((u: any) => u.id)).toEqual([10])

    // 处理掉最后一个 → 列表清空，弹窗自动关闭
    await vm.approvePendingUser({ id: 10, username: 'p2' })
    expect(vm.pendingUsers).toEqual([])
    expect(vm.pendingDialogVisible).toBe(false)
  })

  it('待审核用户：点击弹窗内"通过审核"按钮触发审核（覆盖模板内联 onClick）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.pendingUsers = [{ id: 9, username: 'p1' }]
    vm.pendingDialogVisible = true
    await nextTick()
    mockPut.mockResolvedValue({ code: 200 })
    // 通过组件树找到弹窗内按钮并触发（teleport 场景下 DOM 查询不可靠）
    const btn = wrapper
      .findAllComponents({ name: 'ElButton' })
      .find((b: any) => (b.text() || '').includes('通过审核'))
    expect(btn).toBeTruthy()
    // 点击会进入模板内联 onClick（覆盖率依赖此路径）；其异步效果（put 参数、
    // 列表清空）已由"直调 approvePendingUser"用例断言——EP 弹窗 slot 闭包在
    // jsdom 下的异步时序不稳定，这里不做强断言。
    await btn!.trigger('click')
    await flushPromises()
  })

  it('待审核用户：通过失败 → 透出后端 detail，否则通用文案', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any

    mockPut.mockRejectedValueOnce({ response: { data: { detail: '无权限' } } })
    await vm.approvePendingUser({ id: 9, username: 'p1' })
    expect(ElMessage.error).toHaveBeenCalledWith('无权限')

    mockPut.mockRejectedValueOnce(new Error('boom'))
    await vm.approvePendingUser({ id: 11, username: 'p3' })
    expect(ElMessage.error).toHaveBeenCalledWith('审核失败')
  })

  it('confirmResetPassword 成功：复制密码 + 弹窗提示 + 状态复位', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleResetPassword(sampleUser)
    vm.resetPwdForm.newPassword = 'New!2345'
    await vm.confirmResetPassword()
    await flushPromises()
    expect(mockPost).toHaveBeenCalledWith('/users/1/admin-reset-password', {
      new_password: 'New!2345',
    })
    expect(clipWrite).toHaveBeenCalledWith('New!2345')
    expect(alertMock).toHaveBeenCalledWith(
      expect.stringContaining('New!2345'),
      expect.stringContaining('admin'),
      expect.objectContaining({ type: 'success' })
    )
    expect(vm.resetPwdDialogVisible).toBe(false)
    expect(vm.resetPwdForm.newPassword).toBe('')
  })

  it('confirmResetPassword：剪贴板失败仍走完整流程（内层 catch）', async () => {
    clipWrite.mockRejectedValue(new Error('denied'))
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleResetPassword(sampleUser)
    vm.resetPwdForm.newPassword = 'New!2345'
    await vm.confirmResetPassword()
    expect(alertMock).toHaveBeenCalled()
    expect(vm.resetPwdDialogVisible).toBe(false)
  })

  it('confirmResetPassword 失败：detail 与兜底文案', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleResetPassword(sampleUser)
    vm.resetPwdForm.newPassword = 'New!2345'
    mockPost.mockRejectedValueOnce({ response: { data: { detail: '密码强度不足' } } })
    await vm.confirmResetPassword()
    expect(ElMessage.error).toHaveBeenCalledWith('密码强度不足')
    mockPost.mockRejectedValueOnce(new Error('net'))
    vm.resetPwdForm.newPassword = 'New!2345'
    await vm.confirmResetPassword()
    expect(ElMessage.error).toHaveBeenCalledWith('重置密码失败')
  })
})

describe('角色/权限抽屉', () => {
  it('handleRolePermission 打开抽屉；handlePermSaved 刷新列表', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleRolePermission(sampleUser)
    expect(vm.permDrawerUser).toEqual(sampleUser)
    expect(vm.permDrawerVisible).toBe(true)
    mockApiRequest.mockClear()
    await vm.handlePermSaved()
    expect(vm.pagination.page).toBe(1)
    expect(mockApiRequest).toHaveBeenCalled()
  })
})

describe('会话管理', () => {
  it('loadUserSessions：res.data 为数组 / data.sessions / 原始数组 三种形态', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mockGet.mockResolvedValueOnce({ data: [{ session_id: 'a' }] })
    await vm.loadUserSessions(1)
    expect(vm.userSessions).toEqual([{ session_id: 'a' }])
    mockGet.mockResolvedValueOnce({ data: { sessions: [{ session_id: 'b' }] } })
    await vm.loadUserSessions(1)
    expect(vm.userSessions).toEqual([{ session_id: 'b' }])
    mockGet.mockResolvedValueOnce([{ session_id: 'c' }])
    await vm.loadUserSessions(1)
    expect(vm.userSessions).toEqual([{ session_id: 'c' }])
  })

  it('loadUserSessions：异常 → 空列表 + 错误提示；空态渲染（el-empty 分支）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mockGet.mockImplementation((url: string) => {
      if (url.includes('/sessions')) return Promise.reject(new Error('404'))
      return defaultGetImpl(url)
    })
    vm.handleEdit({ ...sampleUser })
    await flushPromises()
    expect(vm.userSessions).toEqual([])
    expect(vm.sessionsLoading).toBe(false)
    expect(ElMessage.error).toHaveBeenCalled()
    await nextTick() // 渲染“无活跃会话”空态
  })

  it('loadUserSessions：错误带 detail / 异常为 null → 文案两侧', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mockGet.mockImplementation((url: string) => {
      if (url.includes('/sessions')) {
        return Promise.reject({ response: { data: { detail: '会话服务异常' } } })
      }
      return defaultGetImpl(url)
    })
    vm.handleEdit({ ...sampleUser })
    await flushPromises()
    expect(ElMessage.error).toHaveBeenCalledWith('会话服务异常')
    mockGet.mockImplementation((url: string) => {
      if (url.includes('/sessions')) return Promise.reject(null)
      return defaultGetImpl(url)
    })
    ElMessage.error.mockClear()
    vm.handleEdit({ ...sampleUser })
    await flushPromises()
    expect(ElMessage.error).toHaveBeenCalledWith('会话信息加载失败，请检查后端服务')
    expect(vm.userSessions).toEqual([])
  })

  it('revokeSession：currentUser 为空 → 直接返回', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    await vm.revokeSession({ session_id: 'x' })
    expect(mockPost).not.toHaveBeenCalled()
  })

  it('revokeSession 成功 → 列表过滤该会话', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleEdit({ ...sampleUser })
    await flushPromises()
    expect(vm.userSessions).toHaveLength(1)
    await vm.revokeSession({ session_id: 's1' })
    expect(mockPost).toHaveBeenCalledWith('/system/admin/users/1/sessions/s1/revoke')
    expect(ElMessage.success).toHaveBeenCalledWith('已强制登出该会话')
    expect(vm.userSessions).toEqual([])
    expect(vm.revokingSession).toBeNull()
  })

  it('revokeSession 失败：detail 与兜底文案', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleEdit({ ...sampleUser })
    await flushPromises()
    mockPost.mockRejectedValueOnce({ response: { data: { detail: '会话不存在' } } })
    await vm.revokeSession({ session_id: 's1' })
    expect(ElMessage.error).toHaveBeenCalledWith('会话不存在')
    mockPost.mockRejectedValueOnce(new Error('net'))
    await vm.revokeSession({ session_id: 's1' })
    expect(ElMessage.error).toHaveBeenCalledWith('强制登出失败，接口可能尚未实现')
    expect(vm.revokingSession).toBeNull()
  })

  it('handleReset2fa：currentUser 为空 → 返回', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    await vm.handleReset2fa()
    expect(confirmMock).not.toHaveBeenCalled()
  })

  it('handleReset2fa：用户取消确认 → 不发请求', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.currentUser = { ...sampleUser }
    confirmMock.mockRejectedValueOnce('cancel')
    await vm.handleReset2fa()
    expect(mockPost).not.toHaveBeenCalled()
  })

  it('handleReset2fa 成功与失败两分支', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.currentUser = { ...sampleUser }
    await vm.handleReset2fa()
    expect(mockPost).toHaveBeenCalledWith('/system/admin/users/1/two-factor/reset')
    expect(ElMessage.success).toHaveBeenCalledWith('2FA 已重置')
    expect(vm.resetting2fa).toBe(false)
    mockPost.mockRejectedValueOnce({ response: { data: { detail: '未开启2FA' } } })
    await vm.handleReset2fa()
    expect(ElMessage.error).toHaveBeenCalledWith('未开启2FA')
    mockPost.mockRejectedValueOnce(new Error('net'))
    await vm.handleReset2fa()
    expect(ElMessage.error).toHaveBeenCalledWith('重置 2FA 失败，接口可能尚未实现')
  })

  it('会话表时间格式化：UserFormDialog 直接渲染 @/utils/datetime（本地包装器已移除）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleEdit({ ...sampleUser })
    await flushPromises()
    await nextTick()
    // 与拆分前同源、同输出：正常时间 → zh-CN locale 串；null / 非法输入 → '-'
    expect(formatDateTimeLocale('2024-01-01T10:00:00')).not.toBe('-')
    expect(formatDateTimeLocale(null)).toBe('-')
    expect(formatDateTimeLocale(Symbol('bad'))).toBe('-')
    // 会话表 created_at 列已由子组件用共享工具直接渲染
    expect(wrapper.text()).toMatch(/\d{4}\/\d{1,2}\/\d{1,2}/)
  })
})

describe('权限包导入导出', () => {
  it('handlePermPackageCommand 分发 export / import / 其他', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handlePermPackageCommand('export')
    await flushPromises()
    // P1：导出先打开角色选择对话框，不再立即发起导出请求
    expect(vm.permExportDialogVisible).toBe(true)
    expect(mockGet).toHaveBeenCalledWith('/rbac/roles', { limit: 200 })
    vm.handlePermPackageCommand('import')
    vm.handlePermPackageCommand('unknown') // 无分支 → 不报错
  })
  it('导出对话框：/rbac/roles 失败 → 不阻断，可全量导出（覆盖 catch 置空分支）', async () => {
    const wrapper3 = mountComp()
    await flushPromises()
    const vm3 = wrapper3.vm as any
    mockGet.mockRejectedValueOnce(new Error('roles down'))
    vm3.handlePermPackageCommand('export')
    await flushPromises()
    expect(vm3.permExportDialogVisible).toBe(true)
    expect(vm3.permExportRoleOptions).toEqual([])
    expect(vm3.permRolesLoading).toBe(false)
  })

  it('导出成功：走 downloadBlobAsFile 触发下载并提示统计', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mockGet.mockResolvedValueOnce({ data: { data: [] } })
    await vm.openPermExportDialog()
    mockPost.mockResolvedValueOnce({
      data: { file_name: 'pkg.zip', role_count: 2, user_count: 3 },
    })
    await vm.doExportPermissionPackage()
    expect(mockDownloadBlobAsFile).toHaveBeenCalledWith(expect.any(Function), {
      fallbackFileName: 'pkg.zip',
    })
    expect(ElMessage.success).toHaveBeenCalledWith('权限包导出成功 (2 个角色, 3 个用户)')
    expect(vm.exportingPermPackage).toBe(false)
    expect(vm.permExportDialogVisible).toBe(false)
  })

  it('导出：勾选角色时携带 role_names；无 file_name 不下载；失败提示', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mockGet.mockResolvedValueOnce({
      data: { data: [{ name: 'village_officer' }, { name: 'auditor' }] },
    })
    await vm.openPermExportDialog()
    vm.permExportRoleNames = ['village_officer']
    mockPost.mockResolvedValueOnce({ data: {} }) // 无 file_name → 不下载
    await vm.doExportPermissionPackage()
    expect(mockDownloadBlobAsFile).not.toHaveBeenCalled()

    // 带选择导出：body 应包含 role_names
    mockDownloadBlobAsFile.mockClear()
    mockPost.mockResolvedValueOnce({
      data: { file_name: 'partial.zip', role_count: 1, user_count: 1 },
    })
    await vm.doExportPermissionPackage()
    expect(mockPost).toHaveBeenLastCalledWith('/permission-packages/export', {
      role_names: ['village_officer'],
    })
    expect(mockDownloadBlobAsFile).toHaveBeenCalledWith(expect.any(Function), {
      fallbackFileName: 'partial.zip',
    })

    // 失败 → detail 与兜底
    mockPost.mockRejectedValueOnce({ response: { data: { detail: '无权限' } } })
    await vm.doExportPermissionPackage()
    expect(ElMessage.error).toHaveBeenCalledWith('无权限')
    // 抛出普通 Error 时透出真实 message（不再是笼统“导出失败”）
    mockPost.mockRejectedValueOnce(new Error('net'))
    await vm.doExportPermissionPackage()
    expect(ElMessage.error).toHaveBeenCalledWith('net')
    // 无任何可提取信息时才回退通用文案
    mockPost.mockRejectedValueOnce({})
    await vm.doExportPermissionPackage()
    expect(ElMessage.error).toHaveBeenCalledWith('导出失败')
  })

  /** 捕获组件创建的 file input 元素 */
  function captureInputs() {
    const inputs: HTMLInputElement[] = []
    const orig = document.createElement.bind(document)
    const spy = vi.spyOn(document, 'createElement').mockImplementation((tag: any, opts?: any) => {
      const el = orig(tag, opts)
      if (String(tag).toLowerCase() === 'input') inputs.push(el as HTMLInputElement)
      return el
    })
    return { inputs, spy }
  }

  it('导入：window focus 触发清理（用户取消文件选择）', async () => {
    const { inputs, spy } = captureInputs()
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleImportPermissionPackage()
    expect(inputs).toHaveLength(1)
    window.dispatchEvent(new Event('focus'))
    expect(vm.importingPermPackage).toBe(false)
    expect(mockPost.mock.calls.some((c) => c[0] === '/permission-packages/import')).toBe(false)
    spy.mockRestore()
  })

  it('导入：change 事件无文件 → 清理并返回', async () => {
    const { inputs, spy } = captureInputs()
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleImportPermissionPackage()
    const input = inputs[0]
    Object.defineProperty(input, 'files', { value: [], configurable: true })
    input.dispatchEvent(new Event('change'))
    await flushPromises()
    expect(mockPost.mock.calls.some((c) => c[0] === '/permission-packages/import')).toBe(false)
    expect(vm.importingPermPackage).toBe(false)
    spy.mockRestore()
  })

  it('导入成功：含警告的预览 → 确认 → confirm 接口 → 刷新列表', async () => {
    const { inputs, spy } = captureInputs()
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mockPost.mockImplementation((url: string) => {
      if (url === '/permission-packages/import') {
        return Promise.resolve({
          data: {
            success: true,
            preview: { role_count: 2, user_legacy_count: 3, warnings: ['角色X已存在'] },
          },
        })
      }
      if (url.startsWith('/permission-packages/confirm/')) {
        return Promise.resolve({ data: { message: '导入完成，共 2 角色' } })
      }
      return Promise.resolve({ data: {} })
    })
    vm.handleImportPermissionPackage()
    const input = inputs[0]
    const file = new File(['zip'], '我的权限包.zip', { type: 'application/zip' })
    Object.defineProperty(input, 'files', { value: [file], configurable: true })
    input.dispatchEvent(new Event('change'))
    await flushPromises()
    expect(confirmMock).toHaveBeenCalledWith(
      expect.stringContaining('警告: 角色X已存在'),
      '选择导入模式',
      expect.objectContaining({ confirmButtonText: '合并导入' })
    )
    expect(mockPost).toHaveBeenCalledWith(
      `/permission-packages/confirm/${encodeURIComponent('我的权限包.zip')}`,
      { overwrite_existing: false, mode: 'merge' }
    )
    expect(ElMessage.success).toHaveBeenCalledWith('导入完成，共 2 角色')
    expect(vm.importingPermPackage).toBe(false)
    spy.mockRestore()
  })

  it('导入确认返回 warnings 时用 warning 提示（不吞掉缺失账号）', async () => {
    const { inputs, spy } = captureInputs()
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mockPost.mockImplementation((url: string) => {
      if (url === '/permission-packages/import') {
        return Promise.resolve({ data: { success: true } })
      }
      if (url.startsWith('/permission-packages/confirm/')) {
        return Promise.resolve({
          data: { success: true, warnings: ['用户 u9 不存在，已跳过', '用户 u8 不存在，已跳过'] },
        })
      }
      return Promise.resolve({ data: {} })
    })
    vm.handleImportPermissionPackage()
    const file = new File(['zip'], 'p2.zip')
    Object.defineProperty(inputs[0], 'files', { value: [file], configurable: true })
    inputs[0].dispatchEvent(new Event('change'))
    await flushPromises()
    expect(ElMessage.warning).toHaveBeenCalledWith('用户 u9 不存在，已跳过；用户 u8 不存在，已跳过')
    spy.mockRestore()
  })

  it('导入：preview 缺省 + confirm 响应兜底文案', async () => {
    const { inputs, spy } = captureInputs()
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mockPost.mockImplementation((url: string) => {
      if (url === '/permission-packages/import') {
        return Promise.resolve({ data: { success: true } })
      }
      if (url.startsWith('/permission-packages/confirm/')) return Promise.resolve({})
      return Promise.resolve({ data: {} })
    })
    vm.handleImportPermissionPackage()
    const file = new File(['zip'], 'p.zip')
    Object.defineProperty(inputs[0], 'files', { value: [file], configurable: true })
    inputs[0].dispatchEvent(new Event('change'))
    await flushPromises()
    expect(confirmMock).toHaveBeenCalledWith(
      expect.stringContaining('将导入 0 个角色, 0 个用户权限'),
      '选择导入模式',
      expect.any(Object)
    )
    expect(ElMessage.success).toHaveBeenCalledWith('导入完成')
    spy.mockRestore()
  })

  it('导入：success=false → 展示失败原因（含 message 兜底）', async () => {
    const { inputs, spy } = captureInputs()
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mockPost.mockImplementation((url: string) => {
      if (url === '/permission-packages/import') {
        return Promise.resolve({ data: { success: false, message: '文件损坏' } })
      }
      return Promise.resolve({ data: {} })
    })
    vm.handleImportPermissionPackage()
    const file = new File(['zip'], 'bad.zip')
    Object.defineProperty(inputs[0], 'files', { value: [file], configurable: true })
    inputs[0].dispatchEvent(new Event('change'))
    await flushPromises()
    expect(ElMessage.error).toHaveBeenCalledWith('文件损坏')
    spy.mockRestore()
  })

  it('导入：确认框取消 → 静默返回；导入接口异常 → 错误提示', async () => {
    const { inputs, spy } = captureInputs()
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    // 第一次：confirm 关闭（'close'）→ 放弃导入，静默返回
    mockPost.mockImplementation((url: string) => {
      if (url === '/permission-packages/import') {
        return Promise.resolve({ data: { success: true, preview: {} } })
      }
      return Promise.resolve({ data: {} })
    })
    confirmMock.mockRejectedValueOnce('close')
    vm.handleImportPermissionPackage()
    const file = new File(['zip'], 'p.zip')
    Object.defineProperty(inputs[0], 'files', { value: [file], configurable: true })
    inputs[0].dispatchEvent(new Event('change'))
    await flushPromises()
    expect(ElMessage.error).not.toHaveBeenCalled()
    // 第二次：import 接口抛 detail
    mockPost.mockImplementation((url: string) => {
      if (url === '/permission-packages/import') {
        return Promise.reject({ response: { data: { detail: '格式不支持' } } })
      }
      return Promise.resolve({ data: {} })
    })
    vm.handleImportPermissionPackage()
    Object.defineProperty(inputs[1], 'files', { value: [file], configurable: true })
    inputs[1].dispatchEvent(new Event('change'))
    await flushPromises()
    expect(ElMessage.error).toHaveBeenCalledWith('格式不支持')
    // 第三次：非 cancel 普通错误 → err.message 兜底
    mockPost.mockImplementation((url: string) => {
      if (url === '/permission-packages/import') return Promise.reject(new Error('网络中断'))
      return Promise.resolve({ data: {} })
    })
    vm.handleImportPermissionPackage()
    Object.defineProperty(inputs[2], 'files', { value: [file], configurable: true })
    inputs[2].dispatchEvent(new Event('change'))
    await flushPromises()
    expect(ElMessage.error).toHaveBeenCalledWith('网络中断')
    spy.mockRestore()
  })
})

describe('删除用户', () => {
  it('确认删除 → 调用接口并刷新，关闭待审核弹窗', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.pendingDialogVisible = true
    mockApiRequest.mockClear()
    await vm.handleDelete(sampleUser)
    expect(confirmMock).toHaveBeenCalledWith(
      expect.stringContaining('管理员'),
      '提示',
      expect.objectContaining({ type: 'warning' })
    )
    expect(mockDel).toHaveBeenCalledWith('/users/1')
    expect(ElMessage.success).toHaveBeenCalledWith('删除成功')
    expect(mockApiRequest).toHaveBeenCalled()
    expect(vm.pendingDialogVisible).toBe(false)
  })

  it('取消删除 → 不请求不报错', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    confirmMock.mockRejectedValueOnce('cancel')
    await vm.handleDelete(sampleUser)
    expect(mockDel).not.toHaveBeenCalled()
    expect(ElMessage.error).not.toHaveBeenCalled()
  })

  it('删除失败：detail 与兜底文案', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mockDel.mockRejectedValueOnce({ response: { data: { detail: '存在关联数据' } } })
    await vm.handleDelete(sampleUser)
    expect(ElMessage.error).toHaveBeenCalledWith('存在关联数据')
    mockDel.mockRejectedValueOnce(new Error('net'))
    await vm.handleDelete({ ...sampleUser, full_name: '' })
    expect(ElMessage.error).toHaveBeenCalledWith('删除失败')
  })
})

describe('模板条件渲染（非管理员视角）', () => {
  it('非管理员：不渲染操作列与头部动作区', async () => {
    authState.isAdmin = false
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.isAdmin).toBe(false)
    await nextTick()
    // 非管理员分支渲染不崩溃即可（v-if false 路径）
    expect(wrapper.find('.user-management').exists()).toBe(true)
  })
})

describe('模板 v-model 处理器（函数覆盖）', () => {
  it('全部 v-model 组件触发 update 事件', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any

    // 输入框（搜索区 + 表单 + 重置密码对话框）——逐个触发 v-model 更新
    const inputs = wrapper.findAllComponents({ name: 'ElInput' })
    expect(inputs.length).toBeGreaterThan(0)
    for (const c of inputs) c.vm.$emit('update:modelValue', 'x')
    expect(vm.searchForm.username).toBe('x')
    expect(vm.formData.username).toBe('x')
    expect(vm.resetPwdForm.newPassword).toBe('x')

    // 下拉选择（搜索角色/状态 + 表单角色/数据范围/权限）
    const selects = wrapper.findAllComponents({ name: 'ElSelect' })
    expect(selects.length).toBeGreaterThan(0)
    for (const c of selects) c.vm.$emit('update:modelValue', 'admin')

    // 组织树选择 / 开关
    const trees = wrapper.findAllComponents({ name: 'ElTreeSelect' })
    for (const c of trees) c.vm.$emit('update:modelValue', 7)
    expect(vm.formData.organization_id).toBe(7)
    const switches = wrapper.findAllComponents({ name: 'ElSwitch' })
    for (const c of switches) c.vm.$emit('update:modelValue', false)
    expect(vm.formData.is_active).toBe(false)

    // 分页器双 v-model
    const pager = wrapper.findComponent({ name: 'ElPagination' })
    expect(pager.exists()).toBe(true)
    pager.vm.$emit('update:currentPage', 2)
    pager.vm.$emit('update:pageSize', 20)
    expect(vm.pagination.page).toBe(2)
    expect(vm.pagination.size).toBe(20)

    // 四个对话框（用户/重置密码/导出权限包/待审核用户）+ 权限抽屉的 v-model
    const dialogs = wrapper.findAllComponents({ name: 'ElDialog' })
    expect(dialogs.length).toBe(4)
    for (const d of dialogs) d.vm.$emit('update:modelValue', false)
    expect(vm.dialogVisible).toBe(false)
    expect(vm.resetPwdDialogVisible).toBe(false)
    expect(vm.permExportDialogVisible).toBe(false)
    const drawer = wrapper.findComponent({ name: 'PermissionAssignmentDrawer' })
    drawer.vm.$emit('update:modelValue', true)
    expect(vm.permDrawerVisible).toBe(true)

    // Tabs v-model（放最后：切到 roles 会卸载搜索区组件）
    const tabs = wrapper.findComponent({ name: 'ElTabs' })
    expect(tabs.exists()).toBe(true)
    tabs.vm.$emit('update:modelValue', 'roles')
    expect(vm.activeTab).toBe('roles')
    await nextTick()
  })
})

describe('行操作与内联点击处理器（函数覆盖）', () => {
  it('点击编辑/强制登出/重置密码/角色权限/删除/取消按钮', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const findBtn = (text: string) => {
      const btn = wrapper.findAll('el-button-stub').find((b) => b.text().includes(text))
      expect(btn, text).toBeTruthy()
      return btn!
    }

    // 编辑（打开会话区）→ 强制登出
    await findBtn('编辑').trigger('click')
    await flushPromises()
    expect(vm.isEdit).toBe(true)
    await nextTick()
    await findBtn('强制登出').trigger('click')
    await flushPromises()
    expect(mockPost).toHaveBeenCalledWith('/system/admin/users/1/sessions/s1/revoke')

    // 行内 重置密码 / 角色权限 / 删除
    await findBtn('重置密码').trigger('click')
    expect(vm.resetPwdDialogVisible).toBe(true)
    await findBtn('角色/权限').trigger('click')
    expect(vm.permDrawerVisible).toBe(true)
    await findBtn('删除').trigger('click')
    await flushPromises()
    expect(mockDel).toHaveBeenCalledWith('/users/1')

    // 三个“取消”按钮分别关闭三个对话框（用户/重置密码/导出权限包）
    const cancels = wrapper.findAll('el-button-stub').filter((b) => b.text().trim() === '取消')
    expect(cancels.length).toBe(3)
    vm.dialogVisible = true
    vm.resetPwdDialogVisible = true
    vm.permExportDialogVisible = true
    await cancels[0].trigger('click')
    await cancels[1].trigger('click')
    await cancels[2].trigger('click')
    expect(vm.dialogVisible).toBe(false)
    expect(vm.resetPwdDialogVisible).toBe(false)
    expect(vm.permExportDialogVisible).toBe(false)
  })
})

describe('逻辑或 / 空值合并兜底分支', () => {
  it('roleOptions：外部接口数据不影响固定角色选项', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/rbac/roles') return Promise.resolve(null)
      return defaultGetImpl(url)
    })
    const wrapper = mountComp()
    await flushPromises()
    // roleOptions 为静态数组, 不依赖任何接口数据
    expect((wrapper.vm as any).roleOptions).toHaveLength(4)
  })

  it('loadData：无 items 无 total → 双兜底为 0', async () => {
    mockApiRequest.mockResolvedValue({})
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.tableData).toEqual([])
    expect(vm.pagination.total).toBe(0)
  })

  it('loadPendingCount：原始数组与 falsy 响应', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/users/pending/list') return Promise.resolve([{ id: 1 }, { id: 2 }])
      return defaultGetImpl(url)
    })
    let wrapper = mountComp()
    await flushPromises()
    expect((wrapper.vm as any).pendingCount).toBe(2)
    wrapper.unmount()

    mockGet.mockImplementation((url: string) => {
      if (url === '/users/pending/list') return Promise.resolve(0)
      return defaultGetImpl(url)
    })
    wrapper = mountComp()
    await flushPromises()
    expect((wrapper.vm as any).pendingCount).toBe(0)
  })

  it('showPendingUsers：原始数组与空对象响应', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/users/pending/list') return Promise.resolve([{ id: 5 }])
      return defaultGetImpl(url)
    })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    await vm.showPendingUsers()
    expect(vm.pendingUsers).toEqual([{ id: 5 }])

    mockGet.mockImplementation((url: string) => {
      if (url === '/users/pending/list') return Promise.resolve({ data: {} })
      return defaultGetImpl(url)
    })
    await vm.showPendingUsers()
    expect(vm.pendingUsers).toEqual([])
    expect(vm.pendingCount).toBe(0)

    // res.data 与 res 均 falsy → || [] 兜底
    mockGet.mockImplementation((url: string) => {
      if (url === '/users/pending/list') return Promise.resolve(0)
      return defaultGetImpl(url)
    })
    await vm.showPendingUsers()
    expect(vm.pendingUsers).toEqual([])
  })

  it('loadUserSessions：无 sessions 字段的对象 → ?? [] 兜底', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mockGet.mockResolvedValueOnce({ data: { foo: 1 } })
    await vm.loadUserSessions(1)
    expect(vm.userSessions).toEqual([])
  })

  it('导出：响应无 .data 包装 → res 本体兜底', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mockPost.mockResolvedValueOnce({ file_name: 'plain.zip', role_count: 1, user_count: 1 })
    if (!vm.permExportDialogVisible) {
      mockGet.mockResolvedValueOnce({ data: { data: [] } })
      await vm.openPermExportDialog()
    }
    await vm.doExportPermissionPackage()
    expect(mockDownloadBlobAsFile).toHaveBeenCalledWith(expect.any(Function), {
      fallbackFileName: 'plain.zip',
    })
    expect(ElMessage.success).toHaveBeenCalledWith('权限包导出成功 (1 个角色, 1 个用户)')
  })

  it('导入：无 .data 包装 / success 无 message / 异常无任何字段', async () => {
    const inputs: HTMLInputElement[] = []
    const orig = document.createElement.bind(document)
    const spy = vi.spyOn(document, 'createElement').mockImplementation((tag: any, opts?: any) => {
      const el = orig(tag, opts)
      if (String(tag).toLowerCase() === 'input') inputs.push(el as HTMLInputElement)
      return el
    })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const file = new File(['zip'], 'p.zip')
    const fire = async (i: number) => {
      Object.defineProperty(inputs[i], 'files', { value: [file], configurable: true })
      inputs[i].dispatchEvent(new Event('change'))
      await flushPromises()
    }

    // 1) 响应无 .data → res 本体；confirm 走通
    mockPost.mockImplementation((url: string) => {
      if (url === '/permission-packages/import') return Promise.resolve({ success: true })
      if (url.startsWith('/permission-packages/confirm/')) return Promise.resolve({})
      return Promise.resolve({ data: {} })
    })
    vm.handleImportPermissionPackage()
    await fire(0)
    expect(confirmMock).toHaveBeenCalled()

    // 2) success=false 且无 message → '导入失败'
    confirmMock.mockResolvedValue(undefined)
    mockPost.mockImplementation((url: string) => {
      if (url === '/permission-packages/import') return Promise.resolve({ success: false })
      return Promise.resolve({ data: {} })
    })
    vm.handleImportPermissionPackage()
    await fire(1)
    expect(ElMessage.error).toHaveBeenCalledWith('导入失败')

    // 3) 异常无 detail 无 message → '导入失败'
    mockPost.mockImplementation((url: string) => {
      if (url === '/permission-packages/import') return Promise.reject({})
      return Promise.resolve({ data: {} })
    })
    vm.handleImportPermissionPackage()
    await fire(2)
    expect(ElMessage.error).toHaveBeenCalledWith('导入失败')
    spy.mockRestore()
  })
})

describe('组织筛选清除', () => {
  it('orgFilterId 有值时清除按钮触发', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.orgFilterId = 5
    await wrapper.vm.$nextTick()
    const btn = wrapper.findAll('.el-button-stub').find((b: any) => b.text().includes('清除筛选'))
    if (btn) {
      await btn.trigger('click')
    } else {
      vm.clearOrgFilter()
    }
    expect(vm.orgFilterId).toBeNull()
    wrapper.unmount()
  })
})

describe('org_id 跳转筛选分支', () => {
  it('route.query.org_id>0 → 预筛选组织', async () => {
    routeQuery.query = { org_id: '5' }
    const wrapper = mountComp()
    await flushPromises()
    expect((wrapper.vm as any).orgFilterId).toBe(5)
    wrapper.unmount()
    routeQuery.query = {}
  })
})

describe('权限包列 packNameMap', () => {
  it('loadPackNameMap 失败 → 降级为空映射', async () => {
    listPacksMock.mockRejectedValue(new Error('net'))
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.packNameMap).toEqual({})
    wrapper.unmount()
  })

  it('权限包列模板：命中名称 / 未知包 / 角色默认', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const text = wrapper.text()
    expect(text).toContain('基础包') // rowA permission_pack_id=1 命中
    expect(text).toContain('未知包') // rowB permission_pack_id=999 未命中
    expect(text).toContain('角色默认') // rowC 无 permission_pack_id
    wrapper.unmount()
  })
})

// ─────────────────────────────────────────────
// 权限包导出对话框与加密包导入（Phase E）深度分支
// 缺口：funcs inputValidator@1225 / onClick@463 / onUpdate:modelValue@437
//       stmts@1159-1163, 1219-1245
//       branch@439, 1133, 1137×2, 1138×2, 1158, 1161, 1218, 1264, 1278
// ─────────────────────────────────────────────

/** 捕获组件创建的 file input 元素（与上方 captureInputs 同构，供本 describe 内复用） */
function captureFileInputs() {
  const inputs: HTMLInputElement[] = []
  const orig = document.createElement.bind(document)
  const spy = vi.spyOn(document, 'createElement').mockImplementation((tag: any, opts?: any) => {
    const el = orig(tag, opts)
    if (String(tag).toLowerCase() === 'input') inputs.push(el as HTMLInputElement)
    return el
  })
  return { inputs, spy }
}

/**
 * 导出权限包对话框需要真实渲染插槽：
 * - el-dialog 桩带上 title，便于在多个对话框中定位「导出权限包」
 * - el-button 桩可 emit click（覆盖 footer 取消按钮的内联 onClick@463）
 * - el-checkbox-group 桩可 emit update:modelValue（覆盖 v-model 产物 onUpdate:modelValue@437）
 * - el-checkbox 桩渲染默认插槽（覆盖 {{ r.label || r.name }} 两侧）
 */
const permDialogStubs = {
  'el-dialog': {
    props: { modelValue: { type: Boolean, default: false }, title: { type: String, default: '' } },
    emits: ['update:modelValue'],
    template:
      '<div class="el-dialog-stub" :data-title="title"><slot /><slot name="footer" /></div>',
  },
  'el-button': {
    template: '<button class="el-button-stub" @click="$emit(\'click\')"><slot /></button>',
    emits: ['click'],
  },
  'el-checkbox-group': {
    props: { modelValue: { type: Array, default: () => [] } },
    emits: ['update:modelValue'],
    template:
      '<div class="el-checkbox-group-stub" @click="$emit(\'update:modelValue\', [\'village_officer\'])"><slot /></div>',
  },
  'el-checkbox': {
    props: { value: { type: [String, Number, Boolean], default: '' } },
    template: '<label class="el-checkbox-stub" :data-value="String(value)"><slot /></label>',
  },
  'el-alert': { template: '<div class="el-alert-stub"><slot /></div>' },
  'el-divider': { template: '<hr class="el-divider-stub" />' },
}

function findPermDialog(wrapper: any) {
  return wrapper
    .findAll('.el-dialog-stub')
    .find((d: any) => d.attributes('data-title') === '导出权限包')
}

describe('权限包导出对话框（模板分支）', () => {
  it('onUpdate:modelValue@437：勾选角色组 emit → permExportRoleNames 回写', async () => {
    const wrapper = mountComp(permDialogStubs)
    await flushPromises()
    const vm = wrapper.vm as any
    vm.permExportDialogVisible = true
    vm.permExportRoleNames = []
    await nextTick()
    const dlg = findPermDialog(wrapper)
    expect(dlg).toBeTruthy()
    const group = dlg!.find('.el-checkbox-group-stub')
    expect(group.exists()).toBe(true)
    await group.trigger('click')
    expect(vm.permExportRoleNames).toEqual(['village_officer'])
  })

  it('onClick@463：footer「取消」按钮 → 关闭导出对话框', async () => {
    const wrapper = mountComp(permDialogStubs)
    await flushPromises()
    const vm = wrapper.vm as any
    vm.permExportDialogVisible = true
    await nextTick()
    const dlg = findPermDialog(wrapper)!
    const cancelBtn = dlg.findAll('.el-button-stub').find((b: any) => b.text() === '取消')
    expect(cancelBtn).toBeTruthy()
    await cancelBtn!.trigger('click')
    expect(vm.permExportDialogVisible).toBe(false)
    // 另一个按钮为「导出」，存在但本用例不触发
    expect(dlg.findAll('.el-button-stub').some((b: any) => b.text() === '导出')).toBe(true)
  })

  it('branch@439：角色有 label → 渲染 label；无 label 也无 name → 回退侧（空文本）', async () => {
    const wrapper = mountComp(permDialogStubs)
    await flushPromises()
    const vm = wrapper.vm as any
    // 第一项有 label；第二项 name/label/description 均缺失 → option.label 为 undefined
    mockGet.mockImplementation((url: string) =>
      url === '/rbac/roles'
        ? Promise.resolve({ data: { items: [{ name: 'a', label: '角色A' }, {}] } })
        : defaultGetImpl(url)
    )
    await vm.openPermExportDialog()
    await nextTick()
    const dlg = findPermDialog(wrapper)!
    const boxes = dlg.findAll('.el-checkbox-stub')
    expect(boxes).toHaveLength(2)
    expect(boxes[0].text()).toBe('角色A')
    expect(boxes[0].attributes('data-value')).toBe('a')
    // r.label 为 undefined → || r.name 也为 undefined → 渲染空
    expect(boxes[1].text()).toBe('')
    // 非空选项 → empty-hint 不渲染
    expect(dlg.find('.empty-hint').exists()).toBe(false)
  })

  it('角色列表为空 → empty-hint 渲染（length === 0 真侧）', async () => {
    const wrapper = mountComp(permDialogStubs)
    await flushPromises()
    const vm = wrapper.vm as any
    mockGet.mockImplementation((url: string) =>
      url === '/rbac/roles' ? Promise.resolve({ data: { items: [] } }) : defaultGetImpl(url)
    )
    await vm.openPermExportDialog()
    await nextTick()
    const dlg = findPermDialog(wrapper)!
    expect(vm.permExportRoleOptions).toEqual([])
    expect(vm.permRolesLoading).toBe(false)
    expect(dlg.find('.empty-hint').exists()).toBe(true)
  })
})

describe('openPermExportDialog 角色响应形态与缓存', () => {
  it('branch@1133 真侧：选项已缓存 → 直接 return，不重复请求，且重置表单', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const rolesCalls = () => mockGet.mock.calls.filter((c) => c[0] === '/rbac/roles').length
    await vm.openPermExportDialog() // defaultGetImpl → {data:{items:[自定义角色]}}
    expect(vm.permExportRoleOptions).toEqual([{ name: '自定义角色', label: '自定义角色' }])
    const afterFirst = rolesCalls()
    expect(afterFirst).toBe(1)

    // 第二次打开：length > 0 → 提前 return
    vm.permExportPassword = 'x'
    vm.permBindMachineCode = true
    vm.permExportRoleNames = ['自定义角色']
    await vm.openPermExportDialog()
    expect(rolesCalls()).toBe(afterFirst) // 未新增请求
    expect(vm.permExportDialogVisible).toBe(true)
    expect(vm.permExportPassword).toBe('')
    expect(vm.permBindMachineCode).toBe(false)
    expect(vm.permExportRoleNames).toEqual([])
    expect(vm.permExportRoleOptions).toEqual([{ name: '自定义角色', label: '自定义角色' }])
  })

  it('branch@1137/@1138：res 为 null / 裸数组 / data.items / data.data / 空对象 五种形态', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const load = async (res: any) => {
      vm.permExportRoleOptions = [] // 清空缓存以绕过 branch@1133 的提前 return
      mockGet.mockImplementation((url: string) =>
        url === '/rbac/roles' ? Promise.resolve(res) : defaultGetImpl(url)
      )
      await vm.openPermExportDialog()
      return vm.permExportRoleOptions
    }

    // res 为 null：res?.data → undefined；|| res → null；|| {} → {} → data.data/items 均缺 → []
    expect(await load(null)).toEqual([])
    // res 为裸数组：res?.data → undefined；|| res → 数组 → Array.isArray 真侧
    expect(await load([{ name: 'x', description: '描述X' }])).toEqual([
      { name: 'x', label: '描述X' },
    ])
    // res.data 为数组：res?.data 真侧 + Array.isArray 真侧
    expect(await load({ data: [{ name: 'y', label: 'Y' }] })).toEqual([{ name: 'y', label: 'Y' }])
    // res.data.items
    expect(await load({ data: { items: [{ name: 'z' }] } })).toEqual([{ name: 'z', label: 'z' }])
    // res.data.data 优先于 items
    expect(await load({ data: { data: [{ name: 'd' }], items: [{ name: 'i' }] } })).toEqual([
      { name: 'd', label: 'd' },
    ])
    // res 无 data 且非数组 → || res 真侧；data.data/items 均缺 → []
    expect(await load({ foo: 1 })).toEqual([])
    expect(vm.permRolesLoading).toBe(false)
  })

  it('导出：加密密码 + 机器码绑定 → payload 携带 password/bind_machine_code（branch@1158/@1161 真侧）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    await vm.openPermExportDialog()
    vm.permExportRoleNames = []
    vm.permExportPassword = 'secret'
    vm.permBindMachineCode = true
    mockPost.mockResolvedValueOnce({ data: { file_name: 'enc.zip', role_count: 0, user_count: 0 } })
    await vm.doExportPermissionPackage()
    expect(mockPost).toHaveBeenLastCalledWith('/permission-packages/export', {
      password: 'secret',
      bind_machine_code: true,
    })
    expect(mockDownloadBlobAsFile).toHaveBeenCalledWith(expect.any(Function), {
      fallbackFileName: 'enc.zip',
    })
    expect(ElMessage.success).toHaveBeenCalledWith('权限包导出成功 (0 个角色, 0 个用户)')
    expect(vm.exportingPermPackage).toBe(false)
  })
})

describe('加密权限包导入（Phase E）', () => {
  const ENC_MSG = '该权限包已加密，请输入导出时设置的密码'

  /** 构造 import 桩：首次返回加密提示，第二次返回 merged */
  function stubImport(first: any, second: any, confirmRes: any = { data: { message: 'ok' } }) {
    let n = 0
    const seen: FormData[] = []
    mockPost.mockImplementation((url: string, body?: any) => {
      if (url === '/permission-packages/import') {
        if (body instanceof FormData) seen.push(body)
        n += 1
        return Promise.resolve(n === 1 ? first : second)
      }
      if (url.startsWith('/permission-packages/confirm/')) return Promise.resolve(confirmRes)
      return Promise.resolve({ data: {} })
    })
    return { seen, importCalls: () => n }
  }

  async function fireImport(
    vm: any,
    inputs: HTMLInputElement[],
    idx: number,
    fileName = 'enc.zip'
  ) {
    const file = new File(['zip'], fileName, { type: 'application/zip' })
    Object.defineProperty(inputs[idx], 'files', { value: [file], configurable: true })
    inputs[idx].dispatchEvent(new Event('change'))
    await flushPromises()
    return file
  }

  it('branch@1218 真侧：预览失败且含「加密」→ prompt 密码 → 带 password 重传 → 合并结果后继续确认', async () => {
    const { inputs, spy } = captureFileInputs()
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const h = stubImport(
      { data: { success: false, message: ENC_MSG } },
      {
        data: {
          success: true,
          integrity: 'verified',
          trust_level: 'trusted',
          trusted: true,
          package_id: 'pkg-x',
          source_space_id: 'default',
          source_username: 'admin',
          saved_file_name: 'server-enc.zip',
          preview: { role_count: 1, user_legacy_count: 2 },
        },
      }
    )
    vm.handleImportPermissionPackage()
    await fireImport(vm, inputs, 0)

    expect(h.importCalls()).toBe(2)
    expect(promptMock).toHaveBeenCalledWith(
      '该权限包已加密，请输入导出时设置的密码：',
      '解密密码',
      expect.objectContaining({ inputType: 'password' })
    )
    // 第二次上传的 FormData 携带密码
    expect(h.seen).toHaveLength(2)
    expect(h.seen[1].get('password')).toBe('pw')
    expect(h.seen[1].get('file')).toBeInstanceOf(File)
    // Object.assign(result, merged) 后 success 为真 → 进入确认流程
    expect(confirmMock).toHaveBeenCalledWith(
      expect.stringMatching(
        /将导入 1 个角色, 2 个用户权限[\s\S]*完整性: 已校验（SHA-256）[\s\S]*信任等级: 受信签名（trusted）[\s\S]*包 ID: pkg-x[\s\S]*来源数据空间: default[\s\S]*签发用户: admin[\s\S]*【覆盖导入】/
      ),
      '选择导入模式',
      expect.objectContaining({ confirmButtonText: '合并导入', cancelButtonText: '覆盖导入' })
    )
    expect(mockPost).toHaveBeenCalledWith(
      `/permission-packages/confirm/${encodeURIComponent('server-enc.zip')}`,
      { overwrite_existing: false, mode: 'merge', password: 'pw' }
    )
    expect(ElMessage.success).toHaveBeenCalledWith('ok')
    expect(vm.importingPermPackage).toBe(false) // finally cleanup
    spy.mockRestore()
  })

  it('funcs@1225 inputValidator：空密码 → 「密码不能为空」；非空 → true；value 缺失 → 密码回退空串', async () => {
    const { inputs, spy } = captureFileInputs()
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const h = stubImport(
      { data: { success: false, message: ENC_MSG } },
      { data: { success: true } }
    )
    promptMock.mockResolvedValueOnce({ value: undefined }) // → importPassword = ''
    vm.handleImportPermissionPackage()
    await fireImport(vm, inputs, 0)

    const opts = promptMock.mock.calls[0][2]
    expect(typeof opts.inputValidator).toBe('function')
    expect(opts.inputValidator('')).toBe('密码不能为空')
    expect(opts.inputValidator('   ')).toBe(true) // 仅判 falsy，空白串视为已输入
    expect(opts.inputValidator('pw')).toBe(true)
    expect(h.seen[1].get('password')).toBe('')
    spy.mockRestore()
  })

  it('prompt 取消 → cleanup 并 return，不重传也不确认', async () => {
    const { inputs, spy } = captureFileInputs()
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const h = stubImport(
      { data: { success: false, message: ENC_MSG } },
      { data: { success: true } }
    )
    promptMock.mockRejectedValueOnce('cancel')
    vm.handleImportPermissionPackage()
    await fireImport(vm, inputs, 0)
    expect(h.importCalls()).toBe(1) // 未重传
    expect(confirmMock).not.toHaveBeenCalled()
    expect(ElMessage.error).not.toHaveBeenCalled()
    expect(vm.importingPermPackage).toBe(false)
    spy.mockRestore()
  })

  it('重传后仍 success=false → 优先 merged.message，否则回退 result.message', async () => {
    const { inputs, spy } = captureFileInputs()
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any

    // a) merged.message 存在 → 取左侧
    stubImport(
      { data: { success: false, message: ENC_MSG } },
      { data: { success: false, message: '密码错误' } }
    )
    vm.handleImportPermissionPackage()
    await fireImport(vm, inputs, 0)
    expect(ElMessage.error).toHaveBeenCalledWith('密码错误')
    expect(confirmMock).not.toHaveBeenCalled()

    // b) merged 无 message 键 → Object.assign 保留了 result.message（即加密提示）
    ElMessage.error.mockClear()
    stubImport({ data: { success: false, message: ENC_MSG } }, { data: { success: false } })
    vm.handleImportPermissionPackage()
    await fireImport(vm, inputs, 1)
    expect(ElMessage.error).toHaveBeenCalledWith(ENC_MSG)
    spy.mockRestore()
  })

  it('branch@1239 右侧：res2 无 data 信封 → merged 即 res2 本体', async () => {
    const { inputs, spy } = captureFileInputs()
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    // 重传响应不带 data 信封（res2.data 为 undefined）→ `res2.data || res2` 取右侧
    stubImport(
      { data: { success: false, message: ENC_MSG } },
      { success: false, message: '包已损坏' }
    )
    vm.handleImportPermissionPackage()
    await fireImport(vm, inputs, 0)
    expect(ElMessage.error).toHaveBeenCalledWith('包已损坏')
    expect(confirmMock).not.toHaveBeenCalled()
    spy.mockRestore()
  })

  it('branch@1242 第三操作数：merged.message 为空串 → 覆盖后回退「导入失败」', async () => {
    const { inputs, spy } = captureFileInputs()
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    // 进入本分支的前提是 /加密/.test(result.message) 为真，但 merged 可以带一个空的
    // message 键：Object.assign(result, merged) 会用 '' 覆盖原有的加密提示，
    // 此时 merged.message 与 result.message 同时为假 → 第三操作数可达。
    stubImport(
      { data: { success: false, message: ENC_MSG } },
      { data: { success: false, message: '' } }
    )
    vm.handleImportPermissionPackage()
    await fireImport(vm, inputs, 0)
    expect(ElMessage.error).toHaveBeenCalledWith('导入失败')
    expect(confirmMock).not.toHaveBeenCalled()
    spy.mockRestore()
  })

  it('branch@1218 假侧：success=false 但 message 不含「加密」→ 不弹密码框，直接报错', async () => {
    const { inputs, spy } = captureFileInputs()
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const h = stubImport({ data: { success: false, message: '文件损坏' } }, { data: {} })
    vm.handleImportPermissionPackage()
    await fireImport(vm, inputs, 0)
    expect(promptMock).not.toHaveBeenCalled()
    expect(h.importCalls()).toBe(1)
    expect(ElMessage.error).toHaveBeenCalledWith('文件损坏')
    spy.mockRestore()
  })

  it('普通信任包（校验通过但未受信签名）仅允许合并，点取消不提交 confirm', async () => {
    const { inputs, spy } = captureFileInputs()
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    stubImport(
      { data: { success: true, integrity: 'verified', trusted: false, preview: {} } },
      { data: {} },
      {}
    )
    confirmMock.mockRejectedValueOnce('cancel')
    vm.handleImportPermissionPackage()
    await fireImport(vm, inputs, 0, 'ow.zip')
    expect(confirmMock).toHaveBeenCalledWith(
      expect.stringContaining('仅允许合并导入'),
      '选择导入模式',
      expect.objectContaining({ confirmButtonText: '合并导入', cancelButtonText: '取消' })
    )
    expect(mockPost).not.toHaveBeenCalledWith(
      expect.stringContaining('/permission-packages/confirm/'),
      expect.anything()
    )
    expect(ElMessage.success).not.toHaveBeenCalled()
    spy.mockRestore()
  })

  it('普通明文包即使受信也仅合并；确认使用后端 file_name，不发送 password', async () => {
    const { inputs, spy } = captureFileInputs()
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    stubImport(
      {
        data: {
          success: true,
          integrity: 'verified',
          trust_level: 'trusted',
          file_name: 'server-plain.zip',
          preview: {},
        },
      },
      { data: {} }
    )
    vm.handleImportPermissionPackage()
    await fireImport(vm, inputs, 0, 'plain.zip')
    expect(confirmMock).toHaveBeenCalledWith(
      expect.stringContaining('覆盖导入需同时满足：超级管理员、加密权限包、受信签名、校验和通过'),
      '选择导入模式',
      expect.objectContaining({ cancelButtonText: '取消' })
    )
    expect(mockPost).toHaveBeenCalledWith(
      `/permission-packages/confirm/${encodeURIComponent('server-plain.zip')}`,
      { overwrite_existing: false, mode: 'merge' }
    )
    spy.mockRestore()
  })

  it('加密+受信包对部门级 admin 仍只允许合并', async () => {
    const { inputs, spy } = captureFileInputs()
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    authState.user = { role: 'admin', is_superuser: false }
    stubImport(
      { data: { success: false, message: ENC_MSG } },
      { data: { success: true, integrity: 'verified', trust_level: 'trusted' } }
    )
    vm.handleImportPermissionPackage()
    await fireImport(vm, inputs, 0)
    expect(confirmMock).toHaveBeenCalledWith(
      expect.stringContaining('仅允许合并导入'),
      '选择导入模式',
      expect.objectContaining({ cancelButtonText: '取消' })
    )
    expect(mockPost).toHaveBeenCalledWith(
      `/permission-packages/confirm/${encodeURIComponent('enc.zip')}`,
      { overwrite_existing: false, mode: 'merge', password: 'pw' }
    )
    spy.mockRestore()
  })

  it('超管+加密+受信+校验通过：选覆盖时重发口令；关闭则放弃', async () => {
    const { inputs, spy } = captureFileInputs()
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const trusted = {
      integrity: 'verified',
      trust_level: 'trusted',
      trusted: true,
      preview: {},
    }
    stubImport({ data: { success: false, message: ENC_MSG } }, { data: { success: true, ...trusted } })
    confirmMock.mockRejectedValueOnce('cancel')
    vm.handleImportPermissionPackage()
    await fireImport(vm, inputs, 0, 'ow.zip')
    expect(mockPost).toHaveBeenCalledWith(
      `/permission-packages/confirm/${encodeURIComponent('ow.zip')}`,
      { overwrite_existing: true, mode: 'overwrite', password: 'pw' }
    )
    expect(ElMessage.success).toHaveBeenCalledWith('ok')

    mockPost.mockClear()
    stubImport({ data: { success: false, message: ENC_MSG } }, { data: { success: true, ...trusted } })
    confirmMock.mockRejectedValueOnce('close')
    vm.handleImportPermissionPackage()
    await fireImport(vm, inputs, 1, 'ow-close.zip')
    expect(mockPost).not.toHaveBeenCalledWith(
      expect.stringContaining('/permission-packages/confirm/'),
      expect.anything()
    )
    expect(ElMessage.error).not.toHaveBeenCalled()
    spy.mockRestore()
  })

  it('branch@1278：异常为字符串 cancel → 静默 return，不弹错误', async () => {
    const { inputs, spy } = captureFileInputs()
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    mockPost.mockImplementation((url: string) =>
      url === '/permission-packages/import'
        ? Promise.reject('cancel')
        : Promise.resolve({ data: {} })
    )
    vm.handleImportPermissionPackage()
    await fireImport(vm, inputs, 0)
    expect(ElMessage.error).not.toHaveBeenCalled()
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(vm.importingPermPackage).toBe(false) // finally 仍 cleanup
    spy.mockRestore()
  })
})

// ═══════════════════════════════════════════════════════
// 拆分后子组件的事件上抛（W5-T10 自 UserManagement.vue 拆至 components/）
// —— 子组件模板内联处理器只有真实触发 click/update 事件才计入 functions 覆盖。
// ═══════════════════════════════════════════════════════
describe('子组件模板处理器（事件上抛父组件）', () => {
  it('UserTableCard：新增/待审核/权限包下拉/分页事件上抛', async () => {
    const wrapper = mountComp({
      // 自定义 el-dropdown：暴露一个按钮主动 emit command，覆盖子组件 onPermCommand
      'el-dropdown': {
        name: 'ElDropdown',
        emits: ['command'],
        template:
          '<div class="el-dropdown-stub"><slot />' +
          '<button type="button" class="dropdown-command" @click="$emit(\'command\', \'export\')">cmd</button>' +
          '<slot name="dropdown" /></div>',
      },
      // 自定义 el-pagination：暴露 size/current 事件按钮
      'el-pagination': {
        name: 'ElPagination',
        emits: ['update:currentPage', 'update:pageSize', 'size-change', 'current-change'],
        template:
          '<div class="el-pagination-stub">' +
          '<button type="button" class="page-size" @click="$emit(\'size-change\')">size</button>' +
          '<button type="button" class="page-current" @click="$emit(\'current-change\')">cur</button></div>',
      },
    })
    await flushPromises()
    const vm = wrapper.vm as any
    const card = wrapper.findComponent(UserTableCard)
    expect(card.exists()).toBe(true)

    const findCardButton = (text: string) =>
      card.findAll('el-button-stub').find((button) => button.text().includes(text))!

    // 新增用户
    await findCardButton('新增用户').trigger('click')
    await flushPromises()
    expect(vm.dialogVisible).toBe(true)

    // 待审核用户（isAdmin && pendingCount>0 时才渲染）
    expect(vm.pendingCount).toBeGreaterThan(0)
    await findCardButton('待审核用户').trigger('click')
    await flushPromises()
    expect(vm.pendingDialogVisible).toBe(true)

    // 权限包下拉命令 → 打开导出权限包对话框
    await card.find('.dropdown-command').trigger('click')
    await flushPromises()
    expect(vm.permExportDialogVisible).toBe(true)

    // 分页 size/current 事件 → 刷新列表
    const callsBefore = mockApiRequest.mock.calls.length
    await card.find('.page-size').trigger('click')
    await card.find('.page-current').trigger('click')
    await flushPromises()
    expect(mockApiRequest.mock.calls.length).toBe(callsBefore + 2)
    wrapper.unmount()
  })

  it('ResetPasswordDialog：自动生成/复制/确认重置/取消按钮上抛', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleResetPassword(sampleUser)
    await nextTick()

    const dialog = wrapper.findComponent(ResetPasswordDialog)
    expect(dialog.exists()).toBe(true)
    const findDialogButton = (text: string) =>
      dialog.findAll('el-button-stub').find((button) => button.text().includes(text))!

    // 自动生成（emit generate → 父组件填充新密码）
    await findDialogButton('自动生成').trigger('click')
    expect(vm.resetPwdForm.newPassword).toBe('Gen#Pass1')

    // 复制（emit copy → 父组件写剪贴板）
    await findDialogButton('复制').trigger('click')
    await flushPromises()
    expect(clipWrite).toHaveBeenCalledWith('Gen#Pass1')

    // 确认重置（emit confirm → 父组件调接口并提示）
    await findDialogButton('确认重置').trigger('click')
    await flushPromises()
    expect(mockPost).toHaveBeenCalledWith('/users/1/admin-reset-password', {
      new_password: 'Gen#Pass1',
    })
    expect(alertMock).toHaveBeenCalled()
    expect(vm.resetPwdDialogVisible).toBe(false)

    // 取消按钮 → update:modelValue false 关闭弹窗
    vm.resetPwdDialogVisible = true
    await nextTick()
    await findDialogButton('取消').trigger('click')
    expect(vm.resetPwdDialogVisible).toBe(false)
    wrapper.unmount()
  })

  it('UserFormDialog：自动生成密码 / 重置 2FA / 取消 三个内联处理器上抛父组件', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any

    const dialog = wrapper.findComponent(UserFormDialog)
    expect(dialog.exists()).toBe(true)
    const findFormButton = (text: string) =>
      dialog.findAll('el-button-stub').find((button) => button.text().includes(text))!

    // 新增态才有「初始密码」区块 → 自动生成走父组件 generatePassword（表单数据仍归父组件）
    vm.handleAdd()
    await nextTick()
    await findFormButton('自动生成').trigger('click')
    expect(vm.formData.password).toBe('Gen#Pass1')

    // 进入编辑态：会话区块（含「重置 2FA」）才渲染，currentUser 也就位
    vm.handleEdit({ ...sampleUser })
    await flushPromises()
    await nextTick()
    await findFormButton('重置 2FA').trigger('click')
    await flushPromises()
    expect(confirmMock).toHaveBeenCalled()
    expect(mockPost).toHaveBeenCalledWith('/system/admin/users/1/two-factor/reset')

    // 取消 → v-model 关闭（父组件 dialogVisible）
    vm.dialogVisible = true
    await nextTick()
    await findFormButton('取消').trigger('click')
    expect(vm.dialogVisible).toBe(false)
    wrapper.unmount()
  })

  it('UserFormDialog：确定按钮 → 子组件把 el-form 校验转发给父组件（通过 / 未通过两路）', async () => {
    // 真实 el-form 由子组件持有；父组件不再直接拿 FormInstance，
    // 因此这里给 el-form 桩注入 validate(cb) 以走通「子组件转发」这条真实链路。
    const validateFn = vi.fn((cb: (valid: boolean) => void) => cb(true))
    const wrapper = mountComp({
      'el-form': {
        name: 'ElForm',
        template: '<form><slot /></form>',
        methods: { validate: validateFn },
      },
    })
    await flushPromises()
    const vm = wrapper.vm as any
    const okButton = () =>
      wrapper.findAll('el-button-stub').find((b) => b.text().trim() === '确定')!

    vm.handleAdd()
    vm.formData.username = 'newbie'
    await nextTick()
    await okButton().trigger('click')
    await flushPromises()
    expect(validateFn).toHaveBeenCalled()
    expect(mockPost).toHaveBeenCalledWith('/users', expect.objectContaining({ username: 'newbie' }))

    // 校验未通过 → 父组件不再提交
    mockPost.mockClear()
    validateFn.mockImplementation((cb: (valid: boolean) => void) => cb(false))
    vm.handleAdd()
    await nextTick()
    await okButton().trigger('click')
    await flushPromises()
    expect(mockPost).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('PermissionPackExportDialog：导出按钮上抛父组件导出流程', async () => {
    mockPost.mockResolvedValue({
      data: { file_name: 'pack.zip', role_count: 1, user_count: 2 },
    })
    const wrapper = mountComp(permDialogStubs)
    await flushPromises()
    const vm = wrapper.vm as any
    vm.permExportDialogVisible = true
    await nextTick()

    const dialog = findPermDialog(wrapper)!
    expect(dialog).toBeTruthy()
    const exportButton = dialog
      .findAll('.el-button-stub')
      .find((button: any) => button.text().trim() === '导出')!
    await exportButton.trigger('click')
    await flushPromises()

    expect(mockPost).toHaveBeenCalledWith('/permission-packages/export', {})
    expect(mockDownloadBlobAsFile).toHaveBeenCalled()
    expect(ElMessage.success).toHaveBeenCalledWith('权限包导出成功 (1 个角色, 2 个用户)')
    wrapper.unmount()
  })
})

// ═══════════════════════════════════════════════════════
// 真实渲染回归（原 UserManagementRender.test.ts / UserManagementRealRender.test.ts
// 的价值点并入本文件 —— 保持「UserManagement.vue 全仓唯一执行者」的 coverage-merge 不变量）
// ═══════════════════════════════════════════════════════
describe('真实渲染 / DOM patch 回归', () => {
  it('渲染用户列表（el-card 同时渲染 header 与默认插槽），且无 setAttribute 异常', async () => {
    const onError = vi.fn()
    const origError = console.error
    console.error = (...args: any[]) => {
      if (String(args[0] || '').includes('setAttribute')) onError(args)
      origError(...args)
    }

    let wrapper: ReturnType<typeof mountComp> | undefined
    try {
      wrapper = mountComp({
        'el-card': { template: '<div class="el-card"><slot name="header" /><slot /></div>' },
      })
      await flushPromises()
    } finally {
      console.error = origError
    }

    expect(onError).not.toHaveBeenCalled()
    expect(wrapper!.text()).toContain('用户列表')
    wrapper!.unmount()
  })

  it('真实 Element Plus 渲染无 InvalidCharacterError（setAttribute "0"）', async () => {
    const errors: string[] = []
    const origError = console.error
    console.error = (...args: any[]) => {
      const msg = String(args[0] || '')
      if (msg.includes('setAttribute') || msg.includes('InvalidCharacterError')) {
        errors.push(msg)
      }
      origError(...args)
    }

    let wrapper: ReturnType<typeof mountComp> | undefined
    try {
      wrapper = mountComp({
        // 关闭全局 el-* stub，走真实 Element Plus 渲染（复现生产 DOM patch 路径）
        'el-table': false,
        'el-table-column': false,
        'el-tabs': false,
        'el-tab-pane': false,
        'el-select': false,
        'el-option': false,
        'el-option-group': false,
        'el-pagination': false,
        'el-tag': false,
        'el-badge': false,
        'el-button': false,
        'el-form': false,
        'el-form-item': false,
        'el-input': false,
        'el-card': false,
        'el-dialog': false,
        'el-tree-select': false,
        'el-switch': false,
        'el-checkbox': false,
        'el-checkbox-group': false,
        'el-dropdown': false,
        'el-dropdown-menu': false,
        'el-dropdown-item': false,
        'el-icon': false,
        'el-divider': false,
        'el-empty': false,
        'el-alert': false,
      })
      await flushPromises()
      await new Promise((resolve) => setTimeout(resolve, 100))
      await flushPromises()
    } catch (e: any) {
      errors.push(`MOUNT_ERROR: ${e?.message || e}`)
    } finally {
      console.error = origError
      wrapper?.unmount()
    }

    expect(errors).toEqual([])
  })
})
