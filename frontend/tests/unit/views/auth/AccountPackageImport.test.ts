import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'
import ElementPlus, { ElAlert, ElButton, ElCard, ElCheckbox, ElInput } from 'element-plus'

const { post, pushSafe, ElMessage } = vi.hoisted(() => ({
  post: vi.fn(),
  pushSafe: vi.fn(),
  ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
}))

vi.mock('@/api/request', () => ({ post }))
vi.mock('@/composables/useRouterSafe', () => ({ useRouterSafe: () => ({ pushSafe }) }))
vi.mock('element-plus', async () => {
  const actual = await vi.importActual<any>('element-plus')
  return { ...actual, ElMessage }
})

import Page from '@/views/auth/AccountPackageImport.vue'

function mountPage() {
  return mount(Page, { global: { plugins: [ElementPlus], stubs: { teleport: true } } })
}

/** 真组件渲染（预览区模板分支覆盖率用） */
function mountPageReal() {
  return mount(Page, {
    global: {
      components: { ElAlert, ElButton, ElCard, ElCheckbox, ElInput },
      // setup.ts 全局把 Element Plus 组件都设成了 true 桩；这里显式关掉需要的几个
      stubs: {
        teleport: true,
        'el-card': false,
        'el-button': false,
        'el-checkbox': false,
        'el-alert': false,
        'el-input': false,
      },
    },
  })
}

/** DOM 断言用：el-card/el-button 用轻量真元素替身，保证插槽与点击可达 */
function mountPageDom() {
  return mount(Page, {
    global: {
      plugins: [ElementPlus],
      stubs: {
        teleport: true,
        'el-card': { template: '<section><slot name="header" /><slot /></section>' },
        'el-button': { template: '<button v-bind="$attrs"><slot /></button>' },
      },
    },
  })
}

describe('AccountPackageImport.vue', () => {
  beforeEach(() => vi.clearAllMocks())

  it('warns without file or password', async () => {
    const w = mountPage()
    const vm = w.vm as any
    await vm.preview()
    expect(ElMessage.warning).toHaveBeenCalled()
    vm.file = new File(['x'], 'p.apkg')
    vm.password = ''
    await vm.preview()
    expect(ElMessage.warning).toHaveBeenCalled()
  })

  it('previews, confirms and navigates to login', async () => {
    post
      .mockResolvedValueOnce({
        organization_code: '520100',
        organization_name: '市局',
        expires_at: '2030-01-01',
        accounts: [{ username: 'a', full_name: 'A', role: 'admin', data_scope: 'org' }],
        authorization: { page_count: 2, edit_page_count: 1, view_page_count: 1, module_count: 2 },
      })
      .mockResolvedValueOnce({
        organization_code: '520100',
        users: [{ user_id: 1, username: 'a' }],
      })
    const w = mountPage()
    const vm = w.vm as any
    vm.file = new File(['x'], 'p.apkg')
    vm.password = 'passw0rd-pass'
    await vm.preview()
    await flushPromises()
    expect(vm.previewData.accounts[0].username).toBe('a')
    expect(vm.previewData.authorization.page_count).toBe(2)
    await vm.confirm()
    await flushPromises()
    expect(vm.result.users[0].username).toBe('a')
    expect(vm.result.organization_code).toBe('520100')
    expect(ElMessage.success).toHaveBeenCalled()
    vm.goLogin()
    expect(pushSafe).toHaveBeenCalledWith('/login')
  })

  it('shows long-term validity for package without expiry', async () => {
    post.mockResolvedValueOnce({
      organization_code: '520100',
      organization_name: '市局',
      expires_at: null,
      accounts: [{ username: 'a', full_name: 'A', role: 'admin', data_scope: 'org' }],
      authorization: { page_count: 1, edit_page_count: 0, view_page_count: 1, module_count: 1 },
    })
    const w = mountPage()
    const vm = w.vm as any
    vm.file = new File(['x'], 'p.apkg')
    vm.password = 'passw0rd-pass'
    await vm.preview()
    await flushPromises()
    expect(vm.previewData.expires_at).toBeNull()
    expect(vm.formatExpiry(null)).toBe('长期有效')
  })

  it('handles preview/confirm errors and file events', async () => {
    post.mockRejectedValue({ response: { data: { detail: { message: '包口令错误' } } } })
    const w = mountPage()
    const vm = w.vm as any
    vm.onFileChange({ raw: new File(['x'], 'p.apkg') })
    expect(vm.file).not.toBeNull()
    vm.password = 'passw0rd-pass'
    await vm.preview()
    expect(ElMessage.error).toHaveBeenCalledWith('包口令错误')
    vm.previewData = {
      organization_code: '520100',
      organization_name: '市局',
      expires_at: '2030-01-01',
    }
    await vm.confirm()
    expect(ElMessage.error).toHaveBeenCalled()
    vm.onFileRemove()
    expect(vm.file).toBeNull()
    post.mockRejectedValue({ response: { data: { detail: '字符串错误' } } })
    vm.file = new File(['x'], 'p.apkg')
    vm.password = 'passw0rd-pass'
    await vm.preview()
    expect(ElMessage.error).toHaveBeenCalled()
  })

  it('提供返回登录入口，点击后回到登录页', async () => {
    const w = mountPageDom()
    const back = w.find('[data-testid="back-to-login"]')
    expect(back.exists()).toBe(true)
    expect(back.text()).toContain('返回登录')
    await back.trigger('click')
    expect(pushSafe).toHaveBeenCalledWith('/login')
  })

  it('预览步可返回上一步：清空预览态但保留文件与包口令，可再次预览', async () => {
    const w = mountPageDom()
    const vm = w.vm as any
    vm.file = new File(['x'], 'p.apkg')
    vm.password = 'passw0rd-pass'
    vm.previewData = {
      organization_code: '520100',
      organization_name: '市局',
      expires_at: '2030-01-01',
      trust_required: true,
      signer_fingerprint: 'AAAA-BBBB',
    }
    vm.trustAcknowledged = true
    await nextTick()

    const back = w.find('[data-testid="back-to-upload"]')
    expect(back.exists()).toBe(true)
    await back.trigger('click')
    expect(vm.previewData).toBeNull()
    expect(vm.trustAcknowledged).toBe(false)
    expect(vm.file).not.toBeNull()
    expect(vm.password).toBe('passw0rd-pass')
    expect(w.find('[data-testid="account-import-preview"]').exists()).toBe(false)

    // 返回后仍可重新预览（主流程未被破坏）
    post.mockResolvedValueOnce({
      organization_code: '520100',
      organization_name: '市局',
      expires_at: null,
    })
    await vm.preview()
    await flushPromises()
    expect(vm.previewData.organization_code).toBe('520100')
  })

  it('返回上一步后，迟到的预览响应不得把预览态写回来', async () => {
    const w = mountPage()
    const vm = w.vm as any
    vm.file = new File(['x'], 'p.apkg')
    vm.password = 'passw0rd-pass'
    let resolvePreview: (value: unknown) => void = () => {}
    post.mockReturnValueOnce(
      new Promise((resolve) => {
        resolvePreview = resolve
      })
    )
    const pending = vm.preview()
    expect(vm.previewing).toBe(true)
    vm.backToUpload()
    expect(vm.previewData).toBeNull()
    expect(vm.previewing).toBe(false)
    resolvePreview({ organization_code: '520100', organization_name: '市局', expires_at: null })
    await pending
    await flushPromises()
    expect(vm.previewData).toBeNull()
  })

  it('never asks for the factory admin password and never submits it', async () => {
    const w = mountPage()
    const vm = w.vm as any
    // 2026-11-29 规则调整：导入只建包内账号，不再要求现场设置本机超管新密码
    expect(w.find('[data-testid="factory-password"]').exists()).toBe(false)
    expect(w.text()).not.toContain('必须同时为本机的出厂管理员设置新密码')

    vm.file = new File(['x'], 'p.apkg')
    vm.password = 'passw0rd-pass'
    vm.previewData = {
      organization_code: '520100',
      organization_name: '市局',
      expires_at: '2030-01-01',
    }
    post.mockResolvedValueOnce({ organization_code: '520100', users: [] })
    await vm.confirm()
    const form = post.mock.calls[0][1] as FormData
    expect(form.get('factory_admin_password')).toBeNull()
    expect(form.get('password')).toBe('passw0rd-pass')
  })

  it('warns confirm before preview and handles no raw file', async () => {
    const w = mountPage()
    const vm = w.vm as any
    await vm.confirm()
    expect(ElMessage.warning).toHaveBeenCalled()
    vm.onFileChange({})
    expect(vm.file).toBeNull()
  })

  it('blocks confirm until the signer fingerprint is acknowledged', async () => {
    const w = mountPage()
    const vm = w.vm as any
    vm.file = new File(['x'], 'p.apkg')
    vm.password = 'passw0rd-pass'
    vm.previewData = {
      organization_code: '520100',
      organization_name: '市局',
      expires_at: '2030-01-01',
      trust_required: true,
      signer_fingerprint: 'AAAA-BBBB-CCCC-DDDD',
    }
    await vm.confirm()
    expect(ElMessage.warning).toHaveBeenCalledWith('请先通过独立渠道核对签发机指纹并勾选确认')
    expect(post).not.toHaveBeenCalled()
  })

  it('sends confirmed_fingerprint when the signer was acknowledged', async () => {
    const w = mountPage()
    const vm = w.vm as any
    vm.file = new File(['x'], 'p.apkg')
    vm.password = 'passw0rd-pass'
    vm.previewData = {
      organization_code: '520100',
      organization_name: '市局',
      expires_at: '2030-01-01',
      signer_fingerprint: 'AAAA-BBBB-CCCC-DDDD',
    }
    vm.trustAcknowledged = true
    post.mockResolvedValueOnce({ organization_code: '520100', users: [] })
    await vm.confirm()
    const form = post.mock.calls[0][1] as FormData
    expect(form.get('confirmed_fingerprint')).toBe('AAAA-BBBB-CCCC-DDDD')
  })

  it('预览区渲染签发机指纹与授权摘要，勾选确认写入状态', async () => {
    const w = mountPageReal()
    const vm = w.vm as any
    vm.previewData = {
      organization_code: '520100',
      organization_name: '市局',
      expires_at: null,
      signer_public_key: 'e'.repeat(64),
      signer_fingerprint: 'AAAA-BBBB-CCCC',
      signer_trusted: false,
      trust_required: true,
      authorization: { page_count: 2, edit_page_count: 1, view_page_count: 1, module_count: 2 },
      accounts: [
        { username: 'alice', full_name: 'Alice', role: 'admin', data_scope: 'org' },
        // 无 full_name/role/data_scope：覆盖模板的 || 兜底分支
        { username: 'bob' },
      ],
    }
    await nextTick()
    expect(w.text()).toContain('AAAA-BBBB-CCCC')
    expect(w.text()).toContain('信任状态：未信任')
    expect(w.find('[data-testid="import-signer-public-key"]').text()).toContain('e'.repeat(64))
    expect(w.find('[data-testid="import-signer-fingerprint"]').text()).toContain('AAAA-BBBB-CCCC')
    expect(w.text()).toContain('需由超级管理员在「账号开通包」登记签发机信任')
    expect(w.text()).toContain('授权范围')
    expect(w.text()).toContain('alice')
    await w.find('[data-testid="ack-signer-fingerprint"] input').setValue(true)
    expect(vm.trustAcknowledged).toBe(true)
    // 包口令 v-model 写回（全局桩会吞掉 el-input 的 update 事件，这里必须用真组件）
    const pwd = w.find('input[type="password"]')
    await pwd.setValue('passw0rd-pass')
    expect(vm.password).toBe('passw0rd-pass')
  })

  it('签发机已信任时展示成功提示（不再要求核对）', async () => {
    const w = mountPageReal()
    const vm = w.vm as any
    vm.previewData = {
      organization_code: '520100',
      organization_name: '市局',
      expires_at: null,
      signer_fingerprint: 'AAAA-BBBB-CCCC',
      signer_trusted: true,
    }
    await nextTick()
    expect(w.text()).toContain('签发机已在本机信任列表中')
    expect(w.text()).toContain('信任状态：已信任')
    expect(w.find('[data-testid="import-signer-public-key"]').exists()).toBe(false)
    expect(w.find('[data-testid="ack-signer-fingerprint"]').exists()).toBe(false)
    expect(w.text()).toContain('长期有效')
  })

  it('确认导入进行中时「返回上一步」不生效，避免中途丢状态', async () => {
    const w = mountPage()
    const vm = w.vm as any
    vm.previewData = { organization_code: '520100', organization_name: '市局', expires_at: null }
    vm.confirming = true
    vm.backToUpload()
    expect(vm.previewData).not.toBeNull()
  })

  it('返回上一步后，迟到的预览失败也不再提示', async () => {
    const w = mountPage()
    const vm = w.vm as any
    vm.file = new File(['x'], 'p.apkg')
    vm.password = 'passw0rd-pass'
    let rejectPreview: (e: unknown) => void = () => {}
    post.mockReturnValueOnce(
      new Promise((_resolve, reject) => {
        rejectPreview = reject
      })
    )
    const pending = vm.preview()
    vm.backToUpload()
    rejectPreview({ response: { data: { detail: { message: 'late-error' } } } })
    await pending
    await flushPromises()
    expect(vm.previewData).toBeNull()
    expect(ElMessage.error).not.toHaveBeenCalledWith('late-error')
  })

  it('目标单位已存在时提示将追加账号并合并授权（只增不减）', async () => {
    const w = mountPageReal()
    const vm = w.vm as any
    vm.previewData = {
      organization_code: '520100',
      organization_name: '市局',
      expires_at: null,
      organization_exists: true,
    }
    await nextTick()
    expect(w.find('[data-testid="account-import-existing-org"]').exists()).toBe(true)
    expect(w.text()).toContain('追加账号')
    expect(w.text()).toContain('只增不减')
  })

  it('目标单位不存在时不显示已存在提示；结果页展示追加账号提示', async () => {
    const w = mountPageReal()
    const vm = w.vm as any
    vm.previewData = {
      organization_code: '520100',
      organization_name: '市局',
      expires_at: null,
      organization_exists: false,
    }
    await nextTick()
    expect(w.find('[data-testid="account-import-existing-org"]').exists()).toBe(false)

    vm.result = { organization_code: '520100', organization_created: false, users: [] }
    await nextTick()
    expect(w.text()).toContain('已向既有单位追加账号并合并授权')
    // 新建单位的结果页不得出现“向既有单位追加”的提示（覆盖条件分支的另一侧）。
    vm.result = { organization_code: '520100', organization_created: true, users: [] }
    await nextTick()
    expect(w.text()).not.toContain('已向既有单位追加账号并合并授权')
  })
})
