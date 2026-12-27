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

function textValue(value: unknown): string {
  if (typeof value === 'string') return value.trim()
  if (typeof value === 'number' && Number.isFinite(value)) return String(value)
  return ''
}

function responseHeader(headers: unknown, name: string): string {
  if (!headers || typeof headers !== 'object') return ''
  const getter = (headers as { get?: (key: string) => unknown }).get
  if (typeof getter === 'function') {
    const value = getter.call(headers, name)
    if (typeof value === 'string' && value.trim()) return value.trim()
  }
  const target = name.toLowerCase()
  for (const [key, value] of Object.entries(headers as Record<string, unknown>)) {
    if (key.toLowerCase() === target && typeof value === 'string' && value.trim()) {
      return value.trim()
    }
  }
  return ''
}

/**
 * 为「展开技术细节」构造可交给技术支持的诊断信息：HTTP 状态码、错误码、
 * 请求方法与不含查询串的路径、请求追踪号。只读展示，不改变任何业务语义。
 */
export function buildErrorTechnicalDetail(error: unknown): string {
  if (!error || typeof error !== 'object') return ''
  const record = error as {
    response?: { status?: unknown; data?: unknown; headers?: unknown }
    status?: unknown
    data?: unknown
    code?: unknown
    config?: { method?: unknown; url?: unknown }
    url?: unknown
  }
  const response =
    record.response && typeof record.response === 'object' ? record.response : undefined
  const data = response?.data ?? record.data
  const payload = data && typeof data === 'object' ? (data as Record<string, unknown>) : undefined
  const directPayload =
    record.data && typeof record.data === 'object'
      ? (record.data as Record<string, unknown>)
      : undefined
  const detail =
    payload?.detail && typeof payload.detail === 'object'
      ? (payload.detail as Record<string, unknown>)
      : undefined
  const status = typeof response?.status === 'number' ? response.status : record.status
  const code =
    textValue(record.code) ||
    textValue(directPayload?.code) ||
    textValue(payload?.code) ||
    textValue(detail?.code)
  const method = textValue(record.config?.method).toUpperCase()
  const rawUrl = textValue(record.config?.url) || textValue(record.url)
  const url = rawUrl.split(/[?#]/, 1)[0]
  const trace = responseHeader(response?.headers, 'x-request-id')

  const parts: string[] = []
  if (typeof status === 'number' && Number.isFinite(status)) parts.push(`HTTP ${status}`)
  if (code) parts.push(`code=${code}`)
  if (method || url) parts.push(`${method} ${url}`.trim())
  if (trace) parts.push(`trace=${trace}`)
  return parts.join(' | ')
}
