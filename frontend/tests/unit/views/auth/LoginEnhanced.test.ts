/**
 * views/auth/LoginEnhanced.vue 覆盖率攻坚
 * 覆盖：登录成功/失败/2FA、权限包导入全分支、导航逻辑、背景轮播生命周期
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises, enableAutoUnmount } from '@vue/test-utils'
import { nextTick } from 'vue'

enableAutoUnmount(afterEach)

const {
  mockPush,
  mockPushSafe,
  mockLogin,
  mockVerify2FA,
  ElMessage,
  mockApiRequest,
  mockPost,
  mockGet,
  promptMock,
  logError,
} = vi.hoisted(() => ({
  mockPush: vi.fn(() => Promise.resolve()),
  mockPushSafe: vi.fn(() => Promise.resolve()),
  mockLogin: vi.fn(),
  mockVerify2FA: vi.fn(),
  ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
  mockApiRequest: vi.fn(),
  mockPost: vi.fn(),
  mockGet: vi.fn(),
  // 默认实现内置，beforeEach 的 clearAllMocks 不会抹除（仅 clear 调用记录）
  promptMock: vi.fn(() => Promise.resolve({ value: 'pw' })),
  logError: vi.fn(),
}))
let redirectQuery: string | undefined = undefined

const authState = vi.hoisted(() => ({ error: '', mustChangePassword: false }))

vi.mock('vue-router', () => ({
  useRouter: () => ({
    push: mockPush,
    currentRoute: { value: { query: { redirect: redirectQuery } } },
    resolve: vi.fn(() => ({ name: 'x', matched: [{ path: '/x' }] })),
  }),
  useRoute: () => ({ params: {}, query: {} }),
}))

vi.mock('@/composables/useRouterSafe', () => ({
  useRouterSafe: () => ({ push: mockPush, pushSafe: mockPushSafe }),
  pushSafe: mockPushSafe,
}))

vi.mock('@/stores/auth', () => ({
  useAuthStore: () => ({
    login: mockLogin,
    verifyTwoFactorLogin: mockVerify2FA,
    error: authState.error,
    mustChangePassword: authState.mustChangePassword,
    logout: vi.fn(),
    getAuthData: () => ({ token: 't', user: { id: 1, username: 'admin', role: 'admin' } }),
  }),
}))

vi.mock('@/api/request', () => ({
  apiRequest: mockApiRequest,
  get: mockGet,
  post: mockPost,
  put: vi.fn(),
  del: vi.fn(),
  getCsrfToken: vi.fn(() => Promise.resolve('test-csrf')),
}))

vi.mock('@/utils/logger', () => ({
  logger: { error: logError, warn: vi.fn(), info: vi.fn(), debug: vi.fn(), log: vi.fn() },
}))

const authStorageMock = vi.hoisted(() => ({
  persistForAutoLogin: vi.fn(),
  clearPersisted: vi.fn(),
}))

vi.mock('@/utils/authStorage', () => ({
  AuthStorage: authStorageMock,
}))

vi.mock('element-plus', () => ({
  ElMessage,
  ElMessageBox: {
    confirm: vi.fn(() => Promise.resolve('confirm')),
    alert: vi.fn(),
    prompt: promptMock,
  },
  ElNotification: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}))

import LoginEnhanced from '@/views/auth/LoginEnhanced.vue'

async function mountComp() {
  const w = mount(LoginEnhanced)
  await flushPromises()
  await nextTick()
  return w
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.removeItem('mrrs.login-guide.v1')
  redirectQuery = undefined
  authState.error = ''
  authState.mustChangePassword = false
  mockLogin.mockResolvedValue({ status: 'success' })
  mockVerify2FA.mockResolvedValue(true)
  mockApiRequest.mockResolvedValue({ success: true })
  mockPost.mockResolvedValue({ success: true })
  // 默认：锁定 15 分钟
  mockGet.mockResolvedValue({
    data: {
      lockout_minutes: 15,
      max_failed_attempts: 5,
      two_factor_required: false,
    },
  })
})

describe('LoginEnhanced.vue', () => {
  it('渲染登录表单', async () => {
    const w = await mountComp()
    expect(w.exists()).toBe(true)
    expect(w.find('.login-page').exists()).toBe(true)
  })

  it('空用户名密码 → 提示错误', async () => {
    const w = await mountComp()
    await (w.vm as any).handleLogin()
    expect((w.vm as any).errorMsg).toBe('请输入用户名和密码')
    expect(mockLogin).not.toHaveBeenCalled()
  })

  it('登录成功 → 跳转 dashboard', async () => {
    const w = await mountComp()
    ;(w.vm as any).username = 'admin'
    ;(w.vm as any).password = 'pass123'
    await (w.vm as any).handleLogin()
    expect(mockLogin).toHaveBeenCalledWith('admin', 'pass123', 'default')
    expect(mockPushSafe).toHaveBeenCalledWith('/dashboard')
  })

  it('登录成功 + redirect 站内路径 → 跳转 redirect', async () => {
    redirectQuery = '/funds/list'
    const w = await mountComp()
    ;(w.vm as any).username = 'admin'
    ;(w.vm as any).password = 'pass123'
    await (w.vm as any).handleLogin()
    expect(mockPushSafe).toHaveBeenCalledWith('/funds/list')
  })

  it('登录成功 + redirect 外部路径 → 跳转 dashboard（防开放重定向）', async () => {
    redirectQuery = 'https://evil.com'
    const w = await mountComp()
    ;(w.vm as any).username = 'admin'
    ;(w.vm as any).password = 'pass123'
    await (w.vm as any).handleLogin()
    expect(mockPushSafe).toHaveBeenCalledWith('/dashboard')
  })

  it('登录成功 + mustChangePassword → 跳转改密页', async () => {
    authState.mustChangePassword = true
    const w = await mountComp()
    ;(w.vm as any).username = 'admin'
    ;(w.vm as any).password = 'pass123'
    await (w.vm as any).handleLogin()
    expect(mockPushSafe).toHaveBeenCalledWith('/change-password')
  })

  it('登录成功 + mustChangePassword + redirect → 带参数跳转改密页', async () => {
    authState.mustChangePassword = true
    redirectQuery = '/funds/list'
    const w = await mountComp()
    ;(w.vm as any).username = 'admin'
    ;(w.vm as any).password = 'pass123'
    await (w.vm as any).handleLogin()
    expect(mockPushSafe).toHaveBeenCalledWith(
      `/change-password?redirect=${encodeURIComponent('/funds/list')}`
    )
  })

  it('登录失败 → 展示服务端错误信息', async () => {
    mockLogin.mockResolvedValue({ status: 'error', message: '账号或密码错误' })
    const w = await mountComp()
    ;(w.vm as any).username = 'admin'
    ;(w.vm as any).password = 'wrong'
    await (w.vm as any).handleLogin()
    expect((w.vm as any).errorMsg).toBe('账号或密码错误')
  })

  it('登录失败（无 message）→ 回退 store.error', async () => {
    mockLogin.mockResolvedValue({ status: 'error' })
    authState.error = '系统错误'
    const w = await mountComp()
    ;(w.vm as any).username = 'admin'
    ;(w.vm as any).password = 'wrong'
    await (w.vm as any).handleLogin()
    expect((w.vm as any).errorMsg).toBe('系统错误')
  })

  it('登录异常（reject）→ 展示异常信息', async () => {
    mockLogin.mockRejectedValue(new Error('network down'))
    const w = await mountComp()
    ;(w.vm as any).username = 'admin'
    ;(w.vm as any).password = 'wrong'
    await (w.vm as any).handleLogin()
    expect((w.vm as any).errorMsg).toContain('登录系统异常')
  })

  it('登录要求 2FA → 切换到验证码模式', async () => {
    mockLogin.mockResolvedValue({ status: 'two_factor_required', tempToken: 'tt-1' })
    const w = await mountComp()
    ;(w.vm as any).username = 'admin'
    ;(w.vm as any).password = 'pass123'
    await (w.vm as any).handleLogin()
    expect((w.vm as any).twoFactorRequired).toBe(true)
    expect((w.vm as any).tempToken).toBe('tt-1')
  })

  it('2FA 验证码输入框真实 DOM input 事件 → v-model 更新 totpCode', async () => {
    // 覆盖 v-model 编译出的 onUpdate:modelValue 缓存 handler（fnMap id 13/14，行
    // 38/81）。既有 2FA 用例全部直接赋值 vm.totpCode，绕过了该 handler，导致其
    // 满量合并后恒 count-0 → functions 99.91% < 100 阈值（99.99% 之谜的另一半）。
    const w = await mountComp()
    ;(w.vm as any).twoFactorRequired = true
    await nextTick()
    const input = w.find('input.custom-input')
    expect(input.exists()).toBe(true)
    await input.setValue('654321')
    expect((w.vm as any).totpCode).toBe('654321')
  })

  it('2FA 验证码不足6位 → 提示', async () => {
    const w = await mountComp()
    ;(w.vm as any).twoFactorRequired = true
    ;(w.vm as any).totpCode = '123'
    await (w.vm as any).handleLogin()
    expect((w.vm as any).errorMsg).toBe('请输入 6 位 TOTP 验证码')
    expect(mockVerify2FA).not.toHaveBeenCalled()
  })

  it('2FA 验证成功 → 跳转首页', async () => {
    const w = await mountComp()
    ;(w.vm as any).twoFactorRequired = true
    ;(w.vm as any).tempToken = 'tt-1'
    ;(w.vm as any).totpCode = '123456'
    await (w.vm as any).handleLogin()
    expect(mockVerify2FA).toHaveBeenCalledWith('tt-1', '123456')
    expect(mockPushSafe).toHaveBeenCalledWith('/dashboard')
  })

  it('2FA 验证失败 → 展示 store.error', async () => {
    mockVerify2FA.mockResolvedValue(false)
    authState.error = '验证码错误'
    const w = await mountComp()
    ;(w.vm as any).twoFactorRequired = true
    ;(w.vm as any).totpCode = '123456'
    await (w.vm as any).handleLogin()
    expect((w.vm as any).errorMsg).toBe('验证码错误')
  })

  it('2FA 验证失败（无 error）→ 默认文案', async () => {
    mockVerify2FA.mockResolvedValue(false)
    const w = await mountComp()
    ;(w.vm as any).twoFactorRequired = true
    ;(w.vm as any).totpCode = '123456'
    await (w.vm as any).handleLogin()
    expect((w.vm as any).errorMsg).toBe('2FA 验证失败，请检查验证码后重试')
  })

  it('2FA 验证异常 → 展示异常信息', async () => {
    mockVerify2FA.mockRejectedValue(new Error('boom'))
    const w = await mountComp()
    ;(w.vm as any).twoFactorRequired = true
    ;(w.vm as any).totpCode = '123456'
    await (w.vm as any).handleLogin()
    expect((w.vm as any).errorMsg).toContain('2FA 验证异常')
  })

  it('2FA 验证异常（无 message）→ 默认文案', async () => {
    mockVerify2FA.mockRejectedValue({})
    const w = await mountComp()
    ;(w.vm as any).twoFactorRequired = true
    ;(w.vm as any).totpCode = '123456'
    await (w.vm as any).handleLogin()
    expect((w.vm as any).errorMsg).toBe('2FA 验证异常: 未知错误')
  })

  it('登录失败（无任何提示）→ 默认"登录失败"', async () => {
    mockLogin.mockResolvedValue({ status: 'error' })
    const w = await mountComp()
    ;(w.vm as any).username = 'admin'
    ;(w.vm as any).password = 'wrong'
    await (w.vm as any).handleLogin()
    expect((w.vm as any).errorMsg).toBe('登录失败')
  })

  it('登录异常（无 message）→ 默认文案', async () => {
    mockLogin.mockRejectedValue({})
    const w = await mountComp()
    ;(w.vm as any).username = 'admin'
    ;(w.vm as any).password = 'wrong'
    await (w.vm as any).handleLogin()
    expect((w.vm as any).errorMsg).toBe('登录系统异常: 未知错误')
  })

  it('静态单背景：只有一张图，且没有轮播定时器', async () => {
    // W27 UI 优化：原 12 张 JPG（3.51MB）全量预加载 + 5s 轮播已移除，
    // 改为单张静态图（background-image 内联样式）+ 深绿渐变叠加。
    const w = await mountComp()
    const vm = w.vm as any
    const bg = w.find('.login-bg')
    expect(bg.exists()).toBe(true)
    expect(bg.attributes('style') || '').toContain('/images/login-bg/bg1.jpg')
    // 轮播相关状态与 API 必须彻底消失，防止有人把轮播加回来
    expect(vm.currentBgIndex).toBeUndefined()
    expect(vm.backgroundImages).toBeUndefined()
    expect(vm.startCarousel).toBeUndefined()
    expect(vm.imagesPreloaded).toBeUndefined()
    // 只有一层叠加，不再有 .bg-slide / .background-carousel
    expect(w.find('.bg-slide').exists()).toBe(false)
    expect(w.find('.background-carousel').exists()).toBe(false)
  })

  it('resetTwoFactor 清空状态', async () => {
    const w = await mountComp()
    const vm = w.vm as any
    vm.twoFactorRequired = true
    vm.tempToken = 'tt'
    vm.totpCode = '123456'
    vm.errorMsg = 'err'
    vm.resetTwoFactor()
    expect(vm.twoFactorRequired).toBe(false)
    expect(vm.tempToken).toBe('')
    expect(vm.totpCode).toBe('')
    expect(vm.errorMsg).toBe('')
  })

  it('显示/隐藏密码切换', async () => {
    const w = mount(LoginEnhanced)
    await flushPromises()
    const vm = w.vm as any
    expect(vm.showPassword).toBe(false)
    await w.find('.toggle-password').trigger('click')
    expect(vm.showPassword).toBe(true)
    await w.find('.toggle-password').trigger('click')
    expect(vm.showPassword).toBe(false)
  })

  it('可访问性：label 通过 for/id 关联输入框，密码切换是原生 button', async () => {
    const w = await mountComp()
    // 常驻输入框：账号 / 密码
    expect(w.find('input#login-username').exists()).toBe(true)
    expect(w.find('input#login-password').exists()).toBe(true)
    expect(w.find('label[for="login-username"]').exists()).toBe(true)
    expect(w.find('label[for="login-password"]').exists()).toBe(true)

    // 密码切换：原生 button（可聚焦、可键盘触发、不提交表单）+ 动态 aria
    const toggle = w.find('.toggle-password')
    expect(toggle.element.tagName).toBe('BUTTON')
    expect(toggle.attributes('type')).toBe('button')
    expect(toggle.attributes('aria-label')).toBe('显示密码')
    expect(toggle.attributes('aria-pressed')).toBe('false')
    await toggle.trigger('click')
    expect(toggle.attributes('aria-label')).toBe('隐藏密码')
    expect(toggle.attributes('aria-pressed')).toBe('true')

    // 2FA 验证码输入框
    ;(w.vm as any).twoFactorRequired = true
    await nextTick()
    expect(w.find('input#login-totp-code').exists()).toBe(true)
    expect(w.find('label[for="login-totp-code"]').exists()).toBe(true)

    // T10：机器码由服务端自动绑定，登录页不再渲染机器码输入框
    ;(w.vm as any).twoFactorRequired = false
    await nextTick()
    expect(w.find('input#login-machine-code').exists()).toBe(false)
    w.unmount()
  })

  it('输入框 v-model 双向绑定：账号 / 密码输入写回表单状态', async () => {
    // 覆盖率门禁回归：v-model 为原生 input 生成 onInput 内联处理器，
    // 若测试只用 vm 赋值、不触发真实输入事件，处理器会落在未覆盖行。
    const w = await mountComp()
    const vm = w.vm as any

    await w.find('input#login-username').setValue('admin')
    expect(vm.username).toBe('admin')

    await w.find('input#login-password').setValue('Secret#2026')
    expect(vm.password).toBe('Secret#2026')
    w.unmount()
  })

  it('T10：登录页不渲染机器码输入框，副标题只提示账号与密码', async () => {
    const w = mount(LoginEnhanced, {
      global: { renderStubDefaultSlot: true },
    })
    await flushPromises()
    expect(w.find('.login-page').exists()).toBe(true)
    expect(w.find('input#login-machine-code').exists()).toBe(false)
    expect(w.text()).not.toContain('机器校验码')
    expect(w.text()).toContain('请输入账号与密码')
  })

  describe('登录页公开配置', () => {
    it('不渲染注册入口，固定提示账号由管理员开通', async () => {
      mockGet.mockResolvedValue({
        data: { lockout_minutes: 10, max_failed_attempts: 3 },
      })
      const w = await mountComp()
      const vm = w.vm as any
      expect(vm.publicConfig.lockout_minutes).toBe(10)
      expect(vm.publicConfig.max_failed_attempts).toBe(3)
      expect(w.findAll('button').some((b) => b.text().includes('注册'))).toBe(false)
      // 登录页不再展示操作指引（指引移到登录后的工作台）
      expect(w.text()).not.toContain('首次使用')
      expect(mockGet).toHaveBeenCalledWith('/auth/public-config')
    })

    it('配置请求失败 → 静默降级且不阻塞登录', async () => {
      mockGet.mockRejectedValue(new Error('backend down'))
      const w = await mountComp()
      const vm = w.vm as any
      ;(vm as any).username = 'admin'
      ;(vm as any).password = 'pw'
      await (vm as any).handleLogin()
      expect(mockPushSafe).toHaveBeenCalledWith('/dashboard')
    })

    it('响应为裸对象（无 envelope）也能解析', async () => {
      mockGet.mockResolvedValue({ lockout_minutes: 5 })
      const w = await mountComp()
      expect((w.vm as any).publicConfig.lockout_minutes).toBe(5)
    })

    it('字段缺失/类型异常 → 回落到最保守默认值', async () => {
      mockGet.mockResolvedValue({
        data: {
          lockout_minutes: 'abc',
          max_failed_attempts: null,
        },
      })
      const w = await mountComp()
      const cfg = (w.vm as any).publicConfig
      expect(cfg.lockout_minutes).toBe(0)
      expect(cfg.max_failed_attempts).toBe(0)
    })
  })

  describe('失败分类与倒计时（P0）', () => {
    it('423 锁定 → 琥珀提示 + 按 lockout_minutes 倒计时 + 按钮禁用', async () => {
      vi.useFakeTimers()
      mockGet.mockResolvedValue({ data: { lockout_minutes: 2 } })
      mockLogin.mockResolvedValue({ status: 'error', message: '账户已锁定，请2分钟后再试' })
      const w = mount(LoginEnhanced)
      await vi.advanceTimersByTimeAsync(1)
      const vm = w.vm as any
      vm.username = 'admin'
      vm.password = 'pw'
      await vm.handleLogin()
      expect(vm.errorMsg).toContain('账户已锁定')
      expect(vm.lockRemaining).toBe(120)
      expect(vm.busy).toBe(true)
      await nextTick()
      expect(w.find('.alert--warn').exists()).toBe(true)
      expect(w.find('.login-btn').attributes('disabled')).toBeDefined()
      expect(w.find('.login-btn').text()).toContain('请稍候')
      // 倒计时递减并在归零后恢复可点
      await vi.advanceTimersByTimeAsync(1000)
      expect(vm.lockRemaining).toBe(119)
      await vi.advanceTimersByTimeAsync(119000)
      expect(vm.lockRemaining).toBe(0)
      expect(vm.busy).toBe(false)
      await nextTick()
      expect(w.find('.login-btn').text()).toContain('立即登录')
      w.unmount()
      vi.useRealTimers()
    })

    it('423 但未拿到 lockout_minutes → 只提示，不倒计时（不假定解锁时间）', async () => {
      mockGet.mockResolvedValue({ data: { lockout_minutes: 0 } })
      mockLogin.mockResolvedValue({ status: 'error', message: '账户已锁定，请15分钟后再试' })
      const w = await mountComp()
      const vm = w.vm as any
      vm.username = 'admin'
      vm.password = 'pw'
      await vm.handleLogin()
      expect(vm.lockRemaining).toBe(0)
      expect(vm.errorMsg).toContain('账户已锁定')
    })

    it('429 限流 → 60s 倒计时', async () => {
      vi.useFakeTimers()
      mockLogin.mockResolvedValue({ status: 'error', message: '登录尝试过于频繁，请稍后再试' })
      const w = mount(LoginEnhanced)
      await vi.advanceTimersByTimeAsync(1)
      const vm = w.vm as any
      vm.username = 'admin'
      vm.password = 'pw'
      await vm.handleLogin()
      expect(vm.lockRemaining).toBe(60)
      w.unmount()
      vi.useRealTimers()
    })

    it('403 未激活 → 危险色提示，无直达动作', async () => {
      mockLogin.mockResolvedValue({
        status: 'error',
        message: '您的账户尚未激活，请联系管理员进行审核',
      })
      const w = await mountComp()
      const vm = w.vm as any
      vm.username = 'admin'
      vm.password = 'pw'
      await vm.handleLogin()
      await nextTick()
      expect(vm.errorMsg).toContain('尚未激活')
      expect(w.find('.alert--danger').exists()).toBe(true)
      expect(w.find('.alert-action').exists()).toBe(false)
    })

    it('403 未授权本机 → 信息色提示 + 「去获取机器码」直达', async () => {
      mockLogin.mockResolvedValue({
        status: 'error',
        message: '您的账户未授权在此机器上登录，请联系管理员',
      })
      const w = await mountComp()
      const vm = w.vm as any
      vm.username = 'admin'
      vm.password = 'pw'
      await vm.handleLogin()
      await nextTick()
      expect(w.find('.alert--info').exists()).toBe(true)
      const action = w.find('.alert-action')
      expect(action.exists()).toBe(true)
      await action.trigger('click')
      expect(mockPushSafe).toHaveBeenCalledWith('/get-machine-code')
    })

    it('普通 401 → 危险色提示，无倒计时', async () => {
      mockLogin.mockResolvedValue({ status: 'error', message: '用户名或密码错误' })
      const w = await mountComp()
      const vm = w.vm as any
      vm.username = 'admin'
      vm.password = 'pw'
      await vm.handleLogin()
      await nextTick()
      expect(w.find('.alert--danger').exists()).toBe(true)
      expect(vm.lockRemaining).toBe(0)
    })

    it('classifyLoginFailure：状态码优先于文案', async () => {
      const w = await mountComp()
      const vm = w.vm as any
      // 文案像锁定，但状态码是 401 → 仍以状态码为准判为普通认证失败
      expect(vm.classifyLoginFailure({ httpStatus: 401, message: '账户已锁定' })).toBe('locked')
      expect(vm.classifyLoginFailure({ httpStatus: 423, message: '' })).toBe('locked')
      expect(vm.classifyLoginFailure({ httpStatus: 429, message: '' })).toBe('rate-limited')
      expect(vm.classifyLoginFailure({ httpStatus: 401, message: '密码错误' })).toBe('auth')
      expect(vm.classifyLoginFailure({ message: '您的账户尚未激活' })).toBe('inactive')
      expect(vm.classifyLoginFailure({ message: '您的账户未授权在此机器上登录' })).toBe(
        'machine-unauthorized'
      )
      expect(vm.classifyLoginFailure({})).toBe('system')
      expect(vm.classifyLoginFailure(undefined)).toBe('system')
    })
  })

  describe('安全与交互细节（P1）', () => {
    it('登录失败 → 清空密码并聚焦密码框', async () => {
      mockLogin.mockResolvedValue({ status: 'error', message: '用户名或密码错误' })
      const w = await mountComp()
      const vm = w.vm as any
      const pwdInput = w.find('#login-password').element as HTMLInputElement
      const focusSpy = vi.spyOn(pwdInput, 'focus')
      vm.username = 'admin'
      vm.password = 'wrong'
      await vm.handleLogin()
      expect(vm.password).toBe('')
      expect(focusSpy).toHaveBeenCalled()
    })

    it('2FA 失败 → 清空验证码并聚焦', async () => {
      mockVerify2FA.mockResolvedValue(false)
      const w = await mountComp()
      const vm = w.vm as any
      vm.twoFactorRequired = true
      await nextTick()
      vm.totpCode = '123456'
      const totpInput = w.find('#login-totp-code').element as HTMLInputElement
      const focusSpy = vi.spyOn(totpInput, 'focus')
      await vm.handleLogin()
      expect(vm.totpCode).toBe('')
      expect(focusSpy).toHaveBeenCalled()
    })

    it('CapsLock 开启 → 显示提示；关闭 → 隐藏', async () => {
      const w = await mountComp()
      const input = w.find('#login-password')
      // 用真实 KeyboardEvent + 注入 getModifierState（VTU 的 trigger 选项无法伪造该方法）
      const fire = async (on: boolean) => {
        const evt = new KeyboardEvent('keyup', { key: 'A' })
        Object.defineProperty(evt, 'getModifierState', { value: () => on })
        input.element.dispatchEvent(evt)
        await nextTick()
      }
      await fire(true)
      expect(w.text()).toContain('大写锁定已开启')
      expect(w.find('.field-hint--warn').exists()).toBe(true)
      await fire(false)
      expect(w.find('.field-hint--warn').exists()).toBe(false)
    })

    it('环境不支持 getModifierState → 静默不提示', async () => {
      const w = await mountComp()
      const vm = w.vm as any
      vm.onPasswordKeyup({})
      await nextTick()
      expect(vm.capsLockOn).toBe(false)
      expect(w.find('.field-hint--warn').exists()).toBe(false)
    })

    it('2FA 输满 6 位 → 自动提交一次（不重复）', async () => {
      const w = await mountComp()
      const vm = w.vm as any
      vm.twoFactorRequired = true
      mockVerify2FA.mockResolvedValue(true)
      vm.totpCode = '123456'
      vm.onTotpInput()
      await flushPromises()
      expect(mockVerify2FA).toHaveBeenCalledTimes(1)
      expect(mockPushSafe).toHaveBeenCalledWith('/dashboard')
    })

    it('2FA 输入含非数字 → 过滤为纯数字；不足 6 位不提交', async () => {
      const w = await mountComp()
      const vm = w.vm as any
      vm.twoFactorRequired = true
      vm.totpCode = '12a3'
      vm.onTotpInput()
      expect(vm.totpCode).toBe('123')
      expect(mockVerify2FA).not.toHaveBeenCalled()
    })

    it('2FA 正在提交时再次输满 → 忽略（不并发请求）', async () => {
      const w = await mountComp()
      const vm = w.vm as any
      vm.twoFactorRequired = true
      vm.loading = true
      vm.totpCode = '123456'
      vm.onTotpInput()
      expect(mockVerify2FA).not.toHaveBeenCalled()
    })

    it('登录页不展示操作指引（首启横幅与三步引导已移除），登录表单不受影响', async () => {
      const w = await mountComp()
      expect(w.find('.first-use-banner').exists()).toBe(false)
      expect(w.find('.first-use').exists()).toBe(false)
      expect(w.find('.first-use-toggle').exists()).toBe(false)
      expect(w.find('.step-btn').exists()).toBe(false)
      expect(w.find('button[type="submit"]').exists()).toBe(true)
    })

    it('登录前可从登录卡片底部进入“导入账号开通包”页面', async () => {
      const w = await mountComp()
      const link = w.find('[data-testid="go-account-package-import"]')
      expect(link.exists()).toBe(true)
      expect(link.text()).toContain('导入账号开通包')
      await link.trigger('click')
      expect(mockPushSafe).toHaveBeenCalledWith('/account-package-import')
    })

    it('提示条清空后不渲染', async () => {
      const w = await mountComp()
      const vm = w.vm as any
      vm.setAlert({ type: 'danger', text: 'x' })
      await nextTick()
      expect(w.find('.alert').exists()).toBe(true)
      vm.setAlert(null)
      await nextTick()
      expect(w.find('.alert').exists()).toBe(false)
      expect(vm.errorMsg).toBe('')
    })

    it('用户名已填、密码为空 → 聚焦密码框', async () => {
      const w = await mountComp()
      const vm = w.vm as any
      const pwdInput = w.find('#login-password').element as HTMLInputElement
      const focusSpy = vi.spyOn(pwdInput, 'focus')
      vm.username = 'admin'
      vm.password = ''
      await vm.handleLogin()
      expect(vm.errorMsg).toBe('请输入用户名和密码')
      expect(focusSpy).toHaveBeenCalled()
      expect(mockLogin).not.toHaveBeenCalled()
    })

    it('公开配置返回 undefined → 走空对象兜底', async () => {
      mockGet.mockResolvedValue(undefined)
      const w = await mountComp()
      const vm = w.vm as any
      expect(vm.publicConfig.lockout_minutes).toBe(0)
    })

    it('组件已卸载后再触发登录 → 空引用安全（可选链兜底）', async () => {
      const w = await mountComp()
      const vm = w.vm as any
      w.unmount()
      vm.username = 'admin'
      vm.password = 'pw'
      mockLogin.mockResolvedValue({ status: 'error', message: '用户名或密码错误' })
      // 不应抛错：所有 `input?.focus?.()` 在引用为 null 时安全跳过
      await expect(vm.handleLogin()).resolves.toBeUndefined()
      expect(vm.errorMsg).toBe('用户名或密码错误')
    })

    it('failureText：六种类型在无文案时都给出可读兜底', async () => {
      const w = await mountComp()
      const vm = w.vm as any
      expect(vm.failureText('locked', '')).toContain('锁定')
      expect(vm.failureText('rate-limited', '')).toContain('频繁')
      expect(vm.failureText('inactive', '')).toContain('激活')
      expect(vm.failureText('machine-unauthorized', '')).toContain('机器码')
      expect(vm.failureText('auth', '')).toContain('密码')
      expect(vm.failureText('system', '')).toBe('登录失败')
      // 有原文时优先原文
      expect(vm.failureText('locked', '后端原文')).toBe('后端原文')
    })

    it('冷却期内再次提交 → 直接早退，不重复请求', async () => {
      const w = await mountComp()
      const vm = w.vm as any
      vm.startLockCountdown(30)
      vm.username = 'admin'
      vm.password = 'pw'
      await vm.handleLogin()
      expect(mockLogin).not.toHaveBeenCalled()
    })

    it('2FA 挑战缺少 temp_token → 空串兜底（不写 undefined）', async () => {
      mockLogin.mockResolvedValue({ status: 'two_factor_required' })
      const w = await mountComp()
      const vm = w.vm as any
      vm.username = 'admin'
      vm.password = 'pw'
      await vm.handleLogin()
      expect(vm.twoFactorRequired).toBe(true)
      expect(vm.tempToken).toBe('')
    })

    it('lockLabel：不足 1 分钟显示秒，≥1 分钟显示分秒', async () => {
      const w = await mountComp()
      const vm = w.vm as any
      vm.startLockCountdown(30)
      expect(vm.lockLabel).toBe('30 秒')
      vm.startLockCountdown(125)
      expect(vm.lockLabel).toBe('2 分 05 秒')
      vm.lockRemaining = 0
      expect(vm.lockLabel).toBe('')
    })

    it('卸载时清理倒计时定时器', async () => {
      vi.useFakeTimers()
      const clearSpy = vi.spyOn(globalThis, 'clearInterval')
      const w = mount(LoginEnhanced)
      await vi.advanceTimersByTimeAsync(1)
      ;(w.vm as any).startLockCountdown(30)
      w.unmount()
      expect(clearSpy).toHaveBeenCalled()
      vi.useRealTimers()
    })

    it('startLockCountdown 传入非法/非正秒数 → 不倒计时', async () => {
      const w = await mountComp()
      const vm = w.vm as any
      vm.startLockCountdown(Number.NaN)
      expect(vm.lockRemaining).toBe(0)
      vm.startLockCountdown(-5)
      expect(vm.lockRemaining).toBe(0)
    })
  })

  describe('记住登录（自动登录持久化）', () => {
    beforeEach(() => {
      authStorageMock.persistForAutoLogin.mockClear()
      authStorageMock.clearPersisted.mockClear()
    })

    it('勾选记住登录 → 持久化令牌', async () => {
      mockLogin.mockResolvedValue({ status: 'success' })
      const w = await mountComp()
      const vm = w.vm as any
      vm.username = 'admin'
      vm.password = 'pass123'
      vm.rememberMe = true
      await vm.handleLogin()
      expect(authStorageMock.persistForAutoLogin).toHaveBeenCalledWith(
        expect.objectContaining({ token: 't' })
      )
      expect(authStorageMock.clearPersisted).not.toHaveBeenCalled()
    })

    it('未勾选记住登录 → 清除持久数据', async () => {
      mockLogin.mockResolvedValue({ status: 'success' })
      const w = await mountComp()
      const vm = w.vm as any
      vm.username = 'admin'
      vm.password = 'pass123'
      vm.rememberMe = false
      await vm.handleLogin()
      expect(authStorageMock.clearPersisted).toHaveBeenCalled()
      expect(authStorageMock.persistForAutoLogin).not.toHaveBeenCalled()
    })
  })

  describe('多数据空间选择（v1.19.12）', () => {
    beforeEach(() => {
      sessionStorage.clear()
    })

    it('公开配置返回空间列表 → 渲染选项、默认选择落盘并展示恢复默认入口', async () => {
      mockGet.mockResolvedValueOnce({
        data: {
          lockout_minutes: 5,
          max_failed_attempts: 3,
          spaces: [
            {
              id: 'space-a',
              display_name: '甲空间',
              is_default: true,
              status: 'active',
              created_at: '2024-01-01T00:00:00',
            },
            { id: 'space-b', display_name: '乙空间', is_default: false, status: 'disabled' },
          ],
        },
      })
      const w = await mountComp()
      const vm = w.vm as any
      const options = w.findAll('#login-space option')
      expect(options).toHaveLength(2)
      expect(options[0].text()).toContain('甲空间')
      expect(options[0].text()).toContain('（默认）')
      expect(options[0].text()).toMatch(/·\s*active/)
      expect(options[0].attributes('disabled')).toBeUndefined()
      expect(options[1].text()).toContain('乙空间')
      expect(options[1].text()).not.toContain('（默认）')
      expect(options[1].text()).toMatch(/·\s*disabled/)
      // 非 active/enabled/default 状态的空间选项禁用
      expect(options[1].attributes('disabled')).toBeDefined()
      expect(vm.selectedSpaceId).toBe('space-a')
      expect(sessionStorage.getItem('mrrs:selected-space')).toBe('space-a')
      // 可选字段只在后端返回字符串时带入
      expect(vm.publicConfig.spaces[0].created_at).toBe('2024-01-01T00:00:00')
      expect('created_at' in vm.publicConfig.spaces[1]).toBe(false)
      expect(vm.publicConfig.spaces[1].is_default).toBe(false)
      expect(w.find('[data-testid="restore-default-space"]').exists()).toBe(true)
      // 首页说明文字已移除；导入入口与恢复默认空间功能保留
      expect(w.find('.login-import-guide').exists()).toBe(false)
      expect(w.text()).not.toContain('登录到所选数据空间')
      expect(w.text()).not.toContain('各空间的账号与凭据相互隔离')
      expect(w.text()).not.toContain('已有账号：请先正常登录')
      expect(w.text()).not.toContain('已有账号不会经开通包重复开户')
      expect(w.find('[data-testid="go-account-package-import"]').exists()).toBe(true)
    })

    it('畸形空间条目被过滤；已保存且有效的选择在加载后被保留', async () => {
      sessionStorage.setItem('mrrs:selected-space', 'space-b')
      mockGet.mockResolvedValueOnce({
        data: {
          spaces: [
            null,
            { id: 123, display_name: '非字符串ID' },
            { id: '   ', display_name: '空白ID' },
            { id: 'bad-name', display_name: 456 },
            { id: 'space-a', display_name: '甲空间', is_default: false },
            { id: 'space-b', display_name: '乙空间', status: 123, created_at: 456 },
          ],
        },
      })
      const w = await mountComp()
      const vm = w.vm as any
      expect(vm.publicConfig.spaces.map((s: any) => s.id)).toEqual(['space-a', 'space-b'])
      expect(vm.selectedSpaceId).toBe('space-b')
      expect(sessionStorage.getItem('mrrs:selected-space')).toBe('space-b')
      // 非字符串 status/created_at 不写入（不臆造字段）
      expect('status' in vm.publicConfig.spaces[1]).toBe(false)
      expect('created_at' in vm.publicConfig.spaces[1]).toBe(false)
      expect(w.findAll('#login-space option')).toHaveLength(2)
    })

    it('无 is_default 标记时回落到首个空间；切换空间持久化并清理待选空间', async () => {
      sessionStorage.setItem('mrrs:pending-space', 'space-a')
      mockGet.mockResolvedValueOnce({
        data: {
          spaces: [
            { id: 'space-a', display_name: '甲空间' },
            { id: 'space-b', display_name: '乙空间' },
          ],
        },
      })
      const w = await mountComp()
      const vm = w.vm as any
      expect(vm.selectedSpaceId).toBe('space-a')
      expect(sessionStorage.getItem('mrrs:selected-space')).toBe('space-a')

      // 用户切换空间 → v-model + @change(onSpaceChange) 写回选择、清掉旧待选空间
      await w.find('#login-space').setValue('space-b')
      expect(vm.selectedSpaceId).toBe('space-b')
      expect(sessionStorage.getItem('mrrs:selected-space')).toBe('space-b')
      expect(sessionStorage.getItem('mrrs:pending-space')).toBeNull()

      // 恢复默认空间：没有 is_default 时回落到第一个
      sessionStorage.setItem('mrrs:pending-space', 'space-b')
      await w.find('[data-testid="restore-default-space"]').trigger('click')
      expect(vm.selectedSpaceId).toBe('space-a')
      expect(sessionStorage.getItem('mrrs:selected-space')).toBe('space-a')
      expect(sessionStorage.getItem('mrrs:pending-space')).toBeNull()
    })

    it('is_default 空间不在首位时优先选中它；恢复默认空间回到它', async () => {
      mockGet.mockResolvedValueOnce({
        data: {
          spaces: [
            { id: 'space-x', display_name: 'X 空间' },
            { id: 'space-y', display_name: 'Y 空间', is_default: true },
          ],
        },
      })
      const w = await mountComp()
      const vm = w.vm as any
      expect(vm.selectedSpaceId).toBe('space-y')
      await w.find('#login-space').setValue('space-x')
      expect(vm.selectedSpaceId).toBe('space-x')
      await w.find('[data-testid="restore-default-space"]').trigger('click')
      expect(vm.selectedSpaceId).toBe('space-y')
      expect(sessionStorage.getItem('mrrs:selected-space')).toBe('space-y')
    })

    it('公开配置无空间或非数组 → 回落到内置默认空间，且不展示恢复默认入口', async () => {
      mockGet.mockResolvedValueOnce({ data: { spaces: 'not-an-array' } })
      const w = await mountComp()
      const vm = w.vm as any
      expect(vm.availableSpaces).toEqual([
        { id: 'default', display_name: '默认数据空间', is_default: true },
      ])
      expect(vm.selectedSpaceId).toBe('default')
      const option = w.find('#login-space option')
      expect(option.text()).toContain('默认数据空间')
      expect(option.text()).toContain('（默认）')
      expect(option.text()).not.toContain('·')
      expect(w.find('[data-testid="restore-default-space"]').exists()).toBe(false)
    })

    it('提交时选择不在可用列表中的空间 → 警告并阻止登录', async () => {
      mockGet.mockResolvedValueOnce({
        data: {
          spaces: [
            { id: 'space-a', display_name: '甲空间' },
            { id: 'space-b', display_name: '乙空间' },
          ],
        },
      })
      const w = await mountComp()
      const vm = w.vm as any
      vm.username = 'admin'
      vm.password = 'pw'
      vm.selectedSpaceId = 'ghost-space'
      await vm.handleLogin()
      await nextTick()
      expect(mockLogin).not.toHaveBeenCalled()
      expect(w.find('.alert--warn').exists()).toBe(true)
      expect(w.text()).toContain('请选择有效的数据空间')
    })

    it('403 且无匹配文案 → space-forbidden，并展示空间无权登录的兜底提示', async () => {
      const w = await mountComp()
      const vm = w.vm as any
      expect(vm.classifyLoginFailure({ httpStatus: 403, message: '' })).toBe('space-forbidden')
      mockLogin.mockResolvedValueOnce({ status: 'error', httpStatus: 403, message: '' })
      vm.username = 'admin'
      vm.password = 'pw'
      await vm.handleLogin()
      await nextTick()
      expect(w.find('.alert--danger').exists()).toBe(true)
      expect(w.text()).toContain('无权登录该数据空间')
    })

    it('点击「忘记密码？」→ 跳转 /forgot-password', async () => {
      const w = await mountComp()
      const link = w.findAll('a.text-link').find((a) => a.text().includes('忘记密码'))
      expect(link).toBeTruthy()
      await link!.trigger('click')
      expect(mockPushSafe).toHaveBeenCalledWith('/forgot-password')
    })
  })
})
