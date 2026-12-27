/**
 * 系统当日状态卡 API（管理员支持能力 §1）。
 *
 * GET /api/v1/system/status-card —— 仅管理员；9 项聚合；只读、不写审计。
 */
import { get } from '@/api/request'

export type StatusLevel = 'ok' | 'warn' | 'error' | 'unknown'

export interface StatusAction {
  label: string
  route: string | null
}

export interface StatusItem {
  key: string
  label: string
  level: StatusLevel
  value: string
  meaning: string
  next_step: string
  action: StatusAction | null
  evidence: Record<string, unknown>
}

export interface StatusCardData {
  generated_at: string
  overall: StatusLevel
  items: StatusItem[]
}

export async function getSystemStatusCard(): Promise<StatusCardData> {
  const res = await get<any>('/system/status-card')
  return (res?.data ?? res) as StatusCardData
}
