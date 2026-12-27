/**
 * 导入错误提示映射（管理员支持能力 §5.4 C4）。
 *
 * 后端 `errors[].message` 保持原文（不改 `coerce_cell` / `validate_record` 的语义与断言）；
 * 前端按关键词给出「识别特征 / 怎么改」，与方案 §5.2 的 E1–E6 文案一致。
 */
export interface ImportErrorHint {
  feature: string
  fix: string
}

interface HintRule {
  test: RegExp
  hint: ImportErrorHint
}

const RULES: HintRule[] = [
  {
    test: /必须是有限数字/,
    hint: {
      feature: '这一格不是有效数字（NaN / 无穷大）',
      fix: '改成普通数字，不要写公式结果异常值',
    },
  },
  {
    test: /必须是数字/,
    hint: {
      feature: '这一格不是数字（可能是文字、空格或全角字符）',
      fix: '改成纯数字（如 120），不要带单位、逗号或全角数字',
    },
  },
  {
    test: /必须是整数/,
    hint: { feature: '这一格是小数', fix: '改成整数（去掉小数点）' },
  },
  {
    test: /必须是文本/,
    hint: { feature: '这一格填了数字', fix: '改成文字，或确认是否填错了列' },
  },
  {
    test: /长度不能超过/,
    hint: { feature: '文字太长', fix: '精简到规定字数以内' },
  },
  {
    test: /只能填写/,
    hint: { feature: '填了系统不认识的选项', fix: '只能填「是」或「否」' },
  },
  {
    test: /不能为负数/,
    hint: { feature: '填了负数', fix: '改成 0 或正数' },
  },
  {
    test: /不能超过总人数/,
    hint: { feature: '人数超过了总人数', fix: '核对是否填错了数字；常住人口不能大于总人口' },
  },
  {
    test: /必须大于/,
    hint: { feature: '填了 0 或负数', fix: '改成大于 0 的数字' },
  },
]

const FALLBACK: ImportErrorHint = {
  feature: '这一格不符合模板要求',
  fix: '对照模板的填写说明修改后重新导入',
}

export function hintFor(message: string): ImportErrorHint {
  const text = String(message ?? '')
  const matched = RULES.find((rule) => rule.test.test(text))
  return matched ? matched.hint : FALLBACK
}
