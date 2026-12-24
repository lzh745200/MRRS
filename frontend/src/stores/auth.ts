import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
import { apiRequest, _setCachedToken, prefetchCsrfToken } from '@/api/request'
import { useMenuStore } from '@/stores/menu'
import { getCurrentUser } from '@/api/queries/user'
import { enterSpace } from '@/api/spaces'
import { AuthStorage } from '@/utils/authStorage'
import {
  clearCurrentSpace,
  clearPendingSpaceId,
  getCurrentSpaceId,
  getPendingSpaceId,
  getTokenSpaceId,
  resolveSessionSpaceId,
  setPendingSpaceId,
} from '@/utils/dataSpace'
import { clearAllDrafts } from '@/composables/useFormDraft'
import { ADMIN_ROLES, normalizeRole } from '@/utils/roleAccess'
import { verifyLoginTwoFactor } from '@/api/twoFactor'
import type { AuthData } from '@/utils/authStorage'
import type { ApiResponse } from '@/types/api'

export type UserInfo = AuthData['user']

/**
 * login() 返回结果
 *
 * W27：error 分支新增可选 `httpStatus`。
 * 登录页需要区分 423（已锁定）/ 429（过于频繁）/ 403（未激活 / 未授权本机）才能
 * 给出倒计时与直达动作；只靠中文文案匹配太脆。该字段是**纯增量信息**，
 * 不改变任何既有行为（仍返回 status/message）。
 */
export type LoginResult =
  | { status: 'success' }
  | { status: 'two_factor_required'; tempToken: string }
  | { status: 'error'; message: string; httpStatus?: number }

/** Wire-format login response (snake_case, matches backend JSON) */
interface LoginPayload {
  access_token: string
  refresh_token?: string
  token_type: string
  user: UserInfo
  must_change_password?: boolean
  two_factor_required?: boolean
  temp_token?: string
  is_first_login?: boolean
}

/** 首用指引：登录成功后挂起，组件关闭/跳过后写完成标记 */
export const FIRST_USE_GUIDE_PENDING_KEY = 'mrrs.first-use-guide.pending'
export const firstUseGuideDoneKey = (userId: number | string) => `mrrs.first-use-guide.v1.${userId}`

export const useAuthStore = defineStore('auth', () => {
  const token = ref(AuthStorage.getToken() || '')
  const refreshToken = ref(AuthStorage.getRefreshToken() || '')
  const user = ref<UserInfo | null>(AuthStorage.getUser())
  const error = ref('')
  const currentSpaceId = ref(getCurrentSpaceId() || getTokenSpaceId(AuthStorage.getToken()) || '')

  const isAuthenticated = computed(() => !!token.value)
  const isAdmin = computed(
    () => user.value?.is_superuser === true || ADMIN_ROLES.includes(user.value?.role ?? '')
  )
  /**
   * 回收站入口可见性：仅 super_admin/admin 可见软删记录。
   *
   * 采用严格路线（参考 AGENTS.md "软删除模式" 章节）：
   *   - True → UI 显示"回收站"入口，请求列表时附加 `include_deleted=true`
   *   - False → 入口隐藏；后端 `enforce_admin_include_deleted` 依赖会兜底降级
   *
   * 注意：manager/approval_leader 不在允许列表内（数据范围 OWN_DEPT
   * 不等于"可查看软删记录"）。
   */
  const canViewDeleted = computed(
    () => user.value?.is_superuser === true || ADMIN_ROLES.includes(user.value?.role ?? '')
  )
  const mustChangePassword = computed(() => user.value?.must_change_password ?? false)

  /**
   * 模块级权限映射：将用户权限列表（如 ["village:read", "village:write"]）
   * 转换为结构化查找表 { village: { view: true, edit: true }, ... }
   * 用于 v-permission 指令的 view/edit 粒度控制
   */
  const modulePermissions = computed(() => {
    const perms: string[] = user.value?.permissions || []
    // super_admin 拥有所有模块的全部权限 — 不使用硬编码列表，任何模块皆可
    if (user.value?.is_superuser || normalizeRole(user.value?.role) === 'super_admin') {
      return new Proxy<Record<string, { view: boolean; edit: boolean }>>(Object.create(null), {
        get(_target, prop: string) {
          if (prop === 'then' || prop === 'toJSON') return undefined
          return { view: true, edit: true }
        },
        has(_target, _prop: string) {
          return true
        },
      })
    }
    const result: Record<string, { view: boolean; edit: boolean }> = {}
    for (const p of perms) {
      const parts = p.split(':')
      if (parts.length >= 2) {
        const module = parts[0]
        const action = parts.slice(1).join(':')
        if (!result[module]) {
          result[module] = { view: false, edit: false }
        }
        if (action === 'read') result[module].view = true
        if (action === 'write' || action === 'delete' || action === 'manage_roles') {
          result[module].edit = true
        }
      }
    }
    return result
  })

  function persistAuth(t: string, u: UserInfo, rt?: string, fallbackSpace?: string) {
    token.value = t
    refreshToken.value = rt || ''
    user.value = u
    currentSpaceId.value = resolveSessionSpaceId(t, undefined, fallbackSpace)
    _setCachedToken(t)
    AuthStorage.setAuthData({ token: t, user: u, refreshToken: rt })
    // 首次引导：只要该用户从未完成过引导就挂起（不再只看 is_first_login）。
    // 现场升级/种子管理员可能已经被系统预置过 last_login，若只信首登标记，
    // 用户会“第一次看到系统却没有任何指引”。完成标记仍保证只展示一次。
    try {
      if (localStorage.getItem(firstUseGuideDoneKey(u.id)) !== 'done') {
        sessionStorage.setItem(FIRST_USE_GUIDE_PENDING_KEY, String(u.id))
      }
    } catch {
      /* 隐私模式/配额异常：不阻断登录 */
    }
    // 登录成功 → 解除锁屏标记（自动登录恢复时同样生效）
    unlockSession()
    // 预取 CSRF token：避免首次 POST/PUT/DELETE 请求因懒加载失败而返回 403
    prefetchCsrfToken().catch(() => {
      // 预取失败不阻断登录流程，后续请求会自动重试获取
    })
  }

  function logout(): Promise<void> {
    // W3-T3：尽力通知服务端吊销（access 入黑名单 + token_version 递增，
    // 使被窃 refresh_token 一并失效）。携带 refresh_token 供后端一并吊销；
    // 网络/后端失败均不阻塞本地清理（登出必须始终可用）。
    //
    // 2026-10-31 F3：返回值改为吊销请求的完成 Promise。调用方必须先 await 它
    // 再 freezeRequests()：请求拦截器在微任务里检查冻结标志，先冻结会让
    // /auth/logout 被直接取消，服务端令牌永不吊销（本地看似已退出）。
    let revoke: Promise<void> = Promise.resolve()
    try {
      const refresh = AuthStorage.getRefreshToken()
      revoke = apiRequest({
        method: 'POST',
        url: '/auth/logout',
        data: refresh ? { refresh_token: refresh } : {},
        timeout: 3000,
      })
        .then(() => undefined)
        .catch((error: unknown) => {
          // 吊销失败不阻塞本地清理，但不能静默吞掉（否则服务端令牌残留无人知晓）。
          console.warn('[auth] 服务端登出失败，已继续本地清理', error)
        })
    } catch (error: unknown) {
      console.warn('[auth] 登出请求创建失败，已继续本地清理', error)
    }
    token.value = ''
    refreshToken.value = ''
    user.value = null
    error.value = ''
    _setCachedToken(null)
    AuthStorage.clear()
    clearCurrentSpace()
    currentSpaceId.value = ''
    // F5：草稿含未提交 PII，必须随会话销毁（共用电脑不得让下一个使用者恢复）
    clearAllDrafts()
    try {
      sessionStorage.removeItem(FIRST_USE_GUIDE_PENDING_KEY)
    } catch {
      /* ignore */
    }
    return revoke
  }

  /**
   * 锁屏（自动/手动）：仅结束当前会话，保留"记住登录"持久凭据。
   * 同时写入锁屏标记（local + session，见 AuthStorage.setLocked），防止路由
   * 守卫凭持久令牌自动跳回工作台——包括新标签页/重启应用的情形。
   */
  function lockSession() {
    token.value = ''
    refreshToken.value = ''
    user.value = null
    error.value = ''
    _setCachedToken(null)
    AuthStorage.clearSession()
    clearCurrentSpace()
    currentSpaceId.value = ''
    AuthStorage.setLocked()
  }

  /** 登录/自动登录成功后解除锁屏标记（local + session 一并清除） */
  function unlockSession() {
    AuthStorage.clearLock()
  }

  /** 当前认证数据（供"记住登录"持久化，含刷新令牌） */
  function getAuthData(): AuthData | null {
    if (!user.value) return null
    return { token: token.value, user: user.value, refreshToken: refreshToken.value || undefined }
  }

  /**
   * 登录；返回 LoginResult 表示登录结果。
   * - success: 登录成功
   * - two_factor_required: 需要 2FA 验证（附带 tempToken）
   * - error: 登录失败
   */
  async function login(username: string, password: string, spaceId?: string): Promise<LoginResult> {
    error.value = ''

    try {
      const res = await apiRequest<ApiResponse<LoginPayload>>({
        method: 'POST',
        url: '/auth/login',
        data: { username, password, ...(spaceId ? { space_id: spaceId } : {}) },
        timeout: 60000, // 登录超时 60s，bcrypt 纯 Python 回退时仍需安全兜底
      })

      if (res.code === 200) {
        // 2FA 挑战：后端要求双因素认证
        if (res.two_factor_required) {
          // 后端标记需要 2FA 却未下发 temp_token 时必须**拒绝**。原条件把两者用 &&
          // 连在一起，temp_token 缺失时会继续往下走并落入正常登录分支 —— 等于
          // 直接绕过双因素认证（fail-open）。
          if (!res.temp_token) {
            error.value = '双因素认证挑战缺少临时令牌，请重试或联系管理员'
            return { status: 'error', message: error.value }
          }
          if (spaceId) setPendingSpaceId(spaceId)
          return { status: 'two_factor_required', tempToken: res.temp_token as string }
        }

        // 正常登录成功
        if (res.data) {
          // 注意：refresh_token 位于信封顶层（后端 success_response 的 kwargs），
          // 而非 data 内 —— 取错位置会导致会话无法续期、记住登录失效。
          // must_change_password 同样位于信封顶层 —— 未合并将导致强制改密失效。
          const user = {
            ...(res.data.user as Record<string, unknown>),
            must_change_password:
              (res as unknown as { must_change_password?: boolean }).must_change_password ??
              (res.data.user as { must_change_password?: boolean })?.must_change_password ??
              false,
          } as UserInfo
          persistAuth(
            res.data.access_token,
            user,
            (res as unknown as { refresh_token?: string }).refresh_token,
            (res.data as any).space_id ||
              (res as unknown as { space_id?: string }).space_id ||
              spaceId ||
              getPendingSpaceId() ||
              'default'
          )
          clearPendingSpaceId()
          // 登录后立即预加载菜单 — 避免侧边栏渲染时 loaded=false 导致闪烁或泄露
          // 使用 try-catch 防止菜单加载失败影响登录流程
          try {
            useMenuStore()
              .fetchMenus()
              .catch(() => {})
            // 短期项 5（2026-11-01）：组织模块策略此前定义了却无人调用 ——
            // `canAccessMenu` 里 visibility==='hidden' 的分支永远读不到策略，
            // 配置「隐藏」的模块照常显示。登录后与菜单并行拉取，失败静默降级。
            void useMenuStore()
              .fetchOrgPolicies()
              .catch(() => {})
          } catch {
            /* ignore */
          }
          return { status: 'success' }
        }
      }

      error.value = res.message || '登录失败'
      return { status: 'error', message: error.value }
    } catch (err: any) {
      // W27 修复：FastAPI 的错误体是 `{detail: "..."}`，而这里原先只读 `data.message`
      // —— 于是 423「账户已锁定，请30分钟后再试」这类中文文案全部丢失，
      // 用户实际看到的是 axios 的 "Request failed with status code 423"。
      // 与 verifyTwoFactorLogin 的取值顺序保持一致（detail → message → err.message）。
      const msg =
        err?.response?.data?.detail || err?.response?.data?.message || err?.message || '登录失败'
      error.value = msg
      return { status: 'error', message: msg, httpStatus: err?.response?.status }
    }
  }

  /**
   * 2FA 登录验证：使用 temp_token + TOTP 验证码完成登录。
   * 返回 true 表示验证成功并完成登录，false 表示失败。
   */
  async function verifyTwoFactorLogin(tempToken: string, code: string): Promise<boolean> {
    error.value = ''

    try {
      const res = await verifyLoginTwoFactor(tempToken, code)

      if (res.code === 200 && res.data) {
        // must_change_password 在信封顶层，需合并进用户对象以触发强制改密
        const user = {
          ...(res.data.user as Record<string, unknown>),
          must_change_password:
            (res as unknown as { must_change_password?: boolean }).must_change_password ??
            (res.data.user as { must_change_password?: boolean })?.must_change_password ??
            false,
        } as UserInfo
        persistAuth(
          res.data.access_token,
          user,
          res.refresh_token,
          (res.data as any).space_id ||
            (res.data.user as any)?.space_id ||
            (res as any)?.space_id ||
            getPendingSpaceId() ||
            'default'
        )
        clearPendingSpaceId()
        useMenuStore().fetchMenus()
        // 短期项 5：2FA 登录同样要加载组织模块策略（与普通登录一致）。
        // 可选调用：部分单测把 menu store 整体 mock，缺少该方法时不得阻断登录。
        void useMenuStore().fetchOrgPolicies?.()
        return true
      }

      error.value = res.message || '2FA验证失败'
      return false
    } catch (err: any) {
      const msg =
        err?.response?.data?.detail || err?.response?.data?.message || err?.message || '2FA验证失败'
      error.value = msg
      return false
    }
  }

  /**
   * 页面刷新时恢复用户信息（token 已存在但 user 对象可能丢失）。
   * 仅在有 token 但无 user 时调用。
   */
  async function fetchUser() {
    if (!token.value || user.value) return
    try {
      const res = await getCurrentUser()
      if (res.code === 200 && res.data) {
        user.value = res.data as UserInfo
        AuthStorage.setUser(res.data as UserInfo)
      }
    } catch {
      // 401 已由 api/request.ts 拦截器 + 路由守卫处理跳转
    }
  }

  /** 本地超级管理员进入恢复空间：仅用服务端新签发的目标空间令牌替换会话。 */
  async function enterDataSpace(spaceId: string): Promise<void> {
    const res = await enterSpace(spaceId)
    const token = res.access_token
    const user = res.user
    if (!token || !user) throw new Error('进入数据空间失败：响应缺少空间令牌或用户信息')
    persistAuth(token, user, res.refresh_token || undefined, spaceId)
  }

  return {
    token,
    user,
    error,
    currentSpaceId,
    mustChangePassword,
    isAuthenticated,
    isAdmin,
    canViewDeleted,
    modulePermissions,
    logout,
    lockSession,
    login,
    verifyTwoFactorLogin,
    fetchUser,
    enterDataSpace,
    getAuthData,
  }
})
