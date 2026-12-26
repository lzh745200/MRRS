/**
 * 中心/基层单位接口（B4）
 *
 * - 汇总中心（center_admin）：单位列表 / 创建 / 详情、单位表单授权查询与保存
 * - 基层单位（unit_admin / filler）：查看本单位信息与授权
 */
import { get, patch, post, put } from '@/api/request'

export type UnitType = 'center' | 'grassroots'
export type UnitStatus = 'active' | 'inactive'
export type UnitGrantLevel = 'view' | 'edit' | 'none'

export interface UnitItem {
  id: number
  unit_code: string
  name: string
  unit_type: UnitType
  parent_id: number | null
  status: UnitStatus
  legacy_organization_id: number | null
  created_at?: string | null
  updated_at?: string | null
}

export interface UnitGrantItem {
  id?: number
  unit_id?: number
  form_code: string
  grant_level: UnitGrantLevel
  updated_by?: number | null
  updated_at?: string | null
}

export interface UnitListResult {
  items: UnitItem[]
  total: number
}

export interface UnitGrantsResult {
  items: UnitGrantItem[]
  total: number
}

export interface CreateUnitPayload {
  unit_code: string
  name: string
  unit_type: UnitType
  parent_id?: number | null
  legacy_organization_id?: number | null
}

export interface UnitUpdatePayload {
  name?: string
  status?: UnitStatus
  parent_id?: number | null
  legacy_organization_id?: number | null
}

export interface GrantDraft {
  form_code: string
  grant_level: UnitGrantLevel
}

export interface MyUnitData {
  unit: UnitItem
  principal_type: string
  grants: UnitGrantItem[]
}

export const UNIT_TYPE_LABELS: Record<UnitType, string> = {
  center: '汇总中心',
  grassroots: '基层单位',
}

export const GRANT_LEVEL_LABELS: Record<UnitGrantLevel, string> = {
  edit: '可编辑',
  view: '只读',
  none: '不可见',
}

/** 汇总中心：单位列表（不传参数时取默认分页） */
export function fetchCenterUnits(params: Record<string, unknown> = {}): Promise<UnitListResult> {
  return get('/center/units', params)
}

/** 汇总中心：登记新单位 */
export function createCenterUnit(payload: CreateUnitPayload): Promise<UnitItem> {
  return post('/center/units', payload)
}

/** 汇总中心：更新单位名称/状态/上级/旧组织映射（unit_code 不可变） */
export function updateCenterUnit(unitId: number, payload: UnitUpdatePayload): Promise<UnitItem> {
  return patch(`/center/units/${unitId}`, payload)
}

/** 汇总中心：读取某单位表单授权 */
export function fetchUnitGrants(unitId: number): Promise<UnitGrantsResult> {
  return get(`/center/units/${unitId}/grants`)
}

/** 汇总中心：保存某单位表单授权（按 form_code 合并 upsert） */
export function saveUnitGrants(unitId: number, grants: GrantDraft[]): Promise<UnitGrantsResult> {
  return put(`/center/units/${unitId}/grants`, {
    grants: grants.map((g) => ({ form_code: g.form_code, grant_level: g.grant_level })),
  })
}

/** 基层单位：查看本单位与本单位授权 */
export function fetchMyUnit(): Promise<MyUnitData> {
  return get('/unit/me')
}
