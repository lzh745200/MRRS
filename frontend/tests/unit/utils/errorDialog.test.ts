/**
 * utils/errorDialog.ts 测试：四段式解析与旧文案降级。
 */
import { describe, it, expect } from 'vitest'
import {
  buildErrorTechnicalDetail,
  hasFourPartLabels,
  parseFourPart,
} from '@/utils/errorDialog'

describe('utils/errorDialog.parseFourPart', () => {
  it('解析四段并保留原文', () => {
    const raw =
      '【发生了什么】备份没有成功\n【下一步怎么做】清理磁盘后重试\n【找谁求助】技术支持\n【能否回退】无需回退'
    const sections = parseFourPart(raw)
    expect(sections.what).toBe('备份没有成功')
    expect(sections.next).toBe('清理磁盘后重试')
    expect(sections.help).toBe('技术支持')
    expect(sections.rollback).toBe('无需回退')
    expect(sections.raw).toBe(raw)
  })

  it('旧文案（无标签）整体归入「发生了什么」', () => {
    const sections = parseFourPart('操作失败')
    expect(sections.what).toBe('操作失败')
    expect(sections.next).toBe('')
    expect(sections.help).toBe('')
    expect(sections.rollback).toBe('')
  })

  it('空行与无标签行被忽略', () => {
    const sections = parseFourPart('【发生了什么】出错了\n\n无关行\n【找谁求助】本机管理员')
    expect(sections.what).toBe('出错了')
    expect(sections.help).toBe('本机管理员')
    expect(sections.next).toBe('')
  })

  it('空消息返回空段', () => {
    const sections = parseFourPart('')
    expect(sections.what).toBe('')
    expect(sections.raw).toBe('')
  })

  it('null/undefined 消息按空串处理', () => {
    expect(parseFourPart(null as unknown as string).raw).toBe('')
    expect(parseFourPart(undefined as unknown as string).what).toBe('')
  })
})

describe('utils/errorDialog.hasFourPartLabels', () => {
  it('含任一段首标签即为四段式', () => {
    expect(hasFourPartLabels('【发生了什么】备份失败')).toBe(true)
    expect(hasFourPartLabels('前缀\n【找谁求助】技术支持')).toBe(true)
  })

  it('旧文案与空值返回 false', () => {
    expect(hasFourPartLabels('操作失败')).toBe(false)
    expect(hasFourPartLabels('')).toBe(false)
    expect(hasFourPartLabels(null as unknown as string)).toBe(false)
  })
})

describe('utils/errorDialog.buildErrorTechnicalDetail', () => {
  it('组装状态码、错误码、方法路径与请求追踪号，并去掉查询串', () => {
    expect(
      buildErrorTechnicalDetail({
        code: 'ERR_BAD_RESPONSE',
        response: {
          status: 500,
          data: { detail: { code: 'SERVER_CODE' } },
          headers: { 'X-Request-Id': 'trace-1' },
        },
        config: { method: 'post', url: '/api/v1/restore?token=secret#frag' },
      })
    ).toBe('HTTP 500 | code=ERR_BAD_RESPONSE | POST /api/v1/restore | trace=trace-1')
  })

  it('兼容顶层状态、数字错误码、AxiosHeaders.get 与缺少 HTTP 方法', () => {
    expect(
      buildErrorTechnicalDetail({
        status: 422,
        data: { code: 1001 },
        response: {
          data: { detail: { code: 'DETAIL_CODE' } },
          headers: { get: (name: string) => (name === 'x-request-id' ? ' trace-getter ' : '') },
        },
        url: '/api/v1/import',
      })
    ).toBe('HTTP 422 | code=1001 | /api/v1/import | trace=trace-getter')
  })

  it('仅保留 data.detail.code；缺省字段时返回空串，非对象输入安全降级', () => {
    expect(
      buildErrorTechnicalDetail({
        response: { data: { detail: { code: 'ONLY_DETAIL' } }, headers: {} },
      })
    ).toBe('code=ONLY_DETAIL')
    expect(buildErrorTechnicalDetail(new Error('network'))).toBe('')
    expect(buildErrorTechnicalDetail(null)).toBe('')
    expect(buildErrorTechnicalDetail('500')).toBe('')
  })

  it('headers.get 返回空或非字符串时回退到普通 headers；非有限数字不输出', () => {
    expect(
      buildErrorTechnicalDetail({
        performance: undefined,
        response: {
          headers: { get: () => 123, 'x-request-id': 'trace-object' },
        },
        code: Number.NaN,
      })
    ).toBe('trace=trace-object')
    expect(
      buildErrorTechnicalDetail({
        response: { headers: { get: () => ({}) } },
        config: { method: 'get', url: '?only-query' },
      })
    ).toBe('GET')
  })
})
