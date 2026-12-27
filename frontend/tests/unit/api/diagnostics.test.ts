/**
 * api/diagnostics.ts 测试：ZIP 下载、响应头 sha256、文件名解析。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'

const { mockGet, mockDownloadBlob, mockParse } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  mockDownloadBlob: vi.fn(),
  mockParse: vi.fn(),
}))

vi.mock('@/api/request', () => ({
  default: { get: mockGet },
  downloadBlob: mockDownloadBlob,
  parseContentDisposition: mockParse,
}))

import { fetchDiagnosticsBundle, saveDiagnosticsBundle } from '@/api/diagnostics'

describe('api/diagnostics', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('读取 ZIP 与 X-Bundle-Sha256 头', async () => {
    const blob = new Blob(['zip'])
    mockGet.mockResolvedValue({
      data: blob,
      headers: {
        'x-bundle-sha256': 'abc123',
        'content-disposition': 'attachment; filename="a.zip"',
      },
    })
    mockParse.mockReturnValue('a.zip')
    const bundle = await fetchDiagnosticsBundle()
    expect(mockGet).toHaveBeenCalledWith('/system/diagnostics/bundle', { responseType: 'blob' })
    expect(bundle.blob).toBe(blob)
    expect(bundle.sha256).toBe('abc123')
    expect(bundle.fileName).toBe('a.zip')
  })

  it('缺响应头时给空校验值与兜底文件名', async () => {
    mockGet.mockResolvedValue({ data: new Blob(['x']), headers: undefined })
    mockParse.mockReturnValue('diagnostics.zip')
    const bundle = await fetchDiagnosticsBundle()
    expect(bundle.sha256).toBe('')
    expect(mockParse).toHaveBeenCalledWith({}, 'diagnostics.zip')
  })

  it('saveDiagnosticsBundle 触发浏览器下载', () => {
    const blob = new Blob(['zip'])
    saveDiagnosticsBundle({ blob, sha256: 'x', fileName: 'diagnostics.zip' })
    expect(mockDownloadBlob).toHaveBeenCalledWith(blob, 'diagnostics.zip')
  })
})
