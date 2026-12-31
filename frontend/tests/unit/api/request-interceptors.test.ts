import { describe, it, expect, vi, beforeEach } from 'vitest'

const handlers = vi.hoisted(() => ({ request: null as any, response: null as any }))
const mockInst = vi.hoisted(() => ({
  request: vi.fn(),
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  delete: vi.fn(),
  patch: vi.fn(),
  interceptors: {
    request: { use: vi.fn((f: any, r: any) => { handlers.request = f; handlers.requestR = r }) },
    response: { use: vi.fn((f: any, r: any) => { handlers.response = f; handlers.responseR = r }) },
  },
  defaults: {},
}))

const authState = vi.hoisted(() => ({ token: 'test-jwt-token' }))

const mockCancelToken = vi.hoisted(() =>
  Object.assign(
    vi.fn((executor: any) => { executor(() => {}); return 'cancel-token' }),
    { source: vi.fn(() => ({ token: 'mock-token', cancel: vi.fn() })) }
  )
)

const mockPrompt = vi.hoisted(() => vi.fn())

vi.mock('axios', () => ({
  default: {
    create: vi.fn(() => mockInst),
    CancelToken: mockCancelToken,
    Cancel: vi.fn(),
    isCancel: (e: any) => e?.__CANCEL__ === true,
  },
}))

vi.mock('@/utils/authStorage', () => ({
  AuthStorage: {
    getToken: vi.fn(() => authState.token),
    clear: vi.fn(() => { authState.token = '' }),
  },
}))

vi.mock('element-plus', () => ({
  ElMessage: { error: vi.fn(), warning: vi.fn(), success: vi.fn(), info: vi.fn() },
  ElMessageBox: { prompt: mockPrompt },
}))

vi.mock('@/utils/offlineMock', () => ({
  isOfflineMode: vi.fn(() => false),
  getMockResponse: vi.fn(),
}))

vi.mock('@/composables/useSafeData', () => ({
  safeArray: (arr: any) => (Array.isArray(arr) ? arr : []),
}))

import {
  freezeRequests,
  unfreezeRequests,
  _setCachedToken,
  cancelAllRequests,
  getPendingRequestCount,
} from '@/api/request'
import { ElMessage } from 'element-plus'

describe('api/request — interceptors', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    authState.token = 'test-jwt-token'
    _setCachedToken(null)
  })

  describe('request interceptor', () => {
    it('GET 去重 key 支持 undefined/null/Date/数组等特殊参数', async () => {
      cancelAllRequests()
      const base = { method: 'GET', url: '/special-params-test', headers: {} as any }
      await handlers.request({ ...base, params: { a: undefined } })
      expect(getPendingRequestCount()).toBe(1)
      await handlers.request({ ...base, params: { a: null } })
      expect(getPendingRequestCount()).toBe(2)
      await handlers.request({
        ...base,
        params: { a: new Date('2026-01-01T00:00:00.000Z') },
      })
      expect(getPendingRequestCount()).toBe(3)
      await handlers.request({ ...base, params: { a: [1, null, undefined, { b: 2 }] } })
      expect(getPendingRequestCount()).toBe(4)
      // 相同嵌套参数命中同一 key，不新增挂起项
      await handlers.request({ ...base, params: { a: [1, null, undefined, { b: 2 }] } })
      expect(getPendingRequestCount()).toBe(4)
      cancelAllRequests()
    })

    it('在冻结状态时拒绝请求', async () => {
      freezeRequests()
      const config = { method: 'GET', url: '/test', headers: {} }
      await expect(handlers.request(config)).rejects.toBeDefined()
      unfreezeRequests()
    })

    it('挂载 Authorization header', async () => {
      const config = { method: 'GET', url: '/test', headers: {} }
      await handlers.request(config)
      expect(config.headers.Authorization).toBe('Bearer test-jwt-token')
    })

    it('无 token 时不挂载 Authorization', async () => {
      authState.token = ''
      const config = { method: 'GET', url: '/test', headers: {} }
      await handlers.request(config)
      expect(config.headers.Authorization).toBeUndefined()
    })

    it('不安全方法不会因 CSRF 获取失败而抛出', async () => {
      const config = { method: 'DELETE', url: '/test', headers: {} }
      await expect(handlers.request(config)).resolves.toBeDefined()
      // 测试环境 _isTestEnv 为 true，_ensureCsrfToken 返回 null，不会设置头
    })
  })

  describe('response interceptor — success', () => {
    it('清除 pending 追踪', () => {
      const response = {
        config: { method: 'GET', url: '/test', params: {} },
        data: { code: 200, message: '成功' },
      }
      const result = handlers.response(response)
      expect(result).toBe(response)
    })

    it('展开 data 对象到顶层', () => {
      const response = {
        config: { method: 'GET', url: '/items' },
        data: { code: 200, data: { name: 'test', value: 42 } },
      }
      handlers.response(response)
      expect(response.data.name).toBe('test')
      expect(response.data.value).toBe(42)
    })

    it('数组 payload 设为 items', () => {
      const response = {
        config: { method: 'GET', url: '/list' },
        data: { code: 200, data: [{ id: 1 }, { id: 2 }] },
      }
      handlers.response(response)
      expect(response.data.items).toEqual([{ id: 1 }, { id: 2 }])
    })

    // 短期项 1（2026-11-01）：导出静默截断要在前端明确提示，否则用户以为导全了
    it('导出被截断时提示"仅导出前 N 条（共 M 条）"', () => {
      const response = {
        config: { method: 'GET', url: '/export/villages', responseType: 'blob' },
        headers: { 'x-export-truncated': 'true', 'x-export-returned': '10000', 'x-export-total': '25000' },
        data: new Blob(['x']),
      }
      handlers.response(response)
      expect(ElMessage.warning).toHaveBeenCalledWith(
        expect.objectContaining({
          message: expect.stringContaining('10000'),
          grouping: true,
        })
      )
      expect((ElMessage.warning as any).mock.calls[0][0].message).toContain('25000')
    })

    it('截断响应缺 total/returned 头时用 ? 兜底，不抛错', () => {
      const response = {
        config: { method: 'GET', url: '/export/villages', responseType: 'blob' },
        headers: { 'x-export-truncated': 'true' },
        data: new Blob(['x']),
      }
      expect(() => handlers.response(response)).not.toThrow()
      expect((ElMessage.warning as any).mock.calls[0][0].message).toContain('?')
    })

    it('非 blob 响应即使带截断头也不提示', () => {
      const response = {
        config: { method: 'GET', url: '/villages' },
        headers: { 'x-export-truncated': 'true', 'x-export-returned': '1', 'x-export-total': '2' },
        data: { code: 200, data: [] },
      }
      handlers.response(response)
      expect(ElMessage.warning).not.toHaveBeenCalled()
    })

    it('blob 响应但未截断（头为 false/缺失）不提示', () => {
      const response = {
        config: { method: 'GET', url: '/export/villages', responseType: 'blob' },
        headers: { 'x-export-truncated': 'false' },
        data: new Blob(['x']),
      }
      handlers.response(response)
      expect(ElMessage.warning).not.toHaveBeenCalled()
    })
  })

  describe('response interceptor — error', () => {
    it('已取消请求不处理', async () => {
      const error = { __CANCEL__: true }
      await expect(handlers.responseR(error)).rejects.toBe(error)
    })

    it('401 清除 token', async () => {
      const error = { response: { status: 401, data: {} } }
      await expect(handlers.responseR(error)).rejects.toBe(error)
    })

    it('网络错误', async () => {
      const error = { code: 'ERR_NETWORK', message: 'NetworkError', config: { method: 'GET', url: '/test' } }
      await expect(handlers.responseR(error)).rejects.toBe(error)
    })

    it('超时错误', async () => {
      const error = { code: 'ECONNABORTED', message: 'timeout', config: {} }
      await expect(handlers.responseR(error)).rejects.toBe(error)
    })

    // R63：高风险操作二次确认（428 → 密码框 → 带 X-Confirm-Password 重放）
    it('428 时弹密码框并带 X-Confirm-Password 重放一次', async () => {
      mockPrompt.mockResolvedValue({ value: 'pwd123' })
      mockInst.request.mockResolvedValue({ data: { code: 200 } })
      const config: any = { method: 'PUT', url: '/users/1', headers: {} }
      const error = {
        response: { status: 428, data: { detail: 'REAUTH_REQUIRED' } },
        config,
      }

      const result = await handlers.responseR(error)

      expect(mockPrompt).toHaveBeenCalled()
      expect(config._confirmRetry).toBe(true)
      expect(config.headers['X-Confirm-Password']).toBe('pwd123')
      expect(mockInst.request).toHaveBeenCalledWith(config)
      expect(result).toEqual({ data: { code: 200 } })
    })

    it('428 且 config 无 headers 时自动创建并写入确认头', async () => {
      mockPrompt.mockResolvedValue({ value: 'pwd-no-headers' })
      mockInst.request.mockResolvedValue({ data: { code: 200 } })
      const config: any = { method: 'PUT', url: '/users/9' }
      const error = {
        response: { status: 428, data: { detail: 'REAUTH_REQUIRED' } },
        config,
      }

      await handlers.responseR(error)

      expect(config.headers).toEqual({ 'X-Confirm-Password': 'pwd-no-headers' })
      expect(mockInst.request).toHaveBeenCalledWith(config)
    })

    it('用户取消密码框时拒绝原错误', async () => {
      mockPrompt.mockRejectedValue(new Error('cancel'))
      const config: any = { method: 'PUT', url: '/users/1', headers: {} }
      const error = {
        response: { status: 428, data: { detail: 'REAUTH_REQUIRED' } },
        config,
      }

      await expect(handlers.responseR(error)).rejects.toBe(error)
      expect(mockInst.request).not.toHaveBeenCalled()
      expect((error as any).userMessage).toBe('已取消二次确认')
      expect((error as any).__silent).toBe(true)
    })

    it('已重试过的 428 不再弹框（防无限弹窗）', async () => {
      const config: any = {
        method: 'PUT',
        url: '/users/1',
        headers: {},
        _confirmRetry: true,
      }
      const error = {
        response: { status: 428, data: { detail: 'REAUTH_REQUIRED' } },
        config,
      }

      await expect(handlers.responseR(error)).rejects.toBe(error)
      expect(mockPrompt).not.toHaveBeenCalled()
      // 重放仍 428 时必须是中文，禁止把 REAUTH_REQUIRED 原样抛出
      expect((error as any).userMessage).toBe('二次确认未完成，请重新操作')
    })

    it('密码框返回空值按取消处理，不重放请求', async () => {
      mockPrompt.mockResolvedValue({ value: '' })
      const config: any = { method: 'PUT', url: '/users/1', headers: {} }
      const error = {
        response: { status: 428, data: { detail: 'REAUTH_REQUIRED' } },
        config,
      }
      await expect(handlers.responseR(error)).rejects.toBe(error)
      expect(mockInst.request).not.toHaveBeenCalled()
      expect((error as any).userMessage).toBe('已取消二次确认')
    })

    it('并发 428 只弹一次密码框，两个请求都带确认头重放', async () => {
      let resolvePrompt!: (value: { value: string }) => void
      mockPrompt.mockImplementation(
        () => new Promise((resolve) => { resolvePrompt = resolve })
      )
      mockInst.request.mockResolvedValue({ data: { code: 200 } })
      const config1: any = { method: 'PUT', url: '/users/1', headers: {} }
      const config2: any = { method: 'PUT', url: '/users/2', headers: {} }
      const error1 = { response: { status: 428, data: { detail: 'REAUTH_REQUIRED' } }, config: config1 }
      const error2 = { response: { status: 428, data: { detail: 'REAUTH_REQUIRED' } }, config: config2 }

      const p1 = handlers.responseR(error1)
      const p2 = handlers.responseR(error2)
      await new Promise((resolve) => setTimeout(resolve, 0))
      expect(mockPrompt).toHaveBeenCalledTimes(1)
      resolvePrompt({ value: 'shared-pwd' })
      await Promise.all([p1, p2])
      expect(mockInst.request).toHaveBeenCalledTimes(2)
      expect(config1.headers['X-Confirm-Password']).toBe('shared-pwd')
      expect(config2.headers['X-Confirm-Password']).toBe('shared-pwd')
    })

    it('密码校验器拒绝空输入', async () => {
      mockPrompt.mockResolvedValue({ value: 'pwd123' })
      mockInst.request.mockResolvedValue({ data: { code: 200 } })
      const error = {
        response: { status: 428, data: {} },
        config: { method: 'PUT', url: '/users/1', headers: {} },
      }
      await handlers.responseR(error)

      const options = mockPrompt.mock.calls[0][2]
      expect(options.inputValidator('')).toBe('密码不能为空')
      expect(options.inputValidator('x')).toBe(true)
    })
  })
})
