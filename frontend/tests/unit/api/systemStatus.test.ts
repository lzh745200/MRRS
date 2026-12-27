/**
 * api/systemStatus.ts 测试：URL 与 data 解包。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'

const { mockGet } = vi.hoisted(() => ({ mockGet: vi.fn() }))

vi.mock('@/api/request', () => ({ get: mockGet }))

import { getSystemStatusCard } from '@/api/systemStatus'

describe('api/systemStatus', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('GET /system/status-card，优先取 data', async () => {
    mockGet.mockResolvedValue({ data: { overall: 'ok', items: [] } })
    const res = await getSystemStatusCard()
    expect(mockGet).toHaveBeenCalledWith('/system/status-card')
    expect(res.overall).toBe('ok')
  })

  it('无 data 包裹时直返响应', async () => {
    mockGet.mockResolvedValue({ overall: 'warn', items: [] })
    const res = await getSystemStatusCard()
    expect(res.overall).toBe('warn')
  })
})
