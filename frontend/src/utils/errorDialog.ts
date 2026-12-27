/**
 * 错误提示四段式解析（管理员支持能力 §4 / S5）。
 *
 * 后端 detail 约定：段间用换行分隔，段首标签固定四个：
 *   【发生了什么】… 【下一步怎么做】… 【找谁求助】… 【能否回退】…
 * 找不到任何标签（旧文案）时整体归入「发生了什么」，不报错、不丢字。
 */
export interface ErrorSections {
  what: string
  next: string
  help: string
  rollback: string
  /** 原始文案（复制提示用） */
  raw: string
}

type SectionKey = 'what' | 'next' | 'help' | 'rollback'

export const ERROR_LABELS: Record<string, SectionKey> = {
  '【发生了什么】': 'what',
  '【下一步怎么做】': 'next',
  '【找谁求助】': 'help',
  '【能否回退】': 'rollback',
}

export function parseFourPart(message: string): ErrorSections {
  const raw = String(message ?? '')
  const result: ErrorSections = { what: '', next: '', help: '', rollback: '', raw }
  let matchedAny = false
  for (const rawLine of raw.split('\n')) {
    const line = rawLine.trim()
    if (!line) continue
    const label = Object.keys(ERROR_LABELS).find((item) => line.startsWith(item))
    if (!label) continue
    result[ERROR_LABELS[label]] = line.slice(label.length).trim()
    matchedAny = true
  }
  if (!matchedAny) result.what = raw
  return result
}

/** 文案是否带四段式标签（带则用 ErrorDialog 弹窗，不带仍是 ElMessage toast）。 */
export function hasFourPartLabels(message: string): boolean {
  const raw = String(message ?? '')
  return Object.keys(ERROR_LABELS).some((label) => raw.includes(label))
}
