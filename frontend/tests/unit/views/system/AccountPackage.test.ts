import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import ElementPlus, { ElAlert, ElButton, ElCheckbox, ElDialog, ElInput } from 'element-plus'

const { get, post, requestGet, downloadBlob, del, ElMessage } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  requestGet: vi.fn(),
  downloadBlob: vi.fn(),
  del: vi.fn(),
  ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
}))

const menuState = vi.hoisted(() => ({
  loaded: true,
  fetchError: false,
  flatEntries: [
    { key: 'projects', label: '项目管理', sectionLabel: '业务管理' },
    { key: 'dashboard', label: '工作台' },
  ],
}))

const authzCatalog = vi.hoisted(() => ({
  catalog_version: 'catalog-v1',
  modules: ['projects', 'villages'],
  presets: [
    {
      key: 'all_edit',
      label: '超级管理员',
      description: '可写页面可操作，只读页面只读',
      grants: { projects: 'edit', dashboard: 'view', 'system-console-org': 'edit' },
      edit_count: 2,
      view_count: 1,
      readonly_keys: ['dashboard'],
    },
    {
      key: 'business_edit',
      label: '业务员（推荐）',
      description: '业务页面',
      grants: { projects: 'edit', dashboard: 'view' },
      edit_count: 1,
      view_count: 1,
      readonly_keys: ['dashboard'],
    },
  ],
  pages: [
    {
      key: 'projects',
      label: '项目管理',
      section: 'business',
      section_label: '业务管理',
      kind: 'page',
      modules: ['projects'],
      can_edit: true,
      tabs: [],
    },
    {
      key: 'dashboard',
      label: '工作台',
      section: 'dashboard',
      section_label: '工作台',
      kind: 'page',
      modules: [],
      can_edit: false,
      tabs: [],
    },
    {
      key: 'system-console-org',
      label: '组织与权限',
      section: 'system',
      section_label: '系统管理',
      kind: 'console',
      modules: ['users-orgs', 'organizations'],
      can_edit: true,
      tabs: [
        { key: 'users-orgs', label: '用户与组织' },
        { key: 'organizations', label: '组织管理' },
      ],
    },
  ],
  sections: [
    {
      key: 'dashboard',
      label: '工作台',
      items: [
        {
          key: 'dashboard',
          label: '工作台',
          section: 'dashboard',
          section_label: '工作台',
          kind: 'page',
          modules: [],
          can_edit: false,
          tabs: [],
        },
      ],
    },
    {
      key: 'business',
      label: '业务管理',
      items: [
        {
          key: 'projects',
          label: '项目管理',
          section: 'business',
          section_label: '业务管理',
          kind: 'page',
          modules: ['projects'],
          can_edit: true,
          tabs: [],
        },
      ],
    },
    {
      key: 'system',
      label: '系统管理',
      items: [
        {
          key: 'system-console-org',
          label: '组织与权限',
          section: 'system',
          section_label: '系统管理',
          kind: 'console',
          modules: ['users-orgs', 'organizations'],
          can_edit: true,
          tabs: [
            { key: 'users-orgs', label: '用户与组织' },
            { key: 'organizations', label: '组织管理' },
          ],
        },
      ],
    },
  ],
}))

const canIssue = vi.hoisted(() => ({
  can_issue: true,
  enabled: true,
  signing_key_configured: true,
  is_superuser: true,
  reason: '',
  reason_code: null,
  signing_public_key: 'a'.repeat(64),
  signing_fingerprint: 'AAAA-BBBB-CCCC-DDDD-EEEE-FFFF-0000-1111',
  signing_key_source: 'runtime',
}))

const signingKeys = vi.hoisted(() => ({
  public_key: 'a'.repeat(64),
  fingerprint: 'AAAA-BBBB-CCCC-DDDD-EEEE-FFFF-0000-1111',
  source: 'runtime',
  ready: true,
  trusted_keys: [] as Array<{ public_key: string; fingerprint: string }>,
}))

vi.mock('@/stores/menu', () => ({
  useMenuStore: () => ({
    get loaded() {
      return menuState.loaded
    },
    flatEntries: menuState.flatEntries,
    fetchMenus: vi.fn(async () => {
      if (menuState.fetchError) throw new Error('menu fail')
    }),
  }),
}))

vi.mock('@/api/request', () => ({
  default: { get: requestGet, del },
  get,
  post,
  del,
  downloadBlob,
  parseContentDisposition: (_h: unknown, fallback: string) => fallback,
}))
vi.mock('element-plus', async () => {
  const actual = await vi.importActual<any>('element-plus')
  return { ...actual, ElMessage }
})

import AccountPackage from '@/views/system/AccountPackage.vue'

function defaultGet(url: string) {
  if (url === '/account-packages/authorization-catalog') return Promise.resolve(authzCatalog)
  if (url === '/account-packages/can-issue') return Promise.resolve({ ...canIssue })
  if (url === '/account-packages/signing-keys') {
    return Promise.resolve({ ...signingKeys, trusted_keys: [...signingKeys.trusted_keys] })
  }
  return Promise.resolve({ items: [] })
}

function mountComp() {
  return mount(AccountPackage, { global: { plugins: [ElementPlus], stubs: { teleport: true } } })
}

/**
 * DOM 断言用：setup.ts 全局把 el-* 桩成 true（不渲染插槽），导入预览位于 el-dialog 内，
 * 必须显式关闭相关桩才能看到真实预览内容。其余组件保持全局桩以维持测试隔离。
 */
function mountCompDom() {
  return mount(AccountPackage, {
    global: {
      components: { ElAlert, ElButton, ElCheckbox, ElDialog, ElInput },
      stubs: {
        teleport: true,
        'el-dialog': false,
        'el-alert': false,
        'el-button': false,
        'el-checkbox': false,
        'el-input': false,
      },
    },
  })
}

function readBlobText(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result))
    reader.onerror = () => reject(reader.error)
    reader.readAsText(blob)
  })
}

async function mountAndOpen() {
  const wrapper = mountComp()
  await flushPromises()
  const vm = wrapper.vm as any
  vm.openExportDialog()
  await flushPromises()
  return { wrapper, vm }
}

function fillExport(vm: any, overrides: Record<string, unknown> = {}) {
  Object.assign(vm.exportForm, {
    organization_code: '520100',
    organization_name: '市局',
    parent_code: '520000',
    target_machine_code: 'MC-API-123',
    package_password: 'passw0rd-pass',
    valid_days: 7,
    ...overrides,
  })
  vm.exportForm.accounts[0] = {
    username: 'alice',
    full_name: 'A',
    role: 'admin',
    data_scope: 'org',
    initial_password: 'InitPass123',
    allowed_menus: ['projects'],
  }
}

describe('AccountPackage.vue', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    get.mockImplementation(defaultGet)
  })

  it('挂载加载列表、回执、授权目录与签发状态', async () => {
    const wrapper = mountComp()
    await flushPromises()
    expect(get).toHaveBeenCalledWith('/account-packages', { limit: 100 })
    expect(get).toHaveBeenCalledWith('/account-packages/receipts')
    expect(get).toHaveBeenCalledWith('/account-packages/authorization-catalog')
    expect(get).toHaveBeenCalledWith('/account-packages/can-issue')
    expect(get).toHaveBeenCalledWith('/account-packages/signing-keys')
    const vm = wrapper.vm as any
    expect(vm.packages).toEqual([])
    expect(vm.authzCatalog.catalog_version).toBe('catalog-v1')
    expect(vm.issueStatus.can_issue).toBe(true)
    expect(vm.signingKeys.fingerprint).toBe('AAAA-BBBB-CCCC-DDDD-EEEE-FFFF-0000-1111')
  })

  it('展示本机签发密钥并支持信任/移除外部签发机', async () => {
    const trusted = {
      public_key: 'b'.repeat(64),
      fingerprint: 'BBBB-CCCC-DDDD-EEEE-FFFF-0000-1111-2222',
    }
    get.mockImplementation((url: string) => {
      if (url === '/account-packages/signing-keys') {
        return Promise.resolve({ ...signingKeys, trusted_keys: [trusted] })
      }
      return defaultGet(url)
    })
    post.mockResolvedValue({ fingerprint: 'CCCC-DDDD-EEEE-FFFF-0000-1111-2222-3333' })
    del.mockResolvedValue({ removed: true })
    const { ElMessageBox } = await import('element-plus')
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as any)

    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.signingKeys.trusted_keys[0].fingerprint).toBe(trusted.fingerprint)

    vm.trustKeyPublicKey = 'c'.repeat(64)
    await vm.trustSigningKey()
    expect(post).toHaveBeenCalledWith('/account-packages/signing-keys/trusted', {
      public_key: 'c'.repeat(64),
    })

    await vm.untrustSigningKey(trusted.fingerprint)
    expect(del).toHaveBeenCalledWith(
      `/account-packages/signing-keys/trusted/${encodeURIComponent(trusted.fingerprint)}`
    )
  })

  it('取消移除信任时不发删除请求', async () => {
    const { ElMessageBox } = await import('element-plus')
    vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue('cancel' as any)
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    await vm.untrustSigningKey('BBBB-CCCC-DDDD-EEEE')
    expect(del).not.toHaveBeenCalled()
  })

  it('移除信任失败时提示错误', async () => {
    const { ElMessageBox } = await import('element-plus')
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as any)
    del.mockRejectedValue({ response: { data: { detail: { message: '服务不可用' } } } })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    await vm.untrustSigningKey('BBBB-CCCC-DDDD-EEEE')
    expect(ElMessage.error).toHaveBeenCalledWith('服务不可用')
  })

  it('复制公钥/指纹并处理浏览器拒绝复制', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    await vm.copyText('abc', '公钥')
    expect(writeText).toHaveBeenCalledWith('abc')
    expect(ElMessage.success).toHaveBeenCalledWith('公钥已复制')
    writeText.mockRejectedValueOnce(new Error('denied'))
    await vm.copyText('abc', '指纹')
    expect(ElMessage.warning).toHaveBeenCalledWith('浏览器不允许自动复制，请手动选择文本')
    writeText.mockClear()
    await vm.copyText('', '空值')
    expect(writeText).not.toHaveBeenCalled()
  })

  it('拒绝非法公钥并处理添加信任失败', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.trustKeyPublicKey = 'short'
    await vm.trustSigningKey()
    expect(ElMessage.warning).toHaveBeenCalledWith('请粘贴 64 位十六进制的签发机公钥')
    expect(post).not.toHaveBeenCalled()
    vm.trustKeyPublicKey = 'c'.repeat(64)
    post.mockRejectedValueOnce({ response: { data: { detail: { message: '已存在' } } } })
    await vm.trustSigningKey()
    expect(ElMessage.error).toHaveBeenCalledWith('已存在')
  })

  it('首次来自未信任签发机时必须核对指纹确认', async () => {
    post.mockImplementation((url: string) => {
      if (url === '/account-packages/preview') {
        return Promise.resolve({
          package_id: 'p1',
          organization_code: '520100',
          organization_name: '市局',
          expires_at: '2030-01-01',
          accounts: [{ username: 'alice', full_name: 'A', role: 'user', data_scope: 'org' }],
          signer_public_key: 'd'.repeat(64),
          signer_fingerprint: 'DDDD-EEEE-FFFF-0000-1111-2222-3333-4444',
          signer_trusted: false,
          trust_required: true,
        })
      }
      if (url === '/account-packages/confirm') {
        return Promise.resolve({
          organization_code: '520100',
          users: [{ user_id: 1, username: 'alice', must_change_password: true }],
        })
      }
      return Promise.resolve({})
    })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.openImportDialog()
    vm.importFile = new File(['x'], 'p.apkg')
    vm.importPassword = 'passw0rd-pass'
    await vm.previewImport()
    await flushPromises()
    expect(vm.importPreview.trust_required).toBe(true)

    await vm.confirmImport()
    expect(ElMessage.warning).toHaveBeenCalledWith('请先通过独立渠道核对签发机指纹并勾选确认')
    expect(post).not.toHaveBeenCalledWith('/account-packages/confirm', expect.anything())

    vm.importTrustAcknowledged = true
    await vm.confirmImport()
    await flushPromises()
    const form = post.mock.calls.find(
      (call) => call[0] === '/account-packages/confirm'
    )?.[1] as FormData
    expect(form.get('confirmed_fingerprint')).toBe('DDDD-EEEE-FFFF-0000-1111-2222-3333-4444')
    expect(vm.importResult.users[0].username).toBe('alice')
  })

  it('按页面树推导授权并导出，不再提交权限码', async () => {
    post.mockResolvedValue({
      package_id: 'p1',
      file_name: 'p1.apkg',
      accounts: [{ username: 'alice', one_time_password: 'otp123' }],
    })
    const { vm } = await mountAndOpen()
    fillExport(vm)
    vm.selectGrant(vm.authzCatalog.pages[0], 'edit')
    await vm.exportPackage()
    await flushPromises()
    expect(post).toHaveBeenCalledWith(
      '/account-packages/export',
      expect.objectContaining({
        grants: { projects: 'edit' },
        accounts: [
          expect.objectContaining({
            username: 'alice',
            allowed_menus: ['projects'],
          }),
        ],
      })
    )
    const payload = post.mock.calls[0][1]
    expect(payload.accounts[0]).not.toHaveProperty('allowed_permissions')
    expect(vm.exportResult.accounts[0].one_time_password).toBe('otp123')
    expect(ElMessage.success).toHaveBeenCalled()
  })

  it('长期有效期提交 valid_days=0', async () => {
    post.mockResolvedValue({
      package_id: 'p-long',
      file_name: 'p-long.apkg',
      expires_at: null,
      accounts: [{ username: 'alice', one_time_password: 'otp123' }],
    })
    const { vm } = await mountAndOpen()
    fillExport(vm, { valid_days: 0 })
    vm.selectGrant(vm.authzCatalog.pages[0], 'edit')
    await vm.exportPackage()
    await flushPromises()
    expect(post.mock.calls[0][1].valid_days).toBe(0)
    expect(vm.exportResult.expires_at).toBeNull()
    expect(vm.validityOptions.some((o: any) => o.value === 0 && o.label === '长期有效')).toBe(true)
    expect(vm.formatExpiry(null)).toBe('长期有效')
  })

  it('未勾选授权时阻止导出', async () => {
    const { vm } = await mountAndOpen()
    fillExport(vm)
    await vm.exportPackage()
    expect(ElMessage.warning).toHaveBeenCalledWith('请至少勾选一个页面的授权级别')
    expect(post).not.toHaveBeenCalled()
  })

  it('不可签发时按钮禁用并展示原因', async () => {
    get.mockImplementation((url: string) => {
      if (url === '/account-packages/can-issue') {
        return Promise.resolve({
          ...canIssue,
          can_issue: false,
          reason: '未配置签名私钥',
          reason_code: 'AP_SIGNING_MISSING',
        })
      }
      return defaultGet(url)
    })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.issueStatus.can_issue).toBe(false)
    expect(vm.issueStatus.reason).toBe('未配置签名私钥')
    expect(vm.issueStatus.reason_code).toBe('AP_SIGNING_MISSING')
  })

  it('授权目录加载失败时给出错误且不阻断列表', async () => {
    get.mockImplementation((url: string) => {
      if (url.startsWith('/account-packages/authorization')) {
        return Promise.reject({ response: { data: { detail: { message: '目录不可用' } } } })
      }
      return defaultGet(url)
    })
    const wrapper = mountComp()
    await flushPromises()
    expect(ElMessage.error).toHaveBeenCalled()
    expect((wrapper.vm as any).authzCatalog).toBeNull()
    expect((wrapper.vm as any).packages).toEqual([])
  })

  it('导入预览展示授权摘要，确认后展示用户', async () => {
    post.mockImplementation((url: string) => {
      if (url === '/account-packages/preview') {
        return Promise.resolve({
          package_id: 'p1',
          organization_code: '520100',
          organization_name: '市局',
          expires_at: '2030-01-01',
          accounts: [{ username: 'alice', full_name: 'A', role: 'user', data_scope: 'org' }],
          authorization: {
            page_count: 2,
            edit_page_count: 1,
            view_page_count: 1,
            module_count: 2,
            digest: 'a'.repeat(64),
          },
        })
      }
      if (url === '/account-packages/confirm') {
        return Promise.resolve({
          organization_code: '520100',
          users: [{ user_id: 1, username: 'alice', must_change_password: true }],
        })
      }
      return Promise.resolve({})
    })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.openImportDialog()
    vm.importFile = new File(['x'], 'p.apkg')
    vm.importPassword = 'passw0rd-pass'
    await vm.previewImport()
    await flushPromises()
    expect(vm.importPreview.package_id).toBe('p1')
    expect(vm.importPreview.authorization).toEqual(
      expect.objectContaining({
        page_count: 2,
        edit_page_count: 1,
        view_page_count: 1,
        module_count: 2,
      })
    )
    await vm.confirmImport()
    await flushPromises()
    expect(vm.importResult.users[0].username).toBe('alice')
  })

  it('撤销走二次确认并刷新', async () => {
    const { ElMessageBox } = await import('element-plus')
    vi.spyOn(ElMessageBox, 'prompt').mockResolvedValue({ value: '过期' } as any)
    post.mockResolvedValue({})
    const wrapper = mountComp()
    await flushPromises()
    await (wrapper.vm as any).revokePackage({ package_id: 'p1', state: 'active' })
    expect(post).toHaveBeenCalledWith('/account-packages/p1/revoke', { reason: '过期' })
  })
})

describe('AccountPackage extra', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    get.mockImplementation(defaultGet)
  })

  it('列表状态与错误映射全分支', async () => {
    get.mockImplementation((url: string) => {
      if (url === '/account-packages') {
        return Promise.resolve({
          items: [
            { package_id: 'a', state: 'active' },
            { package_id: 'b', state: 'revoked' },
            { package_id: 'c' },
          ],
        })
      }
      if (url === '/account-packages/receipts') {
        return Promise.resolve({ items: [{ package_id: 'r' }] })
      }
      if (url === '/account-packages/authorization-catalog') {
        return Promise.resolve(authzCatalog)
      }
      if (url === '/account-packages/can-issue') {
        return Promise.resolve({ ...canIssue })
      }
      return Promise.reject({ response: { data: { detail: { message: '对象错误' } } } })
    })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.stateLabel('active')).toBe('有效')
    expect(vm.stateLabel('revoked')).toBe('已撤销')
    expect(vm.stateLabel(undefined)).toBe('未知')
    vm.openImportDialog()
    vm.importFile = null
    vm.importPassword = 'p'
    await vm.previewImport()
    expect(ElMessage.warning).toHaveBeenCalled()
    await vm.confirmImport()
    expect(ElMessage.warning).toHaveBeenCalled()
    vm.importFile = new File(['x'], 'x.apkg')
    vm.importPassword = 'p'
    vm.importPreview = { package_id: 'p' }
    post.mockRejectedValue({ response: { data: { detail: { message: '预览对象错误' } } } })
    await vm.previewImport()
    expect(ElMessage.error).toHaveBeenCalled()
    post.mockRejectedValue({ response: { data: { detail: '字符串错误' } } })
    vm.importPreview = { package_id: 'p' } as any
    await vm.confirmImport()
    expect(ElMessage.error).toHaveBeenCalled()
  })

  it('列表/回执加载异常进入错误提示', async () => {
    get.mockRejectedValue({ response: { data: { detail: { message: '网络错误' } } } })
    const wrapper = mountComp()
    await flushPromises()
    expect(ElMessage.error).toHaveBeenCalled()
    expect((wrapper.vm as any).loading).toBe(false)
  })

  it('非数组列表、空授权与无 raw 文件分支', async () => {
    get.mockImplementation((url: string) => {
      if (url === '/account-packages/authorization-catalog') return Promise.resolve(authzCatalog)
      if (url === '/account-packages/can-issue') return Promise.resolve({ ...canIssue })
      return Promise.resolve({ items: null })
    })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.packages).toEqual([])
    expect(vm.receipts).toEqual([])
    vm.openExportDialog()
    fillExport(vm)
    await vm.exportPackage()
    expect(ElMessage.warning).toHaveBeenCalled()
    vm.onImportFileChange({} as any)
    expect(vm.importFile).toBeNull()
    const dialogs = wrapper.findAllComponents({ name: 'ElDialog' })
    dialogs.forEach((d: any) => d.vm.$emit('update:modelValue', false))
  })

  it('导出校验与异常分支', async () => {
    const { vm } = await mountAndOpen()
    await vm.exportPackage()
    expect(ElMessage.warning).toHaveBeenCalled()
    fillExport(vm)
    post.mockRejectedValue({ response: { data: { detail: { message: '导出失败' } } } })
    vm.selectGrant(vm.authzCatalog.pages[0], 'view')
    await vm.exportPackage()
    expect(ElMessage.error).toHaveBeenCalled()
    vm.selectGrant(vm.authzCatalog.pages[0], '')
    expect(vm.buildGrants()).toEqual({})
    vm.addAccount()
    expect(vm.exportForm.accounts).toHaveLength(2)
    expect(vm.exportForm.accounts[1].role).toBe('user')
    vm.removeAccount(1)
    expect(vm.exportForm.accounts).toHaveLength(1)
    vm.removeAccount(0)
    expect(vm.exportForm.accounts).toHaveLength(1)
    vm.closeOtpDialog()
  })

  it('下载成功/失败、撤销取消与失败、文件事件', async () => {
    requestGet.mockResolvedValueOnce({ data: new Blob(['x']), headers: {} })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    await vm.downloadPackage({ package_id: 'p1' })
    expect(downloadBlob).toHaveBeenCalled()
    requestGet.mockRejectedValueOnce({ response: { data: { detail: { message: '下载失败' } } } })
    await vm.downloadPackage({ package_id: 'p1' })
    expect(ElMessage.error).toHaveBeenCalled()
    const { ElMessageBox } = await import('element-plus')
    vi.spyOn(ElMessageBox, 'prompt').mockRejectedValueOnce('cancel')
    await vm.revokePackage({ package_id: 'p1' })
    vi.spyOn(ElMessageBox, 'prompt').mockResolvedValueOnce({ value: '' } as any)
    post.mockRejectedValueOnce({ response: { data: { detail: '撤销失败' } } })
    await vm.revokePackage({ package_id: 'p1' })
    const raw = new File(['x'], 'x.apkg')
    vm.onImportFileChange({ raw } as any)
    expect(vm.importFile).toBe(raw)
    vm.onImportFileRemove()
    expect(vm.importFile).toBeNull()
    vm.openImportDialog()
    expect(vm.importPassword).toBe('')
  })

  it('菜单选项与菜单加载失败分支', async () => {
    menuState.loaded = true
    const w = mountComp()
    await flushPromises()
    expect((w.vm as any).menuOptions).toEqual([
      { key: 'projects', label: '项目管理', group: '业务管理' },
      { key: 'dashboard', label: '工作台', group: '菜单' },
    ])
    w.unmount()
    menuState.loaded = false
    menuState.fetchError = false
    const w2 = mountComp()
    await flushPromises()
    expect((w2.vm as any).menuOptions).toEqual([
      { key: 'projects', label: '项目管理', group: '业务管理' },
      { key: 'dashboard', label: '工作台', group: '菜单' },
    ])
    w2.unmount()
    menuState.loaded = false
    menuState.fetchError = true
    const w3 = mountComp()
    await flushPromises()
    w3.unmount()
    menuState.loaded = true
    menuState.fetchError = false
  })

  it('页面树把无写模块页面限制为只读', async () => {
    const { vm } = await mountAndOpen()
    const dashboard = vm.authzCatalog.pages.find((page: any) => page.key === 'dashboard')
    expect(vm.canEditPage(dashboard)).toBe(false)
    expect(vm.canEditPage(vm.authzCatalog.pages[0])).toBe(true)
    expect(vm.authzCatalog.sections.map((section: any) => section.key)).toEqual([
      'dashboard',
      'business',
      'system',
    ])
  })

  it('树节点辅助函数与凭证清单下载覆盖模板分支', async () => {
    const { vm } = await mountAndOpen()
    const page = vm.authzCatalog.pages[0]
    const group = { key: 'business', label: '业务管理', kind: 'group', children: [page] }
    expect(vm.groupChildren(group)).toEqual([page])
    expect(vm.groupChildren(page)).toEqual([])
    expect(vm.pageItem(page)).toBe(page)
    expect(vm.grantValue(page)).toBe('')
    vm.selectGrant(page, 'edit')
    expect(vm.grantValue(page)).toBe('edit')
    expect(vm.buildGrants()).toEqual({ projects: 'edit' })

    vm.exportResult = {
      package_id: 'p1',
      organization_code: '520100',
      organization_name: '市局',
      expires_at: '2030-01-01',
      accounts: [
        {
          username: 'alice',
          one_time_password: 'otp123',
          role: 'user',
          data_scope: 'org',
        },
      ],
    }
    vm.downloadCredentialSheet()
    expect(downloadBlob).toHaveBeenCalledTimes(1)
    const [blob, filename] = downloadBlob.mock.calls[0]
    expect(blob).toBeInstanceOf(Blob)
    expect(filename).toBe('account-package-p1-credentials.csv')
    vm.resetGrantSelections()
    vm.resetGrantSelections()
    vm.exportResult = {
      package_id: 'p2',
      accounts: [
        {
          username: 'bob',
          one_time_password: 'otp456',
          generated_password: false,
        },
      ],
    }
    vm.downloadCredentialSheet()
    expect(downloadBlob).toHaveBeenCalledTimes(2)
    vm.exportResult = null
    vm.downloadCredentialSheet()
    expect(downloadBlob).toHaveBeenCalledTimes(2)
  })

  it('导入预览可返回上一步：清空预览与指纹确认，保留文件/口令且不关闭弹窗', async () => {
    post.mockResolvedValue({
      package_id: 'p1',
      organization_code: '520100',
      organization_name: '市局',
      expires_at: '2030-01-01',
      accounts: [],
    })
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.openImportDialog()
    vm.importFile = new File(['x'], 'p.apkg')
    vm.importPassword = 'passw0rd-pass'
    await vm.previewImport()
    await flushPromises()
    expect(vm.importPreview.package_id).toBe('p1')
    vm.importTrustAcknowledged = true

    vm.backToImportUpload()
    expect(vm.importPreview).toBeNull()
    expect(vm.importTrustAcknowledged).toBe(false)
    expect(vm.importFile).not.toBeNull()
    expect(vm.importPassword).toBe('passw0rd-pass')
    expect(vm.importVisible).toBe(true)
  })

  it('返回上一步后，迟到的导入预览响应被丢弃', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.openImportDialog()
    vm.importFile = new File(['x'], 'p.apkg')
    vm.importPassword = 'passw0rd-pass'
    let resolvePreview: (v: unknown) => void = () => {}
    post.mockReturnValueOnce(
      new Promise((resolve) => {
        resolvePreview = resolve
      })
    )
    const pending = vm.previewImport()
    expect(vm.previewing).toBe(true)
    vm.backToImportUpload()
    expect(vm.importPreview).toBeNull()
    expect(vm.previewing).toBe(false)
    resolvePreview({ package_id: 'late', organization_code: '520100' })
    await pending
    await flushPromises()
    expect(vm.importPreview).toBeNull()
  })

  it('返回上一步后，迟到的预览失败也不再提示', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.openImportDialog()
    vm.importFile = new File(['x'], 'p.apkg')
    vm.importPassword = 'passw0rd-pass'
    let rejectPreview: (e: unknown) => void = () => {}
    post.mockReturnValueOnce(
      new Promise((_resolve, reject) => {
        rejectPreview = reject
      })
    )
    const pending = vm.previewImport()
    vm.backToImportUpload()
    rejectPreview({ response: { data: { detail: { message: 'late-error' } } } })
    await pending
    await flushPromises()
    expect(vm.importPreview).toBeNull()
    expect(ElMessage.error).not.toHaveBeenCalledWith('late-error')
  })

  it('确认导入进行中禁止返回上一步', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.openImportDialog()
    vm.importPreview = { package_id: 'p1' } as any
    vm.confirming = true
    vm.backToImportUpload()
    expect(vm.importPreview).not.toBeNull()
  })
})

describe('快速授权预设', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    get.mockImplementation(defaultGet)
  })

  it('一键套用预设：可写页为 edit，只读页固定为 view 并给出提示', async () => {
    const { vm } = await mountAndOpen()
    const preset = vm.authzCatalog.presets[0]
    vm.applyPreset(preset)
    await flushPromises()
    expect(vm.grantSelections.projects).toBe('edit')
    expect(vm.grantSelections.dashboard).toBe('view')
    expect(vm.grantSelections['system-console-org']).toBe('edit')
    expect(vm.readonlyPageCount).toBe(1)
    expect(vm.readonlyPageLabels).toContain('工作台')
  })

  it('授权目录缺 pages 或为空时只读统计安全降级', async () => {
    const { vm } = await mountAndOpen()
    vm.authzCatalog = { ...vm.authzCatalog, pages: undefined }
    await flushPromises()
    expect(vm.readonlyPageCount).toBe(0)
    expect(vm.readonlyPageLabels).toBe('')

    vm.authzCatalog = null
    await flushPromises()
    expect(vm.readonlyPageCount).toBe(0)
    expect(vm.readonlyPageLabels).toBe('')
  })

  it('套用“超级管理员”预设后清空，不残留选择', async () => {
    const { vm } = await mountAndOpen()
    vm.applyPreset(vm.authzCatalog.presets[0])
    await flushPromises()
    expect(vm.grantSelections.projects).toBe('edit')
    expect(vm.appliedPresetLabel).toBe('超级管理员')
    vm.resetGrantSelections()
    await flushPromises()
    expect(vm.selectedGrantCount).toBe(0)
    expect(vm.appliedPresetLabel).toBe('')
  })

  it('下载签发单只含包标识与指纹，不含口令，并覆盖无结果分支', async () => {
    const { vm } = await mountAndOpen()
    vm.downloadSigningSheet()
    expect(downloadBlob).not.toHaveBeenCalled()

    vm.exportResult = {
      package_id: 'p1',
      signer_fingerprint: 'AAAA-BBBB-CCCC-DDDD',
      expires_at: '2030-01-01',
      accounts: [{ username: 'alice', one_time_password: 'OTPSECRET' }],
    }
    vm.downloadSigningSheet()
    expect(downloadBlob).toHaveBeenCalledTimes(1)
    const [blob, filename] = downloadBlob.mock.calls[0]
    expect(blob).toBeInstanceOf(Blob)
    expect(filename).toBe('account-package-p1-signing-sheet.txt')
    const text = await readBlobText(blob as Blob)
    expect(text).toContain('包 ID：p1')
    expect(text).toContain('签发机指纹：AAAA-BBBB-CCCC-DDDD')
    expect(text).toContain('- alice')
    expect(text).not.toContain('OTPSECRET')

    vm.exportResult = { package_id: 'p2', accounts: [{ username: 'bob' }] }
    vm.downloadSigningSheet()
    expect(downloadBlob).toHaveBeenCalledTimes(2)
    expect(downloadBlob.mock.calls[1][1]).toBe('account-package-p2-signing-sheet.txt')
    expect(await readBlobText(downloadBlob.mock.calls[1][0] as Blob)).toContain(
      '签发机指纹：\r\n'
    )

    vm.exportResult = null
    vm.downloadSigningSheet()
    expect(downloadBlob).toHaveBeenCalledTimes(2)
  })

  it('未信任签发机可核对公钥并由超级管理员登记信任', async () => {
    const publicKey = 'e'.repeat(64)
    const fingerprint = 'EEEE-FFFF-0000-1111-2222-3333-4444-5555'
    post.mockImplementation((url: string) => {
      if (url === '/account-packages/preview') {
        return Promise.resolve({
          package_id: 'p1',
          organization_code: '520100',
          organization_name: '市局',
          expires_at: '2030-01-01',
          accounts: [],
          organization_exists: true,
          signer_public_key: publicKey,
          signer_fingerprint: fingerprint,
          signer_trusted: false,
          trust_required: true,
        })
      }
      return Promise.resolve({})
    })
    const wrapper = mountCompDom()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.openImportDialog()
    await flushPromises()
    vm.importFile = new File(['x'], 'p.apkg')
    const passwordInput = wrapper.find(
      'input[data-testid="import-password"], [data-testid="import-password"] input'
    )
    await passwordInput.setValue('passw0rd-pass')
    expect(vm.importPassword).toBe('passw0rd-pass')
    await vm.previewImport()
    await flushPromises()

    expect(wrapper.find('[data-testid="signer-trust"]').text()).toContain('信任状态：未信任')
    expect(wrapper.find('[data-testid="import-signer-public-key"]').text()).toContain(publicKey)
    expect(wrapper.find('[data-testid="import-signer-fingerprint"]').text()).toContain(fingerprint)
    expect(wrapper.find('[data-testid="import-existing-org"]').text()).toContain('目标单位已存在')
    vm.importPreview.organization_exists = false
    await flushPromises()
    expect(wrapper.find('[data-testid="import-existing-org"]').exists()).toBe(false)
    vm.importPreview.organization_exists = true
    expect(wrapper.find('[data-testid="trust-preview-signer"]').exists()).toBe(true)

    const copyButton = wrapper
      .find('[data-testid="import-signer-public-key"]')
      .element.parentElement?.querySelector('button') as HTMLButtonElement
    expect(copyButton).toBeTruthy()
    copyButton.click()
    await flushPromises()
    const checkbox = wrapper.find('[data-testid="ack-signer-fingerprint"] input[type="checkbox"]')
    await checkbox.setValue(true)
    expect(vm.importTrustAcknowledged).toBe(true)

    vm.issueStatus = { ...vm.issueStatus, is_superuser: false }
    await flushPromises()
    expect(wrapper.find('[data-testid="trust-preview-signer"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('需超级管理员登记签发机信任')

    vm.issueStatus = null
    await flushPromises()
    expect(wrapper.text()).toContain('需超级管理员登记签发机信任')
    vm.issueStatus = { ...canIssue }
    await flushPromises()
    expect(wrapper.find('[data-testid="trust-preview-signer"]').exists()).toBe(true)

    const dialog = wrapper
      .findAllComponents(ElDialog)
      .find((d) => d.props('title') === '导入账号开通包')
    expect(dialog).toBeTruthy()
    dialog!.vm.$emit('update:modelValue', false)
    await flushPromises()
    expect(vm.importVisible).toBe(false)
    dialog!.vm.$emit('update:modelValue', true)
    await flushPromises()

    await vm.trustPreviewSigner()
    await flushPromises()
    expect(post).toHaveBeenCalledWith('/account-packages/signing-keys/trusted', {
      public_key: publicKey,
    })
    expect(vm.importPreview.signer_trusted).toBe(true)
    expect(vm.importPreview.trust_required).toBe(false)
    expect(ElMessage.success).toHaveBeenCalledWith('已信任该签发机，请继续确认导入')
    expect(wrapper.find('[data-testid="ack-signer-fingerprint"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="signer-trust"]').text()).toContain('信任状态：已信任')

    vm.importResult = {
      organization_code: '520100',
      organization_created: false,
      users: [{ user_id: 1, username: 'alice', must_change_password: true }],
    }
    await flushPromises()
    expect(wrapper.find('[data-testid="close-import"]').text()).toBe('完成')
    vm.importResult = {
      organization_code: '520100',
      organization_created: true,
      users: [{ user_id: 2, username: 'bob', must_change_password: false }],
    }
    await flushPromises()
    expect(wrapper.find('[data-testid="import-result"]').text()).toContain('bob')
    expect(wrapper.find('[data-testid="import-result"]').text()).not.toContain('已向既有单位追加账号并合并授权')
    expect(wrapper.find('[data-testid="import-result"]').text()).not.toContain('首次登录须修改密码')
    await wrapper.find('[data-testid="close-import"]').trigger('click')
    expect(vm.importVisible).toBe(false)
  })

  it('登记预览签发机信任：缺少或非法公钥与请求失败', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any

    await vm.trustPreviewSigner()
    expect(ElMessage.warning).toHaveBeenCalledWith('缺少有效的签发机公钥')
    expect(post).not.toHaveBeenCalled()

    vm.importPreview = { signer_public_key: 'short' }
    await vm.trustPreviewSigner()
    expect(post).not.toHaveBeenCalled()

    post.mockRejectedValueOnce({ response: { data: { detail: { message: '登记失败' } } } })
    vm.importPreview = { signer_public_key: 'f'.repeat(64), signer_trusted: false }
    await vm.trustPreviewSigner()
    expect(ElMessage.error).toHaveBeenCalledWith('登记失败')
    expect(vm.importPreview.signer_trusted).toBe(false)
  })
})

describe('业务员模板可逐页调整', () => {
  it('套用模板后可逐页取消/改级别，业务员只按超管勾选结果授权', async () => {
    const { vm } = await mountAndOpen()
    vm.applyPreset(vm.authzCatalog.presets[0])
    await flushPromises()
    expect(vm.appliedPresetLabel).toBe('超级管理员')

    const pages = vm.authzCatalog.pages
    const dashboard = pages.find((p: any) => p.key === 'dashboard')
    vm.selectGrant(dashboard, '')
    await flushPromises()
    expect(vm.appliedPresetLabel).toBe('自定义')
    expect(vm.grantSelections.dashboard).toBeUndefined()
    expect(vm.buildGrants().dashboard).toBeUndefined()

    const projects = pages.find((p: any) => p.key === 'projects')
    vm.selectGrant(projects, 'view')
    await flushPromises()
    expect(vm.buildGrants().projects).toBe('view')
  })
})

describe('只读授权提示按实际选择/预设口径展示', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    get.mockImplementation(defaultGet)
  })

  const bigscreen = {
    key: 'bigscreen',
    label: '大屏展示',
    section: 'dashboard',
    section_label: '工作台',
    kind: 'page',
    modules: [],
    can_edit: false,
    tabs: [],
  }

  function addExtraReadonlyPage(vm: any) {
    vm.authzCatalog = { ...vm.authzCatalog, pages: [...vm.authzCatalog.pages, bigscreen] }
    return bigscreen
  }

  it('未套用预设时仅统计实际选为只读的不可编辑页，不虚报“预设已按只读授权”', async () => {
    const { vm } = await mountAndOpen()
    addExtraReadonlyPage(vm)
    await flushPromises()

    // 目录里虽有不支持编辑的页，但未授权给任何人时不应声称“已按只读授权”
    expect(vm.readonlyPageCount).toBe(0)
    expect(vm.readonlyHint).toBe('')

    vm.selectGrant(bigscreen, 'view')
    await flushPromises()
    expect(vm.readonlyPageCount).toBe(1)
    expect(vm.readonlyPageLabels).toBe('大屏展示')
    expect(vm.readonlyHint).toContain('已选授权包含 1 个仅支持只读的页面')
    expect(vm.readonlyHint).not.toContain('预设')
    // 只读提示按实际选择展示，不再有“预设已按只读授权”的固定文案
    expect(vm.readonlyHint).not.toContain('预设已按只读授权')
  })

  it('套用预设只展示该预设 readonly_keys 内的只读页；切自定义后按实际只读选择统计', async () => {
    const { vm } = await mountAndOpen()
    addExtraReadonlyPage(vm)
    await flushPromises()

    vm.applyPreset(vm.authzCatalog.presets[0])
    await flushPromises()
    // 预设只声明 dashboard 只读；目录里额外的 bigscreen 不在预设 readonly_keys 内，不得算进来
    expect(vm.readonlyPageCount).toBe(1)
    expect(vm.readonlyPageLabels).toBe('工作台')
    expect(vm.readonlyPageLabels).not.toContain('大屏展示')
    expect(vm.readonlyHint).toContain('当前模板包含 1 个仅支持只读的页面')
    expect(vm.readonlyHint).not.toContain('大屏展示')
    expect(vm.readonlyHint).not.toContain('预设已按只读授权')

    // 取消工作台只读 → 转为自定义，只读统计归零、提示消失
    const dashboard = vm.authzCatalog.pages.find((p: any) => p.key === 'dashboard')
    vm.selectGrant(dashboard, '')
    await flushPromises()
    expect(vm.appliedPresetLabel).toBe('自定义')
    expect(vm.readonlyPageCount).toBe(0)
    expect(vm.readonlyHint).toBe('')

    // 再手动把工作台选为“只读” → 按自定义口径展示
    vm.selectGrant(dashboard, 'view')
    await flushPromises()
    expect(vm.readonlyPageCount).toBe(1)
    expect(vm.readonlyPageLabels).toBe('工作台')
    expect(vm.readonlyHint).toContain('已选授权包含 1 个仅支持只读的页面')
  })
})

describe('模板与账号默认角色联动', () => {
  it('业务员模板把未填写的草稿账号默认角色设为 user；已填账号保持不变', async () => {
    const { vm } = await mountAndOpen()
    vm.exportForm.accounts[0] = { ...vm.exportForm.accounts[0], username: '', role: 'admin' }
    vm.exportForm.accounts.push({
      ...vm.exportForm.accounts[0],
      username: 'existing',
      role: 'admin',
    })
    const business = vm.authzCatalog.presets.find((p: any) => p.key === 'business_edit')
    vm.applyPreset(business)
    await flushPromises()
    expect(vm.exportForm.accounts[0].role).toBe('user')
    expect(vm.exportForm.accounts[1].role).toBe('admin')
  })
})
