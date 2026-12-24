import { describe, it, expect, beforeEach } from 'vitest'
import {
  SELECTED_SPACE_KEY,
  PENDING_SPACE_KEY,
  CURRENT_SPACE_KEY,
  decodeJwtPayload,
  getTokenSpaceId,
  getSelectedSpaceId,
  setSelectedSpaceId,
  getPendingSpaceId,
  setPendingSpaceId,
  clearPendingSpaceId,
  getCurrentSpaceId,
  setCurrentSpaceId,
  clearCurrentSpace,
  resolveSessionSpaceId,
} from '@/utils/dataSpace'

/** 构造一个仅用于解析的 JWT（签名段无意义） */
function tokenWithPayload(payload: unknown, signature = 'sig'): string {
  const encode = (value: unknown) =>
    btoa(JSON.stringify(value)).replace(/=+$/, '').replace(/\+/g, '-').replace(/\//g, '_')
  return `${encode({ alg: 'HS256', typ: 'JWT' })}.${encode(payload)}.${signature}`
}

beforeEach(() => {
  sessionStorage.clear()
  localStorage.clear()
})

describe('decodeJwtPayload', () => {
  it('解析标准/URL 安全 base64url payload', () => {
    const token = tokenWithPayload({ space_id: 'space-1', sub: 'u1' })
    expect(decodeJwtPayload(token)).toEqual({ space_id: 'space-1', sub: 'u1' })
  })

  it('缺少 payload 段返回 null', () => {
    expect(decodeJwtPayload('onlyheader')).toBeNull()
    expect(decodeJwtPayload('header..sig')).toBeNull()
  })

  it('payload 不是合法 JSON 返回 null（catch 分支）', () => {
    expect(decodeJwtPayload('a.!!!not-base64!!!.c')).toBeNull()
    expect(decodeJwtPayload(`a.${btoa('not-json')}.c`)).toBeNull()
  })

  it('JSON 解析为 null / 标量时返回 null', () => {
    expect(decodeJwtPayload(`a.${btoa('null')}.c`)).toBeNull()
    expect(decodeJwtPayload(`a.${btoa('123')}.c`)).toBeNull()
  })

  it('需要补齐 base64 padding 的 payload 也能解析', () => {
    const payload = { space_id: 'a' }
    const raw = btoa(JSON.stringify(payload)) // 含 = padding
    expect(decodeJwtPayload(`h.${raw}.s`)).toEqual(payload)
  })
})

describe('getTokenSpaceId', () => {
  it('空 token 返回 null', () => {
    expect(getTokenSpaceId(null)).toBeNull()
    expect(getTokenSpaceId(undefined)).toBeNull()
    expect(getTokenSpaceId('')).toBeNull()
  })

  it('从 space_id 声明读取并 trim', () => {
    expect(getTokenSpaceId(tokenWithPayload({ space_id: '  s1  ' }))).toBe('s1')
  })

  it('没有 space_id 时回退 spaceId 声明', () => {
    expect(getTokenSpaceId(tokenWithPayload({ spaceId: 's2' }))).toBe('s2')
  })

  it('声明缺失/非字符串/空白返回 null', () => {
    expect(getTokenSpaceId(tokenWithPayload({ sub: 'u' }))).toBeNull()
    expect(getTokenSpaceId(tokenWithPayload({ space_id: 123 }))).toBeNull()
    expect(getTokenSpaceId(tokenWithPayload({ space_id: '   ' }))).toBeNull()
  })

  it('无法解析的 token 返回 null', () => {
    expect(getTokenSpaceId('not-a-jwt')).toBeNull()
  })
})

describe('selected / pending / current 空间存储', () => {
  it('selected 默认空串，写入后可在 sessionStorage 读出', () => {
    expect(getSelectedSpaceId()).toBe('')
    setSelectedSpaceId('s1')
    expect(getSelectedSpaceId()).toBe('s1')
    expect(sessionStorage.getItem(SELECTED_SPACE_KEY)).toBe('s1')
  })

  it('pending 默认为空，可写入并清除', () => {
    expect(getPendingSpaceId()).toBe('')
    setPendingSpaceId('s2')
    expect(getPendingSpaceId()).toBe('s2')
    expect(sessionStorage.getItem(PENDING_SPACE_KEY)).toBe('s2')
    clearPendingSpaceId()
    expect(getPendingSpaceId()).toBe('')
  })

  it('current 默认为空，可写入', () => {
    expect(getCurrentSpaceId()).toBe('')
    setCurrentSpaceId('s3')
    expect(getCurrentSpaceId()).toBe('s3')
    expect(sessionStorage.getItem(CURRENT_SPACE_KEY)).toBe('s3')
  })

  it('clearCurrentSpace 同时清除 current 与 pending', () => {
    setCurrentSpaceId('s3')
    setPendingSpaceId('s2')
    clearCurrentSpace()
    expect(getCurrentSpaceId()).toBe('')
    expect(getPendingSpaceId()).toBe('')
  })
})

describe('resolveSessionSpaceId', () => {
  it('token 声明优先，写入 current 并返回', () => {
    const token = tokenWithPayload({ space_id: 'claim' })
    expect(resolveSessionSpaceId(token)).toBe('claim')
    expect(getCurrentSpaceId()).toBe('claim')
  })

  it('token 无声明时使用 declared（trim），再回退 fallback，最后 default', () => {
    const token = tokenWithPayload({})
    expect(resolveSessionSpaceId(token, '  declared  ')).toBe('declared')
    expect(getCurrentSpaceId()).toBe('declared')
    expect(resolveSessionSpaceId(token, undefined, 'fallback')).toBe('fallback')
    expect(resolveSessionSpaceId(token)).toBe('default')
    expect(getCurrentSpaceId()).toBe('default')
  })

  it('declared 非字符串忽略（回落 fallback）', () => {
    const token = tokenWithPayload({})
    expect(resolveSessionSpaceId(token, 123, 'fb')).toBe('fb')
  })

  it('声明冲突（claim 非 default、fallback=default、declared 不同）时以令牌为准且不写 current', () => {
    const token = tokenWithPayload({ space_id: 'claim' })
    expect(resolveSessionSpaceId(token, 'declared', 'default')).toBe('claim')
    expect(getCurrentSpaceId()).toBe('')
  })

  it('fallback 非 default 时不走冲突短路，正常写入', () => {
    const token = tokenWithPayload({ space_id: 'claim' })
    expect(resolveSessionSpaceId(token, 'declared', 'other')).toBe('claim')
    expect(getCurrentSpaceId()).toBe('claim')
  })

  it('claim 为 default 时不走冲突短路，正常写入', () => {
    const token = tokenWithPayload({ space_id: 'default' })
    expect(resolveSessionSpaceId(token, 'declared', 'default')).toBe('default')
    expect(getCurrentSpaceId()).toBe('default')
  })

  it('declared 缺失或与 claim 一致时不走冲突短路，正常写入', () => {
    const token = tokenWithPayload({ space_id: 'claim' })
    expect(resolveSessionSpaceId(token, undefined, 'default')).toBe('claim')
    expect(getCurrentSpaceId()).toBe('claim')
    sessionStorage.clear()
    expect(resolveSessionSpaceId(token, 'claim', 'default')).toBe('claim')
    expect(getCurrentSpaceId()).toBe('claim')
  })

  it('没有 claim 时不会进入冲突短路（fallback=default）', () => {
    const token = tokenWithPayload({})
    expect(resolveSessionSpaceId(token, 'declared', 'default')).toBe('declared')
    expect(getCurrentSpaceId()).toBe('declared')
  })
})
