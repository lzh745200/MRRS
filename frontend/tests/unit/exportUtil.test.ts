/**
 * exportUtil 单元测试
 * 覆盖: src/utils/exportUtil.ts
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { exportUtil } from '@/utils/exportUtil'

describe('exportUtil', () => {
  // ==================== exportToCSV ====================

  describe('exportToCSV', () => {
    let mockCreateElement: any
    let mockAppendChild: any
    let mockRemoveChild: any
    let clickSpy: ReturnType<typeof vi.fn>

    beforeEach(() => {
      vi.useFakeTimers()
      clickSpy = vi.fn()
      mockCreateElement = vi.spyOn(document, 'createElement').mockReturnValue({
        href: '',
        download: '',
        style: {},
        click: clickSpy,
      } as any)
      mockAppendChild = vi.spyOn(document.body, 'appendChild').mockImplementation((n) => n)
      mockRemoveChild = vi.spyOn(document.body, 'removeChild').mockImplementation((n) => n)
    })

    afterEach(() => {
      vi.runOnlyPendingTimers()
      vi.useRealTimers()
      vi.restoreAllMocks()
    })

    it('should do nothing for empty data', () => {
      exportUtil.exportToCSV([], 'test')
      expect(mockCreateElement).not.toHaveBeenCalled()
    })

    it('should create download link for data', () => {
      const data = [
        { name: '张三', age: 25 },
        { name: '李四', age: 30 },
      ]
      exportUtil.exportToCSV(data, 'users')

      expect(mockCreateElement).toHaveBeenCalledWith('a')
      expect(clickSpy).toHaveBeenCalled()
      expect(mockAppendChild).toHaveBeenCalled()

      // downloadBlob uses setTimeout(100ms) to clean up DOM
      vi.advanceTimersByTime(150)
      expect(mockRemoveChild).toHaveBeenCalled()
    })

    it('should use custom headers', () => {
      const data = [
        { name: '张三', age: 25 },
      ]
      const headers = { name: '姓名', age: '年龄' }

      exportUtil.exportToCSV(data, 'users', headers)
      expect(mockCreateElement).toHaveBeenCalledWith('a')
      expect(clickSpy).toHaveBeenCalled()
    })

    it('should handle values with commas', () => {
      const data = [
        { name: '张三,Jr', age: 25 },
      ]
      // Should not throw
      exportUtil.exportToCSV(data, 'test')
      expect(clickSpy).toHaveBeenCalled()
    })

    it('should handle null/undefined values', () => {
      const data = [
        { name: null, age: undefined },
      ] as any
      exportUtil.exportToCSV(data, 'test')
      expect(clickSpy).toHaveBeenCalled()
    })
  })

  // ==================== downloadBlob → triggerDownload migration ====================

  describe('downloadBlob → triggerDownload', () => {
    it('triggerDownload is available from @/api/export', async () => {
      const mod = await import('@/api/export')
      expect(mod.triggerDownload).toBeDefined()
      expect(typeof mod.triggerDownload).toBe('function')
    })

    it('延迟释放 objectURL，避免大导出被立即回收', async () => {
      vi.useFakeTimers()
      const createObjectURL = vi.fn(() => 'blob:mock-url')
      const revokeObjectURL = vi.fn()
      const click = vi.fn()
      const createSpy = vi.spyOn(document, 'createElement').mockReturnValue({
        href: '',
        download: '',
        style: {},
        click,
      } as any)
      const appendSpy = vi.spyOn(document.body, 'appendChild').mockImplementation((n) => n)
      const removeSpy = vi.spyOn(document.body, 'removeChild').mockImplementation((n) => n)
      ;(window.URL as any).createObjectURL = createObjectURL
      ;(window.URL as any).revokeObjectURL = revokeObjectURL

      const mod = await import('@/api/export')
      mod.triggerDownload(new Blob(['x']), '台账.xlsx')

      expect(click).toHaveBeenCalled()
      // 关键：click 之后不能立即 revoke，否则 Electron 大文件会拿到空/半截内容
      expect(revokeObjectURL).not.toHaveBeenCalled()
      vi.advanceTimersByTime(100)
      expect(revokeObjectURL).toHaveBeenCalledWith('blob:mock-url')

      vi.runOnlyPendingTimers()
      vi.useRealTimers()
      createSpy.mockRestore()
      appendSpy.mockRestore()
      removeSpy.mockRestore()
    })
  })
})
