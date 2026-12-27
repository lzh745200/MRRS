/**
 * utils/importErrorHints.ts 测试：关键词映射与兜底。
 */
import { describe, it, expect } from 'vitest'
import { hintFor } from '@/utils/importErrorHints'

describe('utils/importErrorHints', () => {
  it.each([
    ['常住人口必须是有限数字，不能为 NaN 或无穷大', '有效数字'],
    ['常住人口必须是数字', '不是数字'],
    ['总户数必须是整数', '小数'],
    ['村名必须是文本', '填了数字'],
    ['备注长度不能超过 50 个字符', '文字太长'],
    ['是否示范村只能填写“是”或“否”', '不认识的选项'],
    ['补助金额不能为负数', '负数'],
    ['常住人口不能超过总人数', '超过了总人数'],
    ['总人数必须大于 0', '0 或负数'],
  ])('按关键词匹配：%s', (message, featurePart) => {
    expect(hintFor(message).feature).toContain(featurePart)
    expect(hintFor(message).fix.length).toBeGreaterThan(0)
  })

  it('无法匹配时给兜底提示', () => {
    const hint = hintFor('未填写可写入的字段')
    expect(hint.feature).toBe('这一格不符合模板要求')
    expect(hint.fix).toContain('对照模板')
  })

  it('空消息也能兜底', () => {
    expect(hintFor('').feature).toBe('这一格不符合模板要求')
    expect(hintFor(null as unknown as string).feature).toBe('这一格不符合模板要求')
  })
})
