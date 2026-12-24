/**
 * 多数据空间的会话辅助。
 *
 * - 登录页的“已选空间”保存在 sessionStorage，仅用于下一次登录请求，不视为凭据。
 * - 登录后的当前空间以 JWT 的 space_id 为准；响应体字段只作旧令牌兼容回退。
 * - 刷新令牌时同样校验新旧 access token 的 space_id 一致，拒绝跨空间续期。
 * - 不使用、不保存 X-Space-Id 作为授权依据。
 */
import { safeGetItem, safeSetItem, safeRemoveItem } from '@/utils/safeStorage'

export const SELECTED_SPACE_KEY = 'mrrs:selected-space'
export const PENDING_SPACE_KEY = 'mrrs:pending-space'
export const CURRENT_SPACE_KEY = 'mrrs:current-space'

export function decodeJwtPayload(token: string): Record<string, unknown> | null {
  try {
    const part = token.split('.')[1]
    if (!part) return null
    const normalized = part.replace(/-/g, '+').replace(/_/g, '/')
    const padded = normalized + '='.repeat((4 - (normalized.length % 4)) % 4)
    const parsed = JSON.parse(atob(padded))
    return parsed && typeof parsed === 'object' ? parsed : null
  } catch {
    return null
  }
}

/** 从 access token 的 space_id 声明取空间；没有声明返回 null（由调用方回退）。 */
export function getTokenSpaceId(token: string | null | undefined): string | null {
  if (!token) return null
  const payload = decodeJwtPayload(token)
  const value = payload?.space_id ?? payload?.spaceId
  return typeof value === 'string' && value.trim() ? value.trim() : null
}

export function getSelectedSpaceId(): string {
  return safeGetItem(SELECTED_SPACE_KEY, 'session') || ''
}

export function setSelectedSpaceId(spaceId: string): void {
  safeSetItem(SELECTED_SPACE_KEY, spaceId, 'session')
}

export function getPendingSpaceId(): string {
  return safeGetItem(PENDING_SPACE_KEY, 'session') || ''
}

export function setPendingSpaceId(spaceId: string): void {
  safeSetItem(PENDING_SPACE_KEY, spaceId, 'session')
}

export function clearPendingSpaceId(): void {
  safeRemoveItem(PENDING_SPACE_KEY, 'session')
}

export function getCurrentSpaceId(): string {
  return safeGetItem(CURRENT_SPACE_KEY, 'session') || ''
}

export function setCurrentSpaceId(spaceId: string): void {
  safeSetItem(CURRENT_SPACE_KEY, spaceId, 'session')
}

export function clearCurrentSpace(): void {
  safeRemoveItem(CURRENT_SPACE_KEY, 'session')
  safeRemoveItem(PENDING_SPACE_KEY, 'session')
}

/** 用 JWT 声明纠偏已保存的当前空间；无声明时沿用响应/所选值。 */
export function resolveSessionSpaceId(
  token: string,
  declared?: unknown,
  fallback?: string
): string {
  const claimed = getTokenSpaceId(token)
  const value = claimed || (typeof declared === 'string' && declared.trim() ? declared.trim() : '')
  const resolved = value || fallback || 'default'
  if (
    claimed &&
    fallback &&
    claimed !== 'default' &&
    fallback === 'default' &&
    declared &&
    claimed !== declared
  ) {
    // 令牌声明与响应声明冲突时仍以令牌为准。
    return claimed
  }
  setCurrentSpaceId(resolved)
  return resolved
}
