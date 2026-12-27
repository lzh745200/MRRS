/**
 * 诊断包导出的统一入口（三处共用：状态卡 / 错误弹窗 / 系统健康）。
 *
 * 为什么用 ElMessageBox 而不是独立 .vue 弹窗：按 vitest.config.ts 的覆盖率合并
 * 不变量，同一 .vue 被多个测试文件执行会产函数分片错位；此处用命令式弹窗，
 * 调用方只依赖本模块（.ts），没有额外共享组件。
 *
 * 文案与方案 §2.2 / §2.4 一致；409（禁词闸门）明确提示"不要反复重试"。
 */
import { ElMessage, ElMessageBox } from 'element-plus'
import { fetchDiagnosticsBundle, saveDiagnosticsBundle } from '@/api/diagnostics'

export const DIAGNOSTICS_CONFIRM_TITLE = '生成诊断包'

export const DIAGNOSTICS_CONFIRM_TEXT = [
  '将生成一个 ZIP 文件交给技术支持，用于远程排查。',
  '',
  '包含：系统状态（版本 / 迁移 / 数据库健康 / 日志概况 / 资源 / 业务状态）、最近日志（已脱敏）、SHA-256 校验单。',
  '不包含：任何密钥、口令、令牌、身份证号、手机号、绝对路径（均已打码或省略）。',
  '',
  '生成需要 5–20 秒，期间请勿关闭窗口。',
].join('\n')

export const DIAGNOSTICS_SUCCESS_TEXT = '诊断包已生成并保存（已脱敏）。请把 ZIP 文件发给技术支持。'

export const DIAGNOSTICS_BLOCKED_TEXT =
  '诊断包生成失败：为避免泄露密钥，系统中止了导出（日志中出现了密钥类内容）。' +
  '这通常说明日志里记录了不该记录的信息。下一步：请把这条提示截图发给技术支持，不要反复重试。' +
  '求助：技术支持。回退：无需回退，未导出任何文件。'

export const DIAGNOSTICS_FAILED_TEXT = '诊断包生成失败：请稍后重试；若持续失败，请联系技术支持。'

export const DIAGNOSTICS_COPY_FAILED_TEXT = '校验值复制失败，请手动复制完整校验值：'

/** 409 = 禁词闸门命中（未产出文件，不可重试）。 */
export function isLeakBlocked(error: unknown): boolean {
  const status = (error as { response?: { status?: number } } | null)?.response?.status
  return status === 409
}

async function copySha(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    // 剪贴板不可用（非安全上下文 / 被拒绝）不影响已完成的下载
    return false
  }
}

export async function openDiagnosticsExport(): Promise<void> {
  try {
    await ElMessageBox.confirm(DIAGNOSTICS_CONFIRM_TEXT, DIAGNOSTICS_CONFIRM_TITLE, {
      confirmButtonText: '开始生成',
      cancelButtonText: '取消',
      type: 'info',
    })
  } catch {
    // 用户取消：不提示、不请求
    return
  }
  try {
    const bundle = await fetchDiagnosticsBundle()
    saveDiagnosticsBundle(bundle)
    const copied = bundle.sha256 ? await copySha(bundle.sha256) : false
    const suffix =
      bundle.sha256 && copied ? ` 校验值 ${bundle.sha256.slice(0, 8)}…（已复制）` : ''
    ElMessage.success(`${DIAGNOSTICS_SUCCESS_TEXT}${suffix}`)
    if (bundle.sha256 && !copied) {
      ElMessage.warning(`${DIAGNOSTICS_COPY_FAILED_TEXT}${bundle.sha256}`)
    }
  } catch (error) {
    ElMessage.error(isLeakBlocked(error) ? DIAGNOSTICS_BLOCKED_TEXT : DIAGNOSTICS_FAILED_TEXT)
  }
}
