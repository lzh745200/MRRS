<template>
  <div class="permission-policy-tab">
    <div class="policy-tip">
      权限口径（只读对照）：签发账号时按模板一键授权，模板只是起点，可在「快速开通」页逐页调整。
    </div>

    <h4 class="policy-heading">授权模板</h4>
    <table class="policy-table">
      <thead>
        <tr>
          <th>模板</th>
          <th>可操作</th>
          <th>只读</th>
          <th>说明</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="preset in presets" :key="preset.key">
          <td>{{ preset.label }}</td>
          <td>{{ preset.edit_count }}</td>
          <td>{{ preset.view_count }}</td>
          <td>{{ preset.description }}</td>
        </tr>
        <tr v-if="!presets.length">
          <td colspan="4" class="policy-empty">加载中或暂无数据</td>
        </tr>
      </tbody>
    </table>

    <h4 class="policy-heading">
      仅支持只读的页面（{{ readonlyPages.length }} 个，不可设为可操作）
    </h4>
    <div class="policy-tags">
      <span v-for="page in readonlyPages" :key="page.key" class="policy-tag">
        {{ page.label }}（{{ page.key }}）
      </span>
      <span v-if="!readonlyPages.length" class="policy-empty">加载中或暂无数据</span>
    </div>

    <h4 class="policy-heading">高级入口</h4>
    <div class="policy-links">
      <router-link to="/system/users">用户与系统角色</router-link>
      <router-link to="/system/permission-packs">权限包管理</router-link>
      <router-link to="/system/console/org?tab=account-packages">账号开通包（控制台）</router-link>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { get } from '@/api/request'

interface PolicyPage {
  key: string
  label: string
  can_edit: boolean
}

interface PolicyPreset {
  key: string
  label: string
  description: string
  edit_count: number
  view_count: number
}

interface PolicyCatalog {
  pages?: PolicyPage[]
  presets?: PolicyPreset[]
}

const catalog = ref<PolicyCatalog>({})
const presets = computed(() => catalog.value.presets || [])
const readonlyPages = computed(() => (catalog.value.pages || []).filter((p) => !p.can_edit))

async function loadCatalog(): Promise<void> {
  try {
    catalog.value = (await get<PolicyCatalog>('/account-packages/authorization-catalog')) || {}
  } catch {
    catalog.value = {}
  }
}

onMounted(() => {
  void loadCatalog()
})

defineExpose({ catalog, presets, readonlyPages, loadCatalog })
</script>

<style scoped>
.permission-policy-tab {
  padding: 4px 2px;
}

.policy-tip {
  margin-bottom: 12px;
  padding: 8px 12px;
  font-size: 13px;
  color: var(--text-secondary, #555);
  background: var(--bg-subtle, #f5f7fa);
  border-radius: 4px;
}

.policy-heading {
  margin: 16px 0 8px;
  font-size: 14px;
  font-weight: 600;
}

.policy-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}

.policy-table th,
.policy-table td {
  padding: 6px 8px;
  border: 1px solid var(--border-color-light, #ebeef5);
  text-align: left;
}

.policy-table th {
  background: var(--bg-subtle, #f5f7fa);
  font-weight: 600;
}

.policy-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.policy-tag {
  padding: 2px 8px;
  font-size: 12px;
  color: var(--text-secondary, #606266);
  background: var(--bg-subtle, #f4f4f5);
  border-radius: 3px;
}

.policy-empty {
  font-size: 13px;
  color: var(--text-secondary, #888);
}

.policy-links {
  display: flex;
  gap: 16px;
  font-size: 13px;
}
</style>
