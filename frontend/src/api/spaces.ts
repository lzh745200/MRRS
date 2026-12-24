/**
 * 多数据空间控制面 API（v1.19.12）。
 * 所有响应经 request 封装自动解包并附带 CSRF；危险操作沿用拦截器 428 流程。
 */
import { get, post, del } from '@/api/request'
import type { AuthData } from '@/utils/authStorage'

export interface SpaceItem {
  id: string
  display_name: string
  is_default: boolean
  status?: string
  created_at?: string
}

export interface SpaceEnterResult {
  access_token: string
  token_type?: string
  user: AuthData['user']
  refresh_token?: string
  must_change_password?: boolean
}

export interface RestoreJob {
  id: string
  status: string
  target_space_id?: string
  display_name?: string
  backup_filename?: string
  error_code?: string | null
  error_message?: string | null
  preflight?: unknown
  summary?: unknown
  backup_summary?: unknown
  warnings?: string[]
  created_at?: string
  completed_at?: string | null
}

export interface RestoreJobsPage {
  items: RestoreJob[]
  total: number
}

export interface RestoreAuthorization {
  id: string | number
  grantee_user_id: string | number
  grantee_username: string
  expires_at: string
  revoked_at?: string | null
  consumed_at?: string | null
  consumed_job_id?: string | null
  created_at?: string
}

export interface SpaceReview {
  user_id: string | number
  username: string
  user_name?: string
  status: string
  reviewed_at?: string | null
}

export interface ListPage<T> {
  items: T[]
  total: number
}

function unwrap<T>(res: any): T {
  return (res?.data ?? res) as T
}

function asItems<T>(value: any): ListPage<T> {
  if (Array.isArray(value)) return { items: value as T[], total: value.length }
  return {
    items: Array.isArray(value?.items) ? (value.items as T[]) : [],
    total: Number(value?.total) || (Array.isArray(value?.items) ? value.items.length : 0),
  }
}

export async function getSpaces(): Promise<SpaceItem[]> {
  const res: any = await get('/system/spaces')
  const data = unwrap<any>(res)
  return Array.isArray(data)
    ? data
    : Array.isArray(data?.items)
      ? data.items
      : Array.isArray(data?.spaces)
        ? data.spaces
        : []
}

export async function enterSpace(spaceId: string): Promise<SpaceEnterResult> {
  const res: any = await post(`/system/spaces/${encodeURIComponent(spaceId)}/enter`)
  return unwrap<SpaceEnterResult>(res)
}

export async function getRestoreJobs(): Promise<ListPage<RestoreJob>> {
  const res: any = await get('/system/spaces/restore-jobs')
  return asItems<RestoreJob>(unwrap<any>(res))
}

export async function getRestoreAuthorizations(): Promise<ListPage<RestoreAuthorization>> {
  const res: any = await get('/system/spaces/restore-authorizations')
  return asItems<RestoreAuthorization>(unwrap<any>(res))
}

export async function createRestoreAuthorization(payload: {
  grantee_username?: string
  grantee_user_id?: string | number
  expires_at: string
  note?: string
}): Promise<RestoreAuthorization> {
  const res: any = await post('/system/spaces/restore-authorizations', payload)
  return unwrap<RestoreAuthorization>(res)
}

export async function revokeRestoreAuthorization(id: string | number): Promise<void> {
  await del(`/system/spaces/restore-authorizations/${encodeURIComponent(String(id))}`)
}

export async function getSpaceReviews(spaceId: string): Promise<ListPage<SpaceReview>> {
  const res: any = await get(`/system/spaces/${encodeURIComponent(spaceId)}/reviews`)
  return asItems<SpaceReview>(unwrap<any>(res))
}

export async function reviewRestoredSpaceUser(
  spaceId: string,
  userId: string | number,
  decision: 'approve' | 'deactivate',
  note?: string
): Promise<any> {
  const res: any = await post(
    `/system/spaces/${encodeURIComponent(spaceId)}/reviews/${encodeURIComponent(String(userId))}`,
    { decision, ...(note ? { note } : {}) }
  )
  return unwrap<any>(res)
}

export interface RestoreSpacePayload {
  display_name: string
  grant_id?: string | number
  /** 新空间恢复使用备份文件（upload）或控制面可见的服务器备份文件名 */
  backup_file?: File
  backup_filename?: string
  password?: string
  note?: string
  confirmPassword?: string
}

/**
 * 创建“恢复为新空间”任务。
 * 使用 multipart 上传时字段为 backup_file、display_name、可选 grant_id；
 * 已有备份路径走 JSON restore（backup_filename 等按控制面约定）。
 * X-Confirm-Password 只放在本次请求头，不写入表单或日志。
 */
export async function restoreAsNewSpace(
  payload: RestoreSpacePayload
): Promise<{ job_id: string; target_space_id: string; status: string; display_name?: string }> {
  const { confirmPassword, backup_file, password, ...rest } = payload
  const headers: Record<string, string> = {}
  if (confirmPassword) headers['X-Confirm-Password'] = confirmPassword
  if (backup_file) {
    const form = new FormData()
    form.append('backup_file', backup_file)
    form.append('display_name', rest.display_name)
    if (rest.grant_id !== undefined && rest.grant_id !== null && rest.grant_id !== '')
      form.append('grant_id', String(rest.grant_id))
    if (password) form.append('password', password)
    if (rest.note) form.append('note', rest.note)
    const res: any = await post('/system/spaces/restore/upload', form, { headers })
    return unwrap<any>(res)
  }
  // 既有备份文件名分支同样需要把备份解密密码交给服务端（仅随此次请求体发送）。
  const res: any = await post(
    '/system/spaces/restore',
    { ...rest, password: password || undefined },
    { headers }
  )
  return unwrap<any>(res)
}
