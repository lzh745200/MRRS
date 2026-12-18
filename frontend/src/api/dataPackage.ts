/**
 * Data Package API
 * 数据包管理API - 导入导出功能
 */
import { get, post, apiRequest } from '@/api/request'
import type {
  DataPackage,
  DataPackageExportRequest,
  DataPackageExportResult,
  DataPackageImportResult,
  DataPackageValidationResult,
  DataPackagePreviewData,
  DataPackageConfirmRequest,
  DataPackageConfirmResult,
  DataPackageListResponse,
  ImportExportHistory,
} from '@/types/organization'

const BASE_URL = '/data-packages'

/**
 * 获取数据包列表
 */
export async function getDataPackages(params?: {
  page?: number
  page_size?: number
  org_id?: number
  status?: string
}): Promise<DataPackageListResponse> {
  const response = await get(BASE_URL, params)
  return response
}

/**
 * 获取数据包详情
 */
export async function getDataPackage(id: number): Promise<DataPackage> {
  const response = await get(`${BASE_URL}/${id}`)
  return response
}

/**
 * 导出数据包
 */
export async function exportDataPackage(
  data: DataPackageExportRequest
): Promise<DataPackageExportResult> {
  const response = await post(`${BASE_URL}/export`, data)
  return response
}

/**
 * 导入数据包
 */
export async function importDataPackage(
  file: File,
  orgId?: number
): Promise<DataPackageImportResult> {
  const formData = new FormData()
  formData.append('file', file)

  const params: Record<string, unknown> = {}
  if (orgId) {
    params.org_id = orgId
  }

  const response = await post(`${BASE_URL}/import`, formData, {
    params,
    headers: {
      'Content-Type': 'multipart/form-data',
    },
  })
  return response
}

/**
 * 验证数据包
 */
export async function validateDataPackage(id: number): Promise<DataPackageValidationResult> {
  const response = await post(`${BASE_URL}/${id}/validate`)
  return response
}

/**
 * 预览数据包内容
 */
/** 预览响应：可能是裸数组，也可能包一层 { data: [...] }（后端两种历史形态都出现过） */
export interface DataPackagePreviewPayload {
  data?: DataPackagePreviewData[]
}

export async function previewDataPackage(
  id: number
): Promise<DataPackagePreviewData[] | DataPackagePreviewPayload> {
  const response = await get(`${BASE_URL}/${id}/preview`)
  return response
}

/**
 * 确认导入数据
 */
export async function confirmImport(
  id: number,
  data?: DataPackageConfirmRequest
): Promise<DataPackageConfirmResult> {
  const response = await post(`${BASE_URL}/${id}/confirm`, data || {})
  return response
}

/**
 * 确认导入失败时的可读文案（F1）。
 *
 * 后端 `confirm_import` 在事务回滚等内部失败时返回 HTTP 200 + `success:false`
 * （错误明细在 `errors[0].message` 或字符串），调用方必须检查 `success` 并展示本函数结果，
 * 不能只看 HTTP 状态就当成功。
 */
export function confirmResultError(result: any, fallback = '导入失败'): string {
  const first = result?.errors?.[0]
  const firstText = typeof first === 'string' ? first : first?.message
  return firstText || result?.message || fallback
}

/** 导入演练：单个数据类型的差异清单（长期项「两阶段导入」第一阶段） */
export interface DataPackageDryRunTypeReport {
  data_type: string
  total: number
  accepted: number
  rejected: number
  existing: number
  to_create: number
  to_update: number
  id_samples: number[]
}

/** 导入演练报告：只读，不写库、不改包状态 */
export interface DataPackageDryRunReport {
  success: boolean
  package_id: number
  package_code: string
  status: string
  overwrite_existing: boolean
  types: DataPackageDryRunTypeReport[]
  total_records: number
  total_to_create: number
  total_to_update: number
  total_rejected: number
  rejected: Array<{ data_type: string; row: number; message: string }>
  message: string
}

/**
 * 导入演练（只读）：先看「将新增 / 将覆盖 / 将被拒」，再决定是否 confirm。
 */
export async function dryRunDataPackage(
  id: number,
  data?: DataPackageConfirmRequest
): Promise<DataPackageDryRunReport> {
  const response = await post(`${BASE_URL}/${id}/dry-run`, data || {})
  return response
}

/**
 * 下载数据包
 */
export async function downloadDataPackage(id: number): Promise<Blob> {
  return apiRequest<Blob>({
    method: 'GET',
    url: `${BASE_URL}/${id}/download`,
    responseType: 'blob',
  })
}

/** 下发结果：副本归属目标下级单位，含下载副本所需 package_id / file_name */
export interface DataPackageDistributeResult {
  package_id: number
  package_code: string
  org_id: number
  org_code: string | null
  org_name: string | null
  file_name: string | null
  file_size: number | null
  checksum: string | null
  record_count: number | null
  data_types: string[]
  source_package_id: number
  source_package_code: string | null
  reused: boolean
  download_url: string
}

/**
 * 下发已恢复（导入完成）的数据包给对应的下级单位
 *
 * 上级恢复下级数据包后调用：生成归属来源下级单位的副本（type=task），
 * 下级单位用户可在本单位数据包列表查看并下载/导入；返回副本信息供上级下载拷贝。
 */
export async function distributeDataPackage(
  id: number,
  data?: { target_org_id?: number; note?: string }
): Promise<DataPackageDistributeResult> {
  const response = await post(`${BASE_URL}/${id}/distribute`, data || {})
  return response
}

/**
 * 删除数据包
 */
export async function deleteDataPackage(id: number, reason?: string): Promise<{ message: string }> {
  return apiRequest({
    method: 'DELETE',
    url: `${BASE_URL}/${id}`,
    params: reason ? { reason } : undefined,
  })
}

/**
 * 获取数据包操作历史
 */
export async function getPackageHistory(
  id: number,
  params?: {
    page?: number
    page_size?: number
  }
): Promise<{
  package_id: number
  items: ImportExportHistory[]
}> {
  const response = await get(`${BASE_URL}/${id}/history`, params)
  return response
}

/**
 * 一键报告
 */
export async function oneClickReport(data: Record<string, any>): Promise<any> {
  const response = await post(`${BASE_URL}/one-click-report`, data)
  return response
}

/**
 * 预览导出数据
 */
export async function previewExport(data: Record<string, any>): Promise<any> {
  const response = await post(`${BASE_URL}/preview`, data)
  return response
}

/**
 * 获取下载URL
 */
export function getDownloadUrl(id: number): string {
  // 与 request.ts / projects.ts 保持同一前缀约定：VITE_API_BASE_URL 缺省为 '/api/v1'。
  // 旧实现写死 `'' + /api/v1`，一旦 VITE_API_BASE_URL 配了含 /api/v1 的值就会
  // 拼出 /api/v1/api/v1/... 导致下载 404。
  return `${import.meta.env.VITE_API_BASE_URL || '/api/v1'}${BASE_URL}/${id}/download`
}
