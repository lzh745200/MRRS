import { describe, it, expect, beforeEach, vi } from 'vitest'

const mockApiRequest = vi.fn()
const mockSetCachedToken = vi.fn()
const mockPrefetchCsrf = vi.fn(() => Promise.resolve())
const mockGetCurrentUser = vi.fn()
const mockVerifyLoginTwoFactor = vi.fn()
const mockEnterSpace = vi.fn()
const mockAuthStorageGetToken = vi.fn()
const mockAuthStorageGetUser = vi.fn()
const mockAuthStorageSetAuthData = vi.fn()
const mockAuthStorageSetUser = vi.fn()
const mockAuthStorageClear = vi.fn()
const mockFetchMenus = vi.fn()
const mockUseMenuStore = vi.fn()

vi.mock('@/api/request', () => ({
  apiRequest: (...args: any[]) => mockApiRequest(...args),
  _setCachedToken: (...args: any[]) => mockSetCachedToken(...args),
  prefetchCsrfToken: () => mockPrefetchCsrf(),
  getCsrfToken: vi.fn(() => Promise.resolve('test-csrf')),
}))

vi.mock('@/api/queries/user', () => ({
  getCurrentUser: (...args: any[]) => mockGetCurrentUser(...args),
}))

vi.mock('@/api/twoFactor', () => ({
  verifyLoginTwoFactor: (...args: any[]) => mockVerifyLoginTwoFactor(...args),
}))

vi.mock('@/api/spaces', () => ({
  enterSpace: (...args: any[]) => mockEnterSpace(...args),
}))

vi.mock('@/utils/authStorage', () => ({
  AuthStorage: {
    getToken: () => mockAuthStorageGetToken(),
    getUser: () => mockAuthStorageGetUser(),
    getRefreshToken: () => '',
    setAuthData: (...args: any[]) => mockAuthStorageSetAuthData(...args),
    setUser: (...args: any[]) => mockAuthStorageSetUser(...args),
    clear: (...args: any[]) => mockAuthStorageClear(...args),
    clearSession: vi.fn(),
    // 锁屏标记（AuthStorage.setLocked / clearLock，06a9e994 起 login 与 lockSession 会调用）。
    // 真实实现经 safeSetItem/safeRemoveItem 吞掉存储异常，mock 必须保持同一契约，
    // 否则「storage 抛异常仍静默」的用例会被 mock 的裸调用打破。
    setLocked: () => {
      try {
        localStorage.setItem('auto_lock_active', '1')
      } catch {
        /* storage denied */
      }
      try {
        sessionStorage.setItem('auto_lock_active', '1')
      } catch {
        /* storage denied */
      }
    },
    clearLock: () => {
      try {
        localStorage.removeItem('auto_lock_active')
      } catch {
        /* storage denied */
      }
      try {
        sessionStorage.removeItem('auto_lock_active')
      } catch {
        /* storage denied */
      }
    },
    isLocked: () =>
      localStorage.getItem('auto_lock_active') === '1' ||
      sessionStorage.getItem('auto_lock_active') === '1',
  },
}))

vi.mock('@/utils/roleAccess', () => ({
  ADMIN_ROLES: ['admin', 'superuser'],
  normalizeRole: (role?: string | null) => {
    if (!role) return 'user'
    const r = role.toLowerCase()
    return ['approval_leader', 'manager'].includes(r) ? 'admin' : r === 'operator' ? 'user' : r
  },
}))

vi.mock('@/stores/menu', () => ({
  useMenuStore: () => mockUseMenuStore(),
}))

import { setActivePinia, createPinia } from 'pinia'
import { useAuthStore } from '@/stores/auth'

describe('useAuthStore', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    sessionStorage.clear()
    mockAuthStorageGetToken.mockReturnValue('')
    mockAuthStorageGetUser.mockReturnValue(null)
    mockPrefetchCsrf.mockResolvedValue(undefined)
    mockFetchMenus.mockResolvedValue(undefined)
    mockUseMenuStore.mockReturnValue({ fetchMenus: mockFetchMenus })
    setActivePinia(createPinia())
  })

  it('isAuthenticated=false 当 token 为空', () => {
    const store = useAuthStore()
    expect(store.isAuthenticated).toBe(false)
  })

  it('isAuthenticated=true 当 token 非空', () => {
    mockAuthStorageGetToken.mockReturnValue('abc123')
    setActivePinia(createPinia())
    const store = useAuthStore()
    expect(store.isAuthenticated).toBe(true)
  })

  it('isAdmin=true 当 user.is_superuser=true', () => {
    mockAuthStorageGetUser.mockReturnValue({ id: 1, is_superuser: true })
    setActivePinia(createPinia())
    const store = useAuthStore()
    expect(store.isAdmin).toBe(true)
  })

  it('isAdmin=true 当 user.role 在 ADMIN_ROLES', () => {
    mockAuthStorageGetUser.mockReturnValue({ id: 1, role: 'admin' })
    setActivePinia(createPinia())
    const store = useAuthStore()
    expect(store.isAdmin).toBe(true)
  })

  it('isAdmin=false 当 user.role 不在 ADMIN_ROLES 且非 superuser', () => {
    mockAuthStorageGetUser.mockReturnValue({ id: 1, role: 'user' })
    setActivePinia(createPinia())
    const store = useAuthStore()
    expect(store.isAdmin).toBe(false)
  })

  it('isAdmin=false 当 user 缺少 role 字段', () => {
    mockAuthStorageGetUser.mockReturnValue({ id: 1 })
    setActivePinia(createPinia())
    const store = useAuthStore()
    expect(store.isAdmin).toBe(false)
  })

  it('isAdmin=false 当无 user 信息', () => {
    const store = useAuthStore()
    expect(store.isAdmin).toBe(false)
    expect(store.canViewDeleted).toBe(false)
  })

  it('canViewDeleted=true 当 is_superuser', () => {
    mockAuthStorageGetUser.mockReturnValue({ id: 1, is_superuser: true })
    setActivePinia(createPinia())
    const store = useAuthStore()
    expect(store.canViewDeleted).toBe(true)
  })

  it('canViewDeleted=true 当 role 在 ADMIN_ROLES', () => {
    mockAuthStorageGetUser.mockReturnValue({ id: 1, role: 'admin' })
    setActivePinia(createPinia())
    const store = useAuthStore()
    expect(store.canViewDeleted).toBe(true)
  })

  it('canViewDeleted=false 其他角色', () => {
    mockAuthStorageGetUser.mockReturnValue({ id: 1, role: 'manager' })
    setActivePinia(createPinia())
    const store = useAuthStore()
    expect(store.canViewDeleted).toBe(false)
  })

  it('canViewDeleted=false 当 user 缺少 role 字段', () => {
    mockAuthStorageGetUser.mockReturnValue({ id: 1 })
    setActivePinia(createPinia())
    const store = useAuthStore()
    expect(store.canViewDeleted).toBe(false)
  })

  it('mustChangePassword 默认为 false', () => {
    const store = useAuthStore()
    expect(store.mustChangePassword).toBe(false)
  })

  it('mustChangePassword=true 当 user.must_change_password=true', () => {
    mockAuthStorageGetUser.mockReturnValue({ id: 1, must_change_password: true })
    setActivePinia(createPinia())
    const store = useAuthStore()
    expect(store.mustChangePassword).toBe(true)
  })

  describe('modulePermissions', () => {
    it('普通用户按权限字符串解析 view/edit 映射', () => {
      mockAuthStorageGetUser.mockReturnValue({
        id: 1,
        role: 'user',
        permissions: [
          'village:read',
          'village:write',
          'schools:delete',
          'projects:manage_roles',
          'bad',
        ],
      })
      setActivePinia(createPinia())
      const store = useAuthStore()
      expect(store.modulePermissions.village).toEqual({ view: true, edit: true })
      expect(store.modulePermissions.schools).toEqual({ view: false, edit: true })
      expect(store.modulePermissions.projects).toEqual({ view: false, edit: true })
      expect(store.modulePermissions.unknown).toBeUndefined()
    })

    it('无权限时返回空映射', () => {
      mockAuthStorageGetUser.mockReturnValue({ id: 1, role: 'user', permissions: [] })
      setActivePinia(createPinia())
      const store = useAuthStore()
      expect(store.modulePermissions.anything).toBeUndefined()
    })

    it('is_superuser 返回全权限 Proxy', () => {
      mockAuthStorageGetUser.mockReturnValue({ id: 1, is_superuser: true })
      setActivePinia(createPinia())
      const store = useAuthStore()
      const p = store.modulePermissions as any
      expect(p.anyModule.view).toBe(true)
      expect(p.anyModule.edit).toBe(true)
      expect(p.then).toBeUndefined()
      expect(p.toJSON).toBeUndefined()
      expect('foo' in p).toBe(true)
    })

    it('role=super_admin 返回全权限 Proxy', () => {
      mockAuthStorageGetUser.mockReturnValue({ id: 1, role: 'super_admin' })
      setActivePinia(createPinia())
      const store = useAuthStore()
      const p = store.modulePermissions as any
      expect(p.x.view).toBe(true)
      expect(p.x.edit).toBe(true)
    })
  })

  describe('login', () => {
    const successPayload = {
      code: 200,
      // 真实后端信封：refresh_token 在顶层，data 内只有 access_token/user
      refresh_token: 'ref456',
      data: {
        access_token: 'tok123',
        token_type: 'bearer',
        user: { id: 1, username: 'alice' },
      },
    }

    it('登录成功时返回 success 并持久化 token', async () => {
      mockApiRequest.mockResolvedValueOnce(successPayload)
      const store = useAuthStore()
      const result = await store.login('alice', 'pwd')
      expect(result.status).toBe('success')
      expect(store.token).toBe('tok123')
      expect(store.user?.username).toBe('alice')
      expect(mockSetCachedToken).toHaveBeenCalledWith('tok123')
      expect(mockAuthStorageSetAuthData).toHaveBeenCalled()
      expect(mockUseMenuStore).toHaveBeenCalled()
    })

    it('首登成功挂起首用指引；已完成用户不重复挂起', async () => {
      mockApiRequest.mockResolvedValueOnce({ ...successPayload, is_first_login: true })
      const store = useAuthStore()
      await store.login('alice', 'pwd')
      expect(sessionStorage.getItem('mrrs.first-use-guide.pending')).toBe('1')

      sessionStorage.clear()
      localStorage.setItem('mrrs.first-use-guide.v1.1', 'done')
      mockApiRequest.mockResolvedValueOnce({ ...successPayload, is_first_login: true })
      await store.login('alice', 'pwd')
      expect(sessionStorage.getItem('mrrs.first-use-guide.pending')).toBeNull()
    })

    it('首登存储异常不阻断登录', async () => {
      mockApiRequest.mockResolvedValueOnce({ ...successPayload, is_first_login: true })
      const getItem = vi.spyOn(window.localStorage, 'getItem').mockImplementation(() => {
        throw new Error('storage disabled')
      })
      const store = useAuthStore()
      const result = await store.login('alice', 'pwd')
      expect(result.status).toBe('success')
      getItem.mockRestore()
    })

    it('非首登但从未完成引导时也挂起一次（修复“首次安装无指引”）', async () => {
      mockApiRequest.mockResolvedValueOnce({ ...successPayload, is_first_login: false })
      const store = useAuthStore()
      await store.login('alice', 'pwd')
      expect(sessionStorage.getItem('mrrs.first-use-guide.pending')).toBe('1')
    })

    it('已完成引导的用户即使首登标记丢失也不重复展示', async () => {
      localStorage.setItem('mrrs.first-use-guide.v1.1', 'done')
      mockApiRequest.mockResolvedValueOnce({ ...successPayload, is_first_login: true })
      const store = useAuthStore()
      await store.login('alice', 'pwd')
      expect(sessionStorage.getItem('mrrs.first-use-guide.pending')).toBeNull()
    })

    it('登录需要 2FA 时返回 two_factor_required + tempToken', async () => {
      mockApiRequest.mockResolvedValueOnce({
        code: 200,
        two_factor_required: true,
        temp_token: 'tmp-1',
      })
      const store = useAuthStore()
      const result = await store.login('alice', 'pwd')
      expect(result).toEqual({ status: 'two_factor_required', tempToken: 'tmp-1' })
    })

    it('two_factor_required=true 但无 temp_token 时拒绝登录（fail-closed）', async () => {
      // 后端 2FA 分支是 `return` + `data=None` 的互斥分支，正常情况下不会出现
      // 「要求 2FA 却同时下发完整登录数据」。但前端不应依赖后端这一实现细节：
      // 旧断言 `status === 'success'` 固化了 fail-open —— 一旦后端回归、网关改写
      // 响应或接入新的认证后端，前端会直接放行登录、**绕过双因素认证**。
      // 按 CONTEXT.md 不变量 2（鉴权前置条件缺失即拒绝）改为拒绝。
      mockApiRequest.mockResolvedValueOnce({
        code: 200,
        two_factor_required: true,
        ...successPayload,
      })
      const store = useAuthStore()
      const result = await store.login('alice', 'pwd')
      expect(result.status).toBe('error')
    })

    it('code=200 但无 data 时返回 error', async () => {
      mockApiRequest.mockResolvedValueOnce({ code: 200 })
      const store = useAuthStore()
      const result = await store.login('alice', 'pwd')
      expect(result).toEqual({ status: 'error', message: '登录失败' })
      expect(store.error).toBe('登录失败')
    })

    it('登录失败（非 200 code）时返回 error 并设置 error', async () => {
      mockApiRequest.mockResolvedValueOnce({
        code: 401,
        message: 'invalid credentials',
      })
      const store = useAuthStore()
      const result = await store.login('alice', 'wrong')
      expect(result.status).toBe('error')
      expect(store.error).toBe('invalid credentials')
    })

    it('登录异常时捕获 err.message', async () => {
      mockApiRequest.mockRejectedValueOnce(new Error('timeout'))
      const store = useAuthStore()
      const result = await store.login('alice', 'pwd')
      expect(result.status).toBe('error')
      expect(store.error).toBe('timeout')
    })

    it('登录异常优先取 response.data.message', async () => {
      mockApiRequest.mockRejectedValueOnce({ response: { data: { message: 'bad creds' } } })
      const store = useAuthStore()
      const result = await store.login('alice', 'pwd')
      expect(result.status).toBe('error')
      expect(store.error).toBe('bad creds')
    })

    it('登录异常无任何信息时使用默认错误信息', async () => {
      mockApiRequest.mockRejectedValueOnce({})
      const store = useAuthStore()
      const result = await store.login('alice', 'pwd')
      expect(result.status).toBe('error')
      expect(store.error).toBe('登录失败')
    })

    it('CSRF 预取失败不阻断登录', async () => {
      mockPrefetchCsrf.mockRejectedValueOnce(new Error('csrf'))
      mockApiRequest.mockResolvedValueOnce(successPayload)
      const store = useAuthStore()
      const result = await store.login('alice', 'pwd')
      expect(result.status).toBe('success')
    })

    it('登录后菜单加载失败不阻断登录', async () => {
      mockFetchMenus.mockRejectedValueOnce(new Error('menu'))
      mockApiRequest.mockResolvedValueOnce(successPayload)
      const store = useAuthStore()
      const result = await store.login('alice', 'pwd')
      expect(result.status).toBe('success')
    })

    it('useMenuStore 抛出异常不阻断登录', async () => {
      mockUseMenuStore.mockImplementationOnce(() => {
        throw new Error('store boom')
      })
      mockApiRequest.mockResolvedValueOnce(successPayload)
      const store = useAuthStore()
      const result = await store.login('alice', 'pwd')
      expect(result.status).toBe('success')
    })
  })

  describe('verifyTwoFactorLogin', () => {
    it('验证成功时完成登录并返回 true', async () => {
      mockVerifyLoginTwoFactor.mockResolvedValueOnce({
        code: 200,
        data: { access_token: 't2', user: { id: 2, username: 'bob' } },
        refresh_token: 'r2',
      })
      const store = useAuthStore()
      expect(await store.verifyTwoFactorLogin('tmp', '123456')).toBe(true)
      expect(store.token).toBe('t2')
      expect(mockAuthStorageSetAuthData).toHaveBeenCalled()
      expect(mockUseMenuStore).toHaveBeenCalled()
    })

    it('菜单 store 提供 fetchOrgPolicies 时 2FA 登录也会加载组织模块策略', async () => {
      const mockFetchOrgPolicies = vi.fn()
      mockUseMenuStore.mockReturnValue({
        fetchMenus: mockFetchMenus,
        fetchOrgPolicies: mockFetchOrgPolicies,
      })
      mockVerifyLoginTwoFactor.mockResolvedValueOnce({
        code: 200,
        data: { access_token: 't3', user: { id: 3, username: 'carol' } },
        refresh_token: 'r3',
      })
      const store = useAuthStore()
      expect(await store.verifyTwoFactorLogin('tmp', '123456')).toBe(true)
      expect(mockFetchOrgPolicies).toHaveBeenCalledTimes(1)
    })

    it('验证失败（非 200 code）返回 false 并设置 error', async () => {
      mockVerifyLoginTwoFactor.mockResolvedValueOnce({ code: 400, message: '验证码错误' })
      const store = useAuthStore()
      expect(await store.verifyTwoFactorLogin('tmp', '000000')).toBe(false)
      expect(store.error).toBe('验证码错误')
    })

    it('code=200 但无 data 返回 false 且使用默认错误信息', async () => {
      mockVerifyLoginTwoFactor.mockResolvedValueOnce({ code: 200, data: null })
      const store = useAuthStore()
      expect(await store.verifyTwoFactorLogin('tmp', '000000')).toBe(false)
      expect(store.error).toBe('2FA验证失败')
    })

    it('异常时优先取 response.data.detail', async () => {
      mockVerifyLoginTwoFactor.mockRejectedValueOnce({ response: { data: { detail: 'expired' } } })
      const store = useAuthStore()
      expect(await store.verifyTwoFactorLogin('tmp', '000000')).toBe(false)
      expect(store.error).toBe('expired')
    })

    it('异常时取 response.data.message', async () => {
      mockVerifyLoginTwoFactor.mockRejectedValueOnce({
        response: { data: { message: 'bad code' } },
      })
      const store = useAuthStore()
      expect(await store.verifyTwoFactorLogin('tmp', '000000')).toBe(false)
      expect(store.error).toBe('bad code')
    })

    it('异常时取 err.message', async () => {
      mockVerifyLoginTwoFactor.mockRejectedValueOnce(new Error('network'))
      const store = useAuthStore()
      expect(await store.verifyTwoFactorLogin('tmp', '000000')).toBe(false)
      expect(store.error).toBe('network')
    })

    it('异常无任何信息时使用默认错误信息', async () => {
      mockVerifyLoginTwoFactor.mockRejectedValueOnce({})
      const store = useAuthStore()
      expect(await store.verifyTwoFactorLogin('tmp', '000000')).toBe(false)
      expect(store.error).toBe('2FA验证失败')
    })
  })

  it('logout 清理 sessionStorage 异常也不阻断退出', async () => {
    mockApiRequest.mockResolvedValueOnce({ code: 200 })
    const removeItem = vi.spyOn(window.sessionStorage, 'removeItem').mockImplementation(() => {
      throw new Error('storage disabled')
    })
    const store = useAuthStore()
    await store.logout()
    expect(store.token).toBe('')
    removeItem.mockRestore()
  })

  it('logout 清空 token, user, error', async () => {
    mockAuthStorageGetToken.mockReturnValue('tok')
    mockAuthStorageGetUser.mockReturnValue({ id: 1 })
    setActivePinia(createPinia())
    const store = useAuthStore()
    await store.logout()
    expect(store.token).toBe('')
    expect(store.user).toBeNull()
    expect(store.error).toBe('')
    expect(mockSetCachedToken).toHaveBeenCalledWith(null)
    expect(mockAuthStorageClear).toHaveBeenCalled()
  })

  it('fetchUser 无 token 时立即返回', async () => {
    const store = useAuthStore()
    await store.fetchUser()
    expect(mockGetCurrentUser).not.toHaveBeenCalled()
  })

  it('fetchUser 有 user 时立即返回 (无需重新拉取)', async () => {
    mockAuthStorageGetToken.mockReturnValue('tok')
    mockAuthStorageGetUser.mockReturnValue({ id: 1, username: 'a' })
    setActivePinia(createPinia())
    const store = useAuthStore()
    await store.fetchUser()
    expect(mockGetCurrentUser).not.toHaveBeenCalled()
  })

  it('fetchUser 成功时更新 user', async () => {
    mockAuthStorageGetToken.mockReturnValue('tok')
    setActivePinia(createPinia())
    mockGetCurrentUser.mockResolvedValueOnce({
      code: 200,
      data: { id: 1, username: 'fetched' },
    })
    const store = useAuthStore()
    await store.fetchUser()
    expect(store.user?.username).toBe('fetched')
    expect(mockAuthStorageSetUser).toHaveBeenCalled()
  })

  it('fetchUser 异常时静默吞掉 (由 401 拦截器处理)', async () => {
    mockAuthStorageGetToken.mockReturnValue('tok')
    setActivePinia(createPinia())
    mockGetCurrentUser.mockRejectedValueOnce(new Error('401'))
    const store = useAuthStore()
    await expect(store.fetchUser()).resolves.toBeUndefined()
  })

  it('getAuthData 返回当前 token + user', () => {
    mockAuthStorageGetToken.mockReturnValue('tok-gd')
    mockAuthStorageGetUser.mockReturnValue({ id: 1, username: 'gd' })
    setActivePinia(createPinia())
    const store = useAuthStore()
    expect(store.getAuthData()).toEqual({
      token: 'tok-gd',
      user: { id: 1, username: 'gd' },
      refreshToken: undefined,
    })
  })

  it('getAuthData 无认证数据时返回 null', () => {
    const store = useAuthStore()
    expect(store.getAuthData()).toBeNull()
  })
})

describe('login — refresh_token 缺省分支', () => {
  it('响应无 refresh_token 时 refreshToken 置空字符串', async () => {
    mockApiRequest.mockResolvedValueOnce({
      code: 200,
      data: {
        access_token: 'tok-no-rt',
        token_type: 'bearer',
        user: { id: 2, username: 'bob' },
      },
    })
    const store = useAuthStore()
    const result = await store.login('bob', 'pwd')
    expect(result.status).toBe('success')
    expect(store.token).toBe('tok-no-rt')
    // persistAuth(rt=undefined) → 内部 refreshToken 置空，getAuthData 暴露为 undefined
    // 登录时合并信封顶层 must_change_password（缺省 false）以触发强制改密
    expect(store.getAuthData()).toEqual({
      token: 'tok-no-rt',
      user: { id: 2, username: 'bob', must_change_password: false },
      refreshToken: undefined,
    })
  })

  it('响应含顶层 must_change_password=true 时合并进用户（强制改密）', async () => {
    mockApiRequest.mockResolvedValueOnce({
      code: 200,
      must_change_password: true,
      data: {
        access_token: 'tok-mcp',
        token_type: 'bearer',
        user: { id: 3, username: 'carol' },
      },
    })
    const store = useAuthStore()
    const result = await store.login('carol', 'pwd')
    expect(result.status).toBe('success')
    expect(store.mustChangePassword).toBe(true)
  })
})

describe('lockSession / unlockSession（锁屏会话）', () => {
  it('lockSession：清空会话状态并写入锁屏标记', () => {
    const store = useAuthStore()
    store.token = 'A'
    store.user = { id: 1 } as any
    store.error = 'e'
    store.lockSession()
    expect(store.token).toBe('')
    expect(store.user).toBeNull()
    expect(store.error).toBe('')
    expect(mockSetCachedToken).toHaveBeenCalledWith(null)
    expect(sessionStorage.getItem('auto_lock_active')).toBe('1')
  })

  it('lockSession：sessionStorage.setItem 抛异常时静默', () => {
    const store = useAuthStore()
    const spy = vi.spyOn(sessionStorage, 'setItem').mockImplementation(() => {
      throw new Error('storage denied')
    })
    try {
      expect(() => store.lockSession()).not.toThrow()
    } finally {
      spy.mockRestore()
    }
  })

  it('unlockSession：登录成功时移除锁屏标记', async () => {
    sessionStorage.setItem('auto_lock_active', '1')
    mockApiRequest.mockResolvedValueOnce({
      code: 200,
      data: { access_token: 'tok-u', user: { id: 9, username: 'u9' } },
    })
    const store = useAuthStore()
    await store.login('u9', 'p')
    expect(sessionStorage.getItem('auto_lock_active')).toBeNull()
  })

  it('unlockSession：sessionStorage.removeItem 抛异常时静默', async () => {
    const spy = vi.spyOn(sessionStorage, 'removeItem').mockImplementation(() => {
      throw new Error('storage denied')
    })
    mockApiRequest.mockResolvedValueOnce({
      code: 200,
      data: { access_token: 'tok-u2', user: { id: 10, username: 'u10' } },
    })
    try {
      const store = useAuthStore()
      const result = await store.login('u10', 'p')
      expect(result.status).toBe('success')
    } finally {
      spy.mockRestore()
    }
  })
})

describe('多数据空间会话（v1.19.12）', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    sessionStorage.clear()
    mockAuthStorageGetToken.mockReturnValue('')
    mockAuthStorageGetUser.mockReturnValue(null)
    mockFetchMenus.mockResolvedValue(undefined)
    mockUseMenuStore.mockReturnValue({ fetchMenus: mockFetchMenus })
    setActivePinia(createPinia())
  })

  it('login(username, password, spaceId) → 登录请求体携带 space_id 且成功后记录当前空间', async () => {
    mockApiRequest.mockResolvedValueOnce({
      code: 200,
      data: { access_token: 'tok-space-a', user: { id: 1, username: 'alice' } },
    })
    const store = useAuthStore()
    const result = await store.login('alice', 'pwd', 'space-a')
    expect(result.status).toBe('success')
    expect(mockApiRequest.mock.calls[0][0].data).toEqual({
      username: 'alice',
      password: 'pwd',
      space_id: 'space-a',
    })
    expect(store.currentSpaceId).toBe('space-a')
    expect(sessionStorage.getItem('mrrs:current-space')).toBe('space-a')
  })

  it('login 未传 spaceId → 请求体不带 space_id 键（既有调用兼容）', async () => {
    mockApiRequest.mockResolvedValueOnce({
      code: 200,
      data: { access_token: 'tok-plain', user: { id: 1, username: 'alice' } },
    })
    const store = useAuthStore()
    const result = await store.login('alice', 'pwd')
    expect(result.status).toBe('success')
    expect(mockApiRequest.mock.calls[0][0].data).toEqual({ username: 'alice', password: 'pwd' })
    expect(store.currentSpaceId).toBe('default')
  })

  it('2FA 挑战：携带 spaceId 时把待选空间存入 sessionStorage', async () => {
    mockApiRequest.mockResolvedValueOnce({
      code: 200,
      two_factor_required: true,
      temp_token: 'tmp-s',
    })
    const store = useAuthStore()
    const result = await store.login('alice', 'pwd', 'space-b')
    expect(result).toEqual({ status: 'two_factor_required', tempToken: 'tmp-s' })
    expect(sessionStorage.getItem('mrrs:pending-space')).toBe('space-b')
  })

  it('enterDataSpace：用服务端新签发令牌替换会话并记录当前空间', async () => {
    mockEnterSpace.mockResolvedValueOnce({
      access_token: 'space-token',
      refresh_token: 'space-refresh',
      user: { id: 2, username: 'space-admin' },
    })
    const store = useAuthStore()
    await store.enterDataSpace('space-c')
    expect(mockEnterSpace).toHaveBeenCalledWith('space-c')
    expect(store.token).toBe('space-token')
    expect(store.user).toEqual({ id: 2, username: 'space-admin' })
    expect(store.currentSpaceId).toBe('space-c')
    expect(mockSetCachedToken).toHaveBeenCalledWith('space-token')
    // 后端未返回 refresh_token → persistAuth 以 undefined 落库，不编造令牌
    mockEnterSpace.mockResolvedValueOnce({
      access_token: 'space-token-2',
      user: { id: 3, username: 'space-user' },
    })
    await store.enterDataSpace('space-d')
    expect(store.token).toBe('space-token-2')
    expect(store.currentSpaceId).toBe('space-d')
  })

  it('enterDataSpace：响应缺少令牌或用户 → 抛错且不替换会话', async () => {
    const store = useAuthStore()
    mockEnterSpace.mockResolvedValueOnce({ access_token: '', user: { id: 2 } })
    await expect(store.enterDataSpace('space-c')).rejects.toThrow(
      '进入数据空间失败：响应缺少空间令牌或用户信息'
    )
    mockEnterSpace.mockResolvedValueOnce({ access_token: 't', user: null })
    await expect(store.enterDataSpace('space-c')).rejects.toThrow(
      '进入数据空间失败：响应缺少空间令牌或用户信息'
    )
    expect(store.token).toBe('')
  })
})
