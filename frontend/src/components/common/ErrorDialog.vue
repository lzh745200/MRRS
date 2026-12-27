<template>
  <div v-if="modelValue" class="error-dialog-mask" data-test="error-dialog">
    <div class="error-dialog" role="dialog" aria-modal="true">
      <div class="error-dialog-title">操作没有完成</div>

      <div class="error-dialog-body">
        <p class="err-what" data-test="err-what">{{ sections.what }}</p>
        <p v-if="sections.next" class="err-line" data-test="err-next">
          <span class="err-label">下一步：</span>{{ sections.next }}
        </p>
        <p v-if="sections.help" class="err-line" data-test="err-help">
          <span class="err-label">找谁求助：</span>{{ sections.help }}
        </p>
        <p v-if="sections.rollback" class="err-line" data-test="err-rollback">
          <span class="err-label">能否回退：</span>{{ sections.rollback }}
        </p>

        <div v-if="techDetail" class="err-tech">
          <button
            type="button"
            class="err-tech-toggle"
            data-test="err-tech-toggle"
            @click="toggleTech"
          >
            {{ techOpen ? '收起技术细节' : '展开技术细节' }}
          </button>
          <pre v-if="techOpen" class="err-tech-body" data-test="err-tech-body">{{
            techDetail
          }}</pre>
        </div>
      </div>

      <div class="error-dialog-actions">
        <el-button v-if="canDiagnose" size="small" data-test="err-diagnose" @click="onDiagnose">
          生成诊断包
        </el-button>
        <el-button size="small" data-test="err-copy" @click="onCopy">复制提示</el-button>
        <el-button size="small" type="primary" data-test="err-close" @click="close"
          >知道了</el-button
        >
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
/**
 * 错误提示弹窗（管理员支持能力 §4 / S5）。
 *
 * - 四段式解析走 utils/errorDialog.ts；旧文案整体落在「发生了什么」；
 * - 技术细节（错误码 / 异常类名 / trace id）折叠，供技术支持使用；
 * - `生成诊断包` 仅管理员渲染（由调用方传 canDiagnose，组件本身不判角色）；
 * - 三按钮固定：[生成诊断包]（可选）[复制提示] [知道了]。
 */
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { parseFourPart } from '@/utils/errorDialog'
import { openDiagnosticsExport } from '@/utils/diagnosticsExport'

const props = withDefaults(
  defineProps<{
    modelValue: boolean
    message: string
    techDetail?: string
    canDiagnose?: boolean
  }>(),
  { techDetail: '', canDiagnose: false }
)

const emit = defineEmits<{ (e: 'update:modelValue', value: boolean): void }>()

const techOpen = ref(false)
const sections = computed(() => parseFourPart(props.message))

function toggleTech(): void {
  techOpen.value = !techOpen.value
}

async function onCopy(): Promise<void> {
  try {
    await navigator.clipboard.writeText(sections.value.raw)
    ElMessage.success('提示已复制')
  } catch {
    // 剪贴板不可用时不打扰用户：文案仍可手工选中复制
  }
}

function onDiagnose(): void {
  void openDiagnosticsExport()
}

function close(): void {
  emit('update:modelValue', false)
}
</script>

<style scoped>
.error-dialog-mask {
  position: fixed;
  inset: 0;
  z-index: 3000;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--color-bg-overlay);
}

.error-dialog {
  width: 560px;
  max-width: calc(100vw - 32px);
  max-height: calc(100vh - 64px);
  overflow: auto;
  padding: 16px 20px;
  border-radius: 8px;
  background: var(--el-bg-color);
  box-shadow: var(--el-box-shadow-light);
}

.error-dialog-title {
  font-size: 16px;
  font-weight: 600;
  margin-bottom: 12px;
}

.err-what {
  margin: 0 0 8px;
  font-size: 14px;
  font-weight: 600;
}

.err-line {
  margin: 0 0 6px;
  font-size: 13px;
  color: var(--el-text-color-regular);
}

.err-label {
  font-weight: 600;
}

.err-tech {
  margin-top: 10px;
}

.err-tech-toggle {
  padding: 0;
  border: none;
  background: none;
  color: var(--el-color-primary);
  cursor: pointer;
  font-size: 12px;
}

.err-tech-body {
  margin: 6px 0 0;
  padding: 8px;
  border-radius: 4px;
  background: var(--el-fill-color-light);
  font-size: 12px;
  white-space: pre-wrap;
  word-break: break-all;
}

.error-dialog-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 16px;
}
</style>
