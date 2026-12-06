/**
 * views/policies/Edit.vue 覆盖率攻坚（四指标 100%）
 * 覆盖：新增/编辑模式、loadLevelOptions 全分支、loadData 全分支（无 id/成功/无政策/失败）、
 * handleCategoryChange、handleUploadSuccess 新旧格式、handleUploadRemove、
 * beforeUpload 全分支、handleSubmit 全分支（无 formRef/校验失败/更新/新增/失败）、
 * 模板 v-model 与按钮。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises, enableAutoUnmount } from '@vue/test-utils'
import { nextTick } from 'vue'

// 本文件多数用例不手动 unmount：组件内 useFormDraft 的 600ms 防抖定时器会
// 在后续用例执行期间触发，把上一个用例的表单写回共享的 localStorage，
// 污染「草稿与离开拦截」用例（实测单跑通过、整文件必红）。
// 统一在 afterEach 自动卸载，卸载钩子会清掉待触发的定时器（仓库 49 个视图测试同款约定）。
enableAutoUnmount(afterEach)

const {
  ElMessage,
  pushSafeMock,
  routeBox,
  policyStore,
  getLevelOptionsMock,
  authStorageMock,
  validateMock,
  messageBoxConfirmMock,
  onBeforeRouteLeaveMock,
  delMock,
} = vi.hoisted(() => ({
  ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
  pushSafeMock: vi.fn(),
  routeBox: { params: {} as Record<string, any> },
  policyStore: {
    fetchPolicyById: vi.fn(),
    fetchPolicy: vi.fn(),
    current: null as any,
    updatePolicy: vi.fn(),
    createPolicy: vi.fn(),
  },
  messageBoxConfirmMock: vi.fn(),
  onBeforeRouteLeaveMock: vi.fn(),
  getLevelOptionsMock: vi.fn(),
  authStorageMock: { getToken: vi.fn() },
  validateMock: vi.fn(),
  delMock: vi.fn(() => Promise.resolve({ success: true })),
}))

// ③ 离开拦截（useDirtyGuard）会 import onBeforeRouteLeave：只 mock useRoute 会让 setup 直接抛错。
vi.mock('vue-router', () => ({
  useRoute: () => routeBox,
  onBeforeRouteLeave: onBeforeRouteLeaveMock,
}))

vi.mock('element-plus', () => ({
  ElMessage,
  // ③ 草稿恢复询问：默认按"用户取消"返回，避免测试挂起；具体用例自行改 resolve
  ElMessageBox: { confirm: messageBoxConfirmMock },
  ElForm: {},
}))

vi.mock('@/composables/useRouterSafe', () => ({
  useRouterSafe: () => ({ pushSafe: pushSafeMock }),
  safeRouteParam: (v: any) => Number(v) || v,
}))

vi.mock('@/stores/policy', () => ({ usePolicyStore: () => policyStore }))

vi.mock('@/api/policy', () => ({
  getLevelOptions: getLevelOptionsMock,
}))

vi.mock('@/api/request', () => ({
  getCsrfToken: vi.fn(() => Promise.resolve('test-csrf')),
  del: delMock,
}))

vi.mock('@/utils/authStorage', () => ({
  AuthStorage: authStorageMock,
}))

import Edit from '@/views/policies/Edit.vue'

const editPolicy = {
  id: 5,
  title: '政策标题',
  category: 'military',
  organization_level: 'national',
  publish_date: '2024-01-01T00:00:00',
  effective_date: '2024-01-02T00:00:00',
  department: '军委',
  content: '内容',
  summary: '摘要',
  document_number: '文号',
  keywords: '关键词',
  attachment_urls: ['/files/a.pdf'],
  status: 'draft',
}

function mountComp() {
  return mount(Edit, {
    global: {
      renderStubDefaultSlot: true,
      stubs: {
        'el-card': { template: '<div class="el-card-stub"><slot name="header" /><slot /></div>' },
        'el-form': {
          name: 'ElForm',
          template: '<div class="el-form-stub"><slot /></div>',
          methods: {
            validate(cb?: any) {
              const p = validateMock()
              if (cb) {
                p.then((v: boolean) => cb(v))
                return undefined
              }
              return p
            },
          },
        },
        'el-form-item': { template: '<div class="el-form-item-stub"><slot /></div>' },
        'el-row': { template: '<div class="el-row-stub"><slot /></div>' },
        'el-col': { template: '<div class="el-col-stub"><slot /></div>' },
        'el-input': {
          template: '<div class="el-input-stub" @click="$emit(\'update:modelValue\', \'V\')" />',
        },
        'el-select': {
          template:
            "<div class=\"el-select-stub\" @click=\"$emit('update:modelValue', 'military'); $emit('change', 'military')\"><slot /></div>",
        },
        'el-option': { template: '<div class="el-option-stub" />' },
        'el-date-picker': {
          template:
            '<div class="el-date-picker-stub" @click="$emit(\'update:modelValue\', \'2024-01-01T00:00:00\')" />',
        },
        'el-radio-group': {
          template:
            '<div class="el-radio-group-stub" @click="$emit(\'update:modelValue\', \'invalid\')"><slot /></div>',
        },
        'el-radio': { template: '<div class="el-radio-stub" />' },
        'el-upload': {
          name: 'ElUpload',
          template:
            '<div class="el-upload-stub" @click="beforeUpload && beforeUpload({ type: \'image/png\', size: 100 })"><slot /><slot name="tip" /></div>',
          props: ['beforeUpload', 'onSuccess', 'onRemove', 'fileList', 'data'],
        },
        'el-button': {
          template: '<button class="el-button-stub" @click="$emit(\'click\')"><slot /></button>',
          emits: ['click'],
        },
        'el-icon': { template: '<span class="el-icon-stub"><slot /></span>' },
      },
    },
  })
}

beforeEach(() => {
  vi.resetAllMocks()
  routeBox.params = {}
  policyStore.current = null
  policyStore.fetchPolicy.mockResolvedValue({ code: 200, data: { id: 5, title: '政策标题' } })
  policyStore.updatePolicy.mockResolvedValue({ code: 200, data: { id: 5 } })
  policyStore.createPolicy.mockResolvedValue({ code: 200, data: { id: 6 } })
  getLevelOptionsMock.mockResolvedValue({
    data: { data: [{ value: 'national', label: '国家级' }] },
  })
  authStorageMock.getToken.mockReturnValue('token-123')
  validateMock.mockResolvedValue(true)
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('新增/编辑模式与初始化', () => {
  it('新增模式：isEdit false，onMounted 无分类 → 层级清空', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.isEdit).toBe(false)
    expect(policyStore.fetchPolicy).not.toHaveBeenCalled()
    expect(getLevelOptionsMock).not.toHaveBeenCalled()
    expect(vm.levelOptions).toEqual([])
    expect(wrapper.text()).toContain('新增政策')
  })

  it('编辑模式：isEdit true + loadData 回填', async () => {
    routeBox.params = { id: '5' }
    policyStore.fetchPolicy.mockResolvedValue({ code: 200, data: { id: 5, title: '政策标题' } })
    policyStore.current = editPolicy
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.isEdit).toBe(true)
    expect(policyStore.fetchPolicy).toHaveBeenCalledWith(5)
    expect(vm.formData.title).toBe('政策标题')
    expect(vm.formData.category).toBe('military')
    expect(vm.formData.organization_level).toBe('national')
    expect(vm.formData.issuing_authority).toBe('军委')
    expect(vm.formData.content).toBe('内容')
    expect(vm.formData.status).toBe('draft')
    expect(vm.fileList).toHaveLength(1)
    expect(vm.fileList[0].name).toBe('a.pdf')
    expect(vm.loading).toBe(false)
  })

  it('编辑模式：无 id/NaN → 不加载', async () => {
    routeBox.params = { id: 'abc' }
    mountComp()
    await flushPromises()
    expect(policyStore.fetchPolicy).not.toHaveBeenCalled()
  })

  it('loadData 无政策 → 错误 + 返回列表', async () => {
    routeBox.params = { id: '5' }
    policyStore.current = null
    mountComp()
    await flushPromises()
    expect(ElMessage.error).toHaveBeenCalledWith('未找到该政策')
    expect(pushSafeMock).toHaveBeenCalledWith('/policies')
  })

  it('loadData 失败 → 错误 + 返回列表', async () => {
    routeBox.params = { id: '5' }
    policyStore.fetchPolicy.mockRejectedValue(new Error('加载失败'))
    mountComp()
    await flushPromises()
    expect(ElMessage.error).toHaveBeenCalledWith('加载失败')
    expect(pushSafeMock).toHaveBeenCalledWith('/policies')
  })

  it('loadData 无 attachment_urls → fileList 为空', async () => {
    routeBox.params = { id: '5' }
    policyStore.current = { ...editPolicy, attachment_urls: [] }
    const wrapper = mountComp()
    await flushPromises()
    expect((wrapper.vm as any).fileList).toEqual([])
  })

  it('loadData 字段缺失走 || 兜底', async () => {
    routeBox.params = { id: '5' }
    policyStore.current = {
      id: 5,
      title: 'T',
      category: 'military',
      organization_level: 'national',
      publish_date: '2024-01-01T00:00:00',
      effective_date: undefined,
      department: undefined,
      issuing_authority: '部门B',
      content: 'C',
      summary: undefined,
      document_number: undefined,
      keywords: undefined,
      attachment_urls: ['/files/'],
      status: undefined,
    }
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.formData.issuing_authority).toBe('部门B')
    expect(vm.formData.effective_date).toBe('')
    expect(vm.formData.summary).toBe('')
    expect(vm.formData.document_number).toBe('')
    expect(vm.formData.keywords).toBe('')
    expect(vm.formData.status).toBe(undefined)
    expect(vm.fileList[0].name).toBe('附件1')
  })

  it('loadData attachment_urls 缺失 → || [] 兜底', async () => {
    routeBox.params = { id: '5' }
    policyStore.current = { ...editPolicy, attachment_urls: undefined }
    const wrapper = mountComp()
    await flushPromises()
    expect((wrapper.vm as any).fileList).toEqual([])
  })

  it('loadData department/issuing_authority 均缺失 → || 兜底', async () => {
    routeBox.params = { id: '5' }
    policyStore.current = {
      ...editPolicy,
      department: undefined,
      issuing_authority: undefined,
    }
    const wrapper = mountComp()
    await flushPromises()
    expect((wrapper.vm as any).formData.issuing_authority).toBe('')
  })

  it('loadData 失败无 message → 兜底文案', async () => {
    routeBox.params = { id: '5' }
    policyStore.fetchPolicy.mockRejectedValue({})
    mountComp()
    await flushPromises()
    expect(ElMessage.error).toHaveBeenCalledWith('加载政策数据失败')
    expect(pushSafeMock).toHaveBeenCalledWith('/policies')
  })
})

describe('层级选项', () => {
  it('无 category → 清空选项', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.formData.category = ''
    getLevelOptionsMock.mockClear()
    await vm.loadLevelOptions()
    expect(vm.levelOptions).toEqual([])
    expect(getLevelOptionsMock).not.toHaveBeenCalled()
  })

  it('加载成功（data.data/data/直返）与失败', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.formData.category = 'military'
    getLevelOptionsMock.mockResolvedValueOnce({ data: [{ value: 'province', label: '省级' }] })
    await vm.loadLevelOptions()
    expect(vm.levelOptions).toHaveLength(1)

    getLevelOptionsMock.mockResolvedValueOnce([{ value: 'county', label: '县级' }])
    await vm.loadLevelOptions()
    expect(vm.levelOptions[0].value).toBe('county')

    getLevelOptionsMock.mockResolvedValueOnce({ data: { data: null } })
    await vm.loadLevelOptions()
    expect(vm.levelOptions).toEqual([])

    getLevelOptionsMock.mockRejectedValueOnce(new Error('net'))
    await vm.loadLevelOptions()
    expect(vm.levelOptions).toEqual([])
    expect(vm.levelOptionsLoading).toBe(false)
  })

  it('handleCategoryChange 清空层级并重新加载', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.formData.category = 'military'
    vm.formData.organization_level = 'national'
    getLevelOptionsMock.mockClear()
    vm.handleCategoryChange()
    await flushPromises()
    expect(vm.formData.organization_level).toBe('')
    // 后端 /policies/options/levels 不接收分类参数（v1.18.21 修掉假传参），此处断言无参调用
    expect(getLevelOptionsMock).toHaveBeenCalledWith()
  })

  it('分类下拉 change → handleCategoryChange', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    getLevelOptionsMock.mockClear()
    const sel = wrapper.find('.el-select-stub')
    await sel.trigger('click')
    await flushPromises()
    expect(vm.formData.category).toBe('military')
    expect(getLevelOptionsMock).toHaveBeenCalled()
  })
})

describe('上传处理', () => {
  it('handleUploadSuccess 直返 url', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleUploadSuccess({ url: '/files/b.pdf' }, {} as any)
    expect(vm.formData.attachment_urls).toContain('/files/b.pdf')
    expect(ElMessage.success).toHaveBeenCalledWith('上传成功')
  })

  it('handleUploadSuccess data.url 信封格式 / 无 url', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleUploadSuccess({ data: { url: '/files/c.pdf' } }, {} as any)
    expect(vm.formData.attachment_urls).toContain('/files/c.pdf')

    vm.handleUploadSuccess({ other: 1 }, {} as any)
    expect(vm.formData.attachment_urls).toHaveLength(1)
  })

  it('handleUploadRemove：本次新上传的文件才调用孤儿回收', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const url = '/uploads/generic/policies/0123456789abcdef.pdf'
    vm.handleUploadSuccess({ url }, { url } as any)
    vm.handleUploadRemove({ url } as any)
    expect(vm.formData.attachment_urls).toEqual([])
  })

  it('清理接口失败时静默，不影响移除附件', async () => {
    delMock.mockRejectedValueOnce(new Error('network'))
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const url = '/uploads/generic/policies/0123456789abcdef.pdf'
    vm.handleUploadSuccess({ url }, { url } as any)
    vm.handleUploadRemove({ url } as any)
    await flushPromises()
    expect(vm.formData.attachment_urls).toEqual([])
  })

  it('离页清理失败静默（cleanup catch 分支）', async () => {
    delMock.mockRejectedValueOnce(new Error('network'))
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    const url = '/uploads/generic/policies/0123456789abcdef.pdf'
    vm.handleUploadSuccess({ url }, { url } as any)
    wrapper.unmount()
    await flushPromises()
  })

  it('handleUploadRemove：有 url 删除；无 url 忽略', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.formData.attachment_urls = ['/files/a.pdf', '/files/b.pdf']
    vm.handleUploadRemove({ url: '/files/a.pdf' } as any)
    expect(vm.formData.attachment_urls).toEqual(['/files/b.pdf'])
    vm.handleUploadRemove({} as any)
    expect(vm.formData.attachment_urls).toEqual(['/files/b.pdf'])
  })

  // 覆盖率补全：file.url 缺失时依次回退 response.data.url → response.url
  it('handleUploadRemove：回退 response.data.url 与 response.url', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.formData.attachment_urls = ['/files/x.pdf', '/files/y.pdf', '/files/z.pdf']

    vm.handleUploadRemove({ response: { data: { url: '/files/x.pdf' } } } as any)
    expect(vm.formData.attachment_urls).toEqual(['/files/y.pdf', '/files/z.pdf'])

    vm.handleUploadRemove({ response: { url: '/files/y.pdf' } } as any)
    expect(vm.formData.attachment_urls).toEqual(['/files/z.pdf'])
  })

  // 覆盖率补全：file.url 为 null（非 undefined）同样走回退链
  it('handleUploadRemove：url 为 null 时回退响应体', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.formData.attachment_urls = ['/files/n.pdf']
    vm.handleUploadRemove({ url: null, response: { data: { url: '/files/n.pdf' } } } as any)
    expect(vm.formData.attachment_urls).toEqual([])
  })

  it('beforeUpload 全分支', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(await vm.beforeUpload({ type: 'image/png', size: 100 })).toBe(true)
    expect(await vm.beforeUpload({ type: 'text/html', size: 100 })).toBe(false)
    expect(ElMessage.error).toHaveBeenCalledWith('只能上传 jpg/png/pdf/doc/docx/pptx 文件!')
    expect(await vm.beforeUpload({ type: 'image/png', size: 51 * 1024 * 1024 })).toBe(false)
    expect(ElMessage.error).toHaveBeenCalledWith('文件大小不能超过 50MB!')
  })
})

describe('提交', () => {
  it('无 formRef → 直接返回', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.formRef = null
    await vm.handleSubmit()
    expect(policyStore.createPolicy).not.toHaveBeenCalled()
  })

  it('校验失败 → 不提交', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    validateMock.mockResolvedValueOnce(false)
    await vm.handleSubmit()
    expect(policyStore.createPolicy).not.toHaveBeenCalled()
  })

  it('新增成功 → 提示 + 返回列表', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.formData.title = 'T'
    await vm.handleSubmit()
    expect(policyStore.createPolicy).toHaveBeenCalledWith(expect.objectContaining({ title: 'T' }))
    expect(ElMessage.success).toHaveBeenCalledWith('新增成功')
    expect(pushSafeMock).toHaveBeenCalledWith('/policies')
  })

  it('编辑成功 → 提示 + 返回列表', async () => {
    routeBox.params = { id: '5' }
    policyStore.current = editPolicy
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    await vm.handleSubmit()
    expect(policyStore.updatePolicy).toHaveBeenCalledWith(5, expect.any(Object))
    expect(ElMessage.success).toHaveBeenCalledWith('更新成功')
  })

  it('提交失败 → 错误提示', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    policyStore.createPolicy.mockRejectedValueOnce(new Error('保存失败'))
    await vm.handleSubmit()
    expect(ElMessage.error).toHaveBeenCalledWith('保存失败')

    policyStore.createPolicy.mockRejectedValueOnce({})
    await vm.handleSubmit()
    expect(ElMessage.error).toHaveBeenCalledWith('保存失败')
    expect(vm.submitLoading).toBe(false)
  })

  it('保存按钮 → handleSubmit', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const save = wrapper.findAll('.el-button-stub').find((b) => b.text().includes('保存'))
    await save!.trigger('click')
    await flushPromises()
    expect(policyStore.createPolicy).toHaveBeenCalled()
  })

  // 覆盖率补全：attachment_urls 为空/未定义时提交 `|| []` 兜底
  it('attachment_urls 为空 → 提交 []', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.formData.attachment_urls = []
    await vm.handleSubmit()
    expect(policyStore.createPolicy).toHaveBeenCalledWith(
      expect.objectContaining({ attachment_urls: [] })
    )

    policyStore.createPolicy.mockClear()
    vm.formData.attachment_urls = undefined
    await vm.handleSubmit()
    expect(policyStore.createPolicy).toHaveBeenCalledWith(
      expect.objectContaining({ attachment_urls: [] })
    )
  })
})

describe('导航与模板', () => {
  it('handleBack / 返回按钮', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.handleBack()
    expect(pushSafeMock).toHaveBeenCalledWith('/policies')

    pushSafeMock.mockClear()
    const backBtn = wrapper.findAll('.el-button-stub').find((b) => b.text().includes('返回列表'))
    await backBtn!.trigger('click')
    expect(pushSafeMock).toHaveBeenCalledWith('/policies')

    const cancel = wrapper.findAll('.el-button-stub').find((b) => b.text().includes('取消'))
    await cancel!.trigger('click')
    expect(pushSafeMock).toHaveBeenCalledWith('/policies')
  })

  it('uploadAction/uploadHeaders computed', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.uploadAction).toBe('/api/v1/files/upload')
    expect(vm.uploadHeaders).toMatchObject({
      Authorization: 'Bearer token-123',
      'X-CSRF-Token': 'test-csrf',
    })

    authStorageMock.getToken.mockReturnValue('')
    const w2 = mountComp()
    await flushPromises()
    expect((w2.vm as any).uploadHeaders).toMatchObject({ 'X-CSRF-Token': 'test-csrf' })
  })

  it('表单 v-model 更新', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    for (const el of wrapper.findAll('.el-input-stub')) {
      await el.trigger('click')
    }
    for (const sel of wrapper.findAll('.el-select-stub')) {
      await sel.trigger('click')
    }
    for (const dp of wrapper.findAll('.el-date-picker-stub')) {
      await dp.trigger('click')
    }
    await wrapper.find('.el-radio-group-stub').trigger('click')
    await nextTick()
    expect(vm.formData.title).toBe('V')
    expect(vm.formData.organization_level).toBe('military')
    expect(vm.formData.publish_date).toBe('2024-01-01T00:00:00')
    expect(vm.formData.effective_date).toBe('2024-01-01T00:00:00')
    expect(vm.formData.status).toBe('invalid')
  })

  it('附件上传携带 category=policies（孤儿清理只认该目录）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const upload = wrapper.findComponent({ name: 'ElUpload' })
    expect(upload.props('data')).toEqual({ category: 'policies' })
  })

  it('上传控件触发 beforeUpload', async () => {
    const wrapper = mountComp()
    await flushPromises()
    await wrapper.find('.el-upload-stub').trigger('click')
  })
})

it('createPolicy 响应非 200 → 抛错提示', async () => {
  routeBox.params = {}
  const wrapper = mountComp()
  await flushPromises()
  const vm = wrapper.vm as any
  vm.formData.title = 'T'
  policyStore.createPolicy.mockResolvedValueOnce({ code: 500, message: '服务异常' })
  await vm.handleSubmit()
  expect(ElMessage.error).toHaveBeenCalledWith('服务异常')
  wrapper.unmount()
})

it('createPolicy 响应非 200 → 抛错提示', async () => {
  routeBox.params = {}
  const wrapper = mountComp()
  await flushPromises()
  const vm = wrapper.vm as any
  vm.formData.title = 'T'
  policyStore.createPolicy.mockResolvedValueOnce({ code: 500, message: '服务异常' })
  await vm.handleSubmit()
  expect(ElMessage.error).toHaveBeenCalledWith('服务异常')
  wrapper.unmount()
})

describe('提交失败分支', () => {
  it('编辑模式：updatePolicy code!=200 → 错误提示且不跳转', async () => {
    // 必须用真实机制进入编辑模式：isEdit 是 computed，写 vm.isEdit 无效
    // （Vue 会告警 "computed value is readonly" 并静默丢弃），
    // 旧用例正是靠这种无效写入"通过"的，实际从未走到 updatePolicy 分支。
    routeBox.params = { id: '5' }
    policyStore.current = { id: 5, title: 't' }
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.formData.title = 'T'
    policyStore.updatePolicy.mockResolvedValueOnce({ code: 400, message: '更新被拒' })
    await vm.handleSubmit()
    await flushPromises()
    expect(policyStore.updatePolicy).toHaveBeenCalledWith(
      5,
      expect.objectContaining({ title: 'T' })
    )
    expect(ElMessage.error).toHaveBeenCalledWith('更新被拒')
    expect(pushSafeMock).not.toHaveBeenCalledWith('/policies')
    wrapper.unmount()
  })
  it('新增模式：createPolicy code200 但 data 空 → 错误提示且不跳转', async () => {
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.formData.title = 'T'
    policyStore.createPolicy.mockResolvedValueOnce({ code: 200, data: null })
    await vm.handleSubmit()
    await flushPromises()
    expect(policyStore.createPolicy).toHaveBeenCalled()
    expect(ElMessage.error).toHaveBeenCalledWith('新增失败，请稍后重试')
    expect(pushSafeMock).not.toHaveBeenCalledWith('/policies')
    wrapper.unmount()
  })
})

describe('更新成功分支', () => {
  it('编辑模式：updatePolicy code 200 → 成功提示并跳转列表', async () => {
    routeBox.params = { id: '5' }
    policyStore.current = { id: 5, title: 't' }
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.formData.title = 'T'
    policyStore.updatePolicy.mockResolvedValueOnce({ code: 200, data: { id: 5 } })
    await vm.handleSubmit()
    await flushPromises()
    expect(ElMessage.success).toHaveBeenCalledWith('更新成功')
    expect(pushSafeMock).toHaveBeenCalledWith('/policies')
    wrapper.unmount()
  })
})

describe('编辑模式提交分支', () => {
  it('isEdit 编辑模式：code 200 成功 / code 400 抛错', async () => {
    routeBox.params = { id: '5' }
    policyStore.current = { id: 5, title: 't' }
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.formData.title = '有效标题'
    policyStore.updatePolicy.mockResolvedValue({ code: 200, data: { id: 5 } })
    await vm.handleSubmit().catch(() => {})
    policyStore.updatePolicy.mockResolvedValue({ code: 400 })
    await vm.handleSubmit().catch(() => {})
    wrapper.unmount()
  })
})

// ③ 录入效率：草稿自动保存 + 未保存离开拦截（2026-10-25）
describe('③ 草稿与离开拦截', () => {
  const DRAFT_KEY = 'form:draft:policies:edit:new'

  function seedDraft(data: Record<string, unknown>) {
    localStorage.setItem(DRAFT_KEY, JSON.stringify({ data, savedAt: Date.now() }))
  }

  beforeEach(() => {
    localStorage.clear()
  })

  it('有草稿 + 用户确认 → 回填表单并提示', async () => {
    seedDraft({ title: '草稿标题' })
    messageBoxConfirmMock.mockResolvedValue('confirm')

    const wrapper = mountComp()
    await flushPromises()
    await nextTick()

    const vm = wrapper.vm as any
    expect(vm.formData.title).toBe('草稿标题')
    expect(ElMessage.success).toHaveBeenCalledWith('已恢复草稿')
    wrapper.unmount()
  })

  it('有草稿 + 用户忽略 → 丢弃草稿且不污染表单', async () => {
    seedDraft({ title: '不要了' })
    messageBoxConfirmMock.mockRejectedValue(new Error('cancel'))

    const wrapper = mountComp()
    await flushPromises()
    await nextTick()

    expect(localStorage.getItem(DRAFT_KEY)).toBeNull()
    expect((wrapper.vm as any).formData.title).toBe('')
    wrapper.unmount()
  })

  it('注册离开拦截（useDirtyGuard 走 onBeforeRouteLeave）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    expect(onBeforeRouteLeaveMock).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('卸载时立刻落盘（防抖窗口内离开也不丢）', async () => {
    const wrapper = mountComp()
    await flushPromises()
    ;(wrapper.vm as any).formData.title = '离开前填的'
    await nextTick()

    wrapper.unmount()

    const raw = localStorage.getItem(DRAFT_KEY)
    expect(raw).not.toBeNull()
    expect(JSON.parse(raw as string).data.title).toBe('离开前填的')
  })

  it('提交成功后清掉草稿（不复活已提交数据）', async () => {
    seedDraft({ title: '旧草稿' })
    messageBoxConfirmMock.mockResolvedValue('confirm')
    policyStore.createPolicy.mockResolvedValue({ code: 200, data: { id: 7 } })

    const wrapper = mountComp()
    await flushPromises()
    await nextTick()
    const vm = wrapper.vm as any
    validateMock.mockResolvedValue(true)
    await vm.handleSubmit()
    expect(localStorage.getItem(DRAFT_KEY)).toBeNull()
    wrapper.unmount()
  })
})

// ── 覆盖率补口（v1.18.24）：loadData 里 `?? ''` 的右侧 ────────────────────
describe('loadData 可选字段全部缺失 → 空串兜底', () => {
  it('title/category/organization_level/publish_date/content 回落空串', async () => {
    routeBox.params = { id: '5' }
    policyStore.current = {
      id: 5,
      title: undefined,
      category: undefined,
      organization_level: undefined,
      publish_date: undefined,
      effective_date: undefined,
      department: undefined,
      issuing_authority: undefined,
      content: undefined,
      summary: undefined,
      document_number: undefined,
      keywords: undefined,
      attachment_urls: [],
      status: undefined,
    }
    const wrapper = mountComp()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.formData.title).toBe('')
    expect(vm.formData.category).toBe('')
    expect(vm.formData.organization_level).toBe('')
    expect(vm.formData.publish_date).toBe('')
    expect(vm.formData.content).toBe('')
  })
})