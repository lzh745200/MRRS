/**
 * utils/errorDialog.ts 测试：四段式解析与旧文案降级。
 */
import { describe, it, expect } from 'vitest'
import { hasFourPartLabels, parseFourPart } from '@/utils/errorDialog'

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
