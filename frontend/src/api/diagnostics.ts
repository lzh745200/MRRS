/**
 * 诊断包 API（管理员支持能力 §2 / S3）。
 *
 * GET /api/v1/system/diagnostics/bundle —— 仅管理员；返回 ZIP。
 * - 200：响应头 X-Bundle-Sha256 给出与 checksums.txt 同源的校验值；
 * - 409：禁词闸门命中（未产出文件），**不应重试**。
 */
import request, { downloadBlob, parseContentDisposition } from '@/api/request'

export interface DiagnosticsBundle {
  blob: Blob
  sha256: string
  fileName: string
}

export async function fetchDiagnosticsBundle(): Promise<DiagnosticsBundle> {
  const response = await request.get('/system/diagnostics/bundle', { responseType: 'blob' })
  const headers = (response.headers ?? {}) as Record<string, string>
  return {
    blob: response.data as Blob,
    sha256: String(headers['x-bundle-sha256'] ?? ''),
    fileName: parseContentDisposition(headers, 'diagnostics.zip'),
  }
}

export function saveDiagnosticsBundle(bundle: DiagnosticsBundle): void {
  downloadBlob(bundle.blob, bundle.fileName)
}
