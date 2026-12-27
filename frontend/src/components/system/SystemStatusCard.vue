<template>
  <el-card class="sys-status-card" data-test="system-status-card">
    <template #header>
      <div class="status-head">
        <div class="status-head-left">
          <span class="status-title">系统当日状态</span>
          <div class="status-sub" data-test="status-subtitle">{{ subTitle }}</div>
        </div>
        <div class="status-actions">
          <el-button
            size="small"
            :loading="loading"
            data-test="btn-status-refresh"
            @click="refresh"
          >
            刷新
          </el-button>
          <el-button
            size="small"
            type="primary"
            data-test="btn-status-diagnostics"
            @click="exportDiagnostics"
          >
            生成诊断包
          </el-button>
        </div>
      </div>
    </template>

    <div
      v-if="loadError"
      class="status-banner status-banner--unknown"
      data-test="status-load-error"
    >
      {{ loadError }}
    </div>
    <template v-else>
      <div class="status-banner" :class="overallClass" data-test="status-overall">
        {{ overallText }}
      </div>
      <ul class="status-list">
        <li v-for="item in viewItems" :key="item.key" class="status-item" :data-key="item.key">
          <div class="status-item-head">
            <el-tag :type="tagType(item.level)" size="small">{{ levelText(item.level) }}</el-tag>
            <span class="status-item-label">{{ item.label }}</span>
            <span class="status-item-value">{{ item.value }}</span>
          </div>
          <div class="status-item-meaning">含义：{{ item.meaning }}</div>
          <div v-if="item.next_step" class="status-item-next">下一步：{{ item.next_step }}</div>
          <el-button
            v-if="item.actionRoute"
            link
            type="primary"
            size="small"
            class="status-item-action"
            @click="goRoute(item.actionRoute)"
          >
            {{ item.actionLabel }}
          </el-button>
        </li>
      </ul>
    </template>
  </el-card>
</template>

<script setup lang="ts">
/**
 * 系统当日状态卡（管理员支持能力 §1 / S2）。
 *
 * - 仅管理员可见（挂载方用 v-if="isAdmin" 控制；组件本身不判角色）；
 * - 9 项固定结构，`unknown` 独立配色（"取不到"不能显示成"正常"）；
 * - 进入拉一次，之后每 5 分钟轮询；页面不可见时暂停；卸载清理定时器；
 * - 「生成诊断包」统一走 utils/diagnosticsExport（§2 / S3）。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { getSystemStatusCard } from '@/api/systemStatus'
import type { StatusCardData, StatusItem, StatusLevel } from '@/api/systemStatus'
import { useRouterSafe } from '@/composables/useRouterSafe'
import { openDiagnosticsExport } from '@/utils/diagnosticsExport'

/** 轮询间隔：5 分钟（与方案 §1.3「每 5 分钟自动更新」一致） */
const REFRESH_INTERVAL_MS = 5 * 60 * 1000

const LOAD_ERROR_TEXT = '状态卡暂时取不到数据（不等于正常），请点「刷新」重试。'

type TagType = 'primary' | 'success' | 'warning' | 'info' | 'danger'

const LEVEL_TAG: Record<StatusLevel, TagType> = {
  ok: 'success',
  warn: 'warning',
  error: 'danger',
  unknown: 'info',
}

const LEVEL_TEXT: Record<StatusLevel, string> = {
  ok: '正常',
  warn: '留意',
  error: '异常',
  unknown: '取不到',
}

interface ViewItem extends StatusItem {
  actionRoute: string
  actionLabel: string
}

const { pushSafe } = useRouterSafe()

const card = ref<StatusCardData | null>(null)
const loading = ref(false)
const loadError = ref('')
let timer: ReturnType<typeof setInterval> | null = null

const items = computed<StatusItem[]>(() => card.value?.items ?? [])

const viewItems = computed<ViewItem[]>(() =>
  items.value.map((item) => ({
    ...item,
    actionRoute: item.action?.route ?? '',
    actionLabel: item.action?.label ?? '',
  }))
)

const overallLevel = computed<StatusLevel>(() => card.value?.overall ?? 'unknown')

const counts = computed<Record<StatusLevel, number>>(() => {
  const result: Record<StatusLevel, number> = { ok: 0, warn: 0, error: 0, unknown: 0 }
  for (const item of items.value) {
    result[item.level] += 1
  }
  return result
})

const overallText = computed(() => {
  if (overallLevel.value === 'error')
    return `❌ 有 ${counts.value.error} 项必须处理，请按卡片提示操作`
  if (overallLevel.value === 'warn') return `⚠️ 有 ${counts.value.warn} 项需要留意，建议今天处理`
  if (overallLevel.value === 'unknown') {
    return `❓ 有 ${counts.value.unknown} 项暂时取不到数据（不等于正常，可点「刷新」重试）`
  }
  return '✅ 今天一切正常，不需要处理'
})

const overallClass = computed(() => `status-banner--${overallLevel.value}`)

const subTitle = computed(() => {
  if (!card.value) return '正在读取…'
  return `数据截至 ${formatTime(card.value.generated_at)} · 每 5 分钟自动更新`
})

function pad2(value: number): string {
  return String(value).padStart(2, '0')
}

function formatTime(iso: string): string {
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return (
    `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())} ` +
    `${pad2(date.getHours())}:${pad2(date.getMinutes())}`
  )
}

function tagType(level: StatusLevel): TagType {
  return LEVEL_TAG[level]
}

function levelText(level: StatusLevel): string {
  return LEVEL_TEXT[level]
}

function goRoute(route: string): void {
  pushSafe(route)
}

async function refresh(): Promise<void> {
  loading.value = true
  try {
    card.value = await getSystemStatusCard()
    loadError.value = ''
  } catch {
    card.value = null
    loadError.value = LOAD_ERROR_TEXT
  } finally {
    loading.value = false
  }
}

function exportDiagnostics(): void {
  void openDiagnosticsExport()
}

function startTimer(): void {
  if (timer !== null) return
  timer = setInterval(() => {
    void refresh()
  }, REFRESH_INTERVAL_MS)
}

function stopTimer(): void {
  if (timer === null) return
  clearInterval(timer)
  timer = null
}

function onVisibilityChange(): void {
  if (document.visibilityState === 'hidden') {
    stopTimer()
    return
  }
  void refresh()
  startTimer()
}

onMounted(() => {
  void refresh()
  startTimer()
  document.addEventListener('visibilitychange', onVisibilityChange)
})

onUnmounted(() => {
  stopTimer()
  document.removeEventListener('visibilitychange', onVisibilityChange)
})
</script>

<style scoped>
.sys-status-card {
  margin-bottom: 16px;
}

.status-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
}

.status-title {
  font-size: 16px;
  font-weight: 600;
}

.status-sub {
  margin-top: 4px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.status-actions {
  display: flex;
  gap: 8px;
}

.status-banner {
  padding: 10px 12px;
  border-radius: 6px;
  font-size: 14px;
  margin-bottom: 12px;
}

.status-banner--ok {
  background: var(--el-color-success-light-9);
  color: var(--el-color-success);
}

.status-banner--warn {
  background: var(--el-color-warning-light-9);
  color: var(--el-color-warning);
}

.status-banner--error {
  background: var(--el-color-danger-light-9);
  color: var(--el-color-danger);
}

.status-banner--unknown {
  background: var(--el-fill-color-light);
  color: var(--el-text-color-secondary);
}

.status-list {
  list-style: none;
  margin: 0;
  padding: 0;
}

.status-item {
  padding: 10px 0;
  border-bottom: 1px solid var(--el-border-color-lighter);
}

.status-item:last-child {
  border-bottom: none;
}

.status-item-head {
  display: flex;
  align-items: center;
  gap: 8px;
}

.status-item-label {
  font-weight: 600;
}

.status-item-value {
  margin-left: auto;
  color: var(--el-text-color-primary);
}

.status-item-meaning,
.status-item-next {
  margin-top: 4px;
  font-size: 13px;
  color: var(--el-text-color-regular);
}

.status-item-action {
  margin-top: 4px;
}
</style>
