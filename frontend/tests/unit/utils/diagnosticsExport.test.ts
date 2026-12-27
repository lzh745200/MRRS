/**
 * utils/diagnosticsExport.ts 测试：确认框、成功/失败/409 文案、sha256 复制。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'

const { mockConfirm, mockSuccess, mockError, mockWarning, mockFetch, mockSave, mockWriteText } = vi.hoisted(
  () => ({
    mockConfirm: vi.fn(),
    mockSuccess: vi.fn(),
    mockError: vi.fn(),
    mockWarning: vi.fn(),
    mockFetch: vi.fn(),
    mockSave: vi.fn(),
    mockWriteText: vi.fn(),
  })
)

vi.mock('element-plus', () => ({
  ElMessage: { success: mockSuccess, error: mockError, warning: mockWarning },
  ElMessageBox: { confirm: mockConfirm },
}))
vi.mock('@/api/diagnostics', () => ({
  fetchDiagnosticsBundle: mockFetch,
  saveDiagnosticsBundle: mockSave,
}))

import {
  DIAGNOSTICS_BLOCKED_TEXT,
  DIAGNOSTICS_COPY_FAILED_TEXT,
  DIAGNOSTICS_FAILED_TEXT,
  DIAGNOSTICS_SUCCESS_TEXT,
  isLeakBlocked,
  openDiagnosticsExport,
} from '@/utils/diagnosticsExport'

describe('utils/diagnosticsExport', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockConfirm.mockResolvedValue('confirm')
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText: mockWriteText },
      configurable: true,
    })
    mockWriteText.mockResolvedValue(undefined)
  })

  it('取消确认时不请求、不提示', async () => {
    mockConfirm.mockRejectedValue('cancel')
    await openDiagnosticsExport()
    expect(mockFetch).not.toHaveBeenCalled()
    expect(mockSuccess).not.toHaveBeenCalled()
    expect(mockError).not.toHaveBeenCalled()
  })

  it('成功后下载、提示并复制校验值', async () => {
    mockFetch.mockResolvedValue({
      blob: new Blob(['z']),
      sha256: 'abcdef0123456789',
      fileName: 'd.zip',
    })
    await openDiagnosticsExport()
    expect(mockSave).toHaveBeenCalled()
    expect(mockSuccess.mock.calls[0][0]).toContain(DIAGNOSTICS_SUCCESS_TEXT)
    expect(mockSuccess.mock.calls[0][0]).toContain('abcdef01')
    expect(mockWriteText).toHaveBeenCalledWith('abcdef0123456789')
  })

  it('无校验值时成功提示不带校验值后缀', async () => {
    mockFetch.mockResolvedValue({ blob: new Blob(['z']), sha256: '', fileName: 'd.zip' })
    await openDiagnosticsExport()
    expect(mockSuccess.mock.calls[0][0]).toBe(DIAGNOSTICS_SUCCESS_TEXT)
    expect(mockWriteText).not.toHaveBeenCalled()
  })

  it('剪贴板不可用时不得声称已复制，提示完整校验值供手动复制', async () => {
    mockFetch.mockResolvedValue({
      blob: new Blob(['z']),
      sha256: 'abcdef0123456789',
      fileName: 'd.zip',
    })
    mockWriteText.mockRejectedValue(new Error('denied'))
    await openDiagnosticsExport()
    expect(mockSuccess).toHaveBeenCalled()
    expect(mockError).not.toHaveBeenCalled()
    expect(mockSuccess.mock.calls[0][0]).not.toContain('已复制')
    expect(mockWarning).toHaveBeenCalledWith(
      `${DIAGNOSTICS_COPY_FAILED_TEXT}abcdef0123456789`
    )
  })

  it('409 禁词闸门提示不可重试文案', async () => {
    mockFetch.mockRejectedValue({ response: { status: 409 } })
    await openDiagnosticsExport()
    expect(mockError).toHaveBeenCalledWith(DIAGNOSTICS_BLOCKED_TEXT)
  })

  it('其他失败给通用重试文案', async () => {
    mockFetch.mockRejectedValue(new Error('network'))
    await openDiagnosticsExport()
    expect(mockError).toHaveBeenCalledWith(DIAGNOSTICS_FAILED_TEXT)
  })

  it('isLeakBlocked 只认 409', () => {
    expect(isLeakBlocked({ response: { status: 409 } })).toBe(true)
    expect(isLeakBlocked({ response: { status: 500 } })).toBe(false)
    expect(isLeakBlocked(null)).toBe(false)
    expect(isLeakBlocked(new Error('x'))).toBe(false)
  })
})
