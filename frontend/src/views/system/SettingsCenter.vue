<template>
  <div class="settings-center">
    <div class="settings-tabs" role="tablist" aria-label="账号与权限设置">
      <button
        v-for="tab in tabs"
        :key="tab.name"
        type="button"
        role="tab"
        class="settings-tab"
        :class="{ 'is-active': activeTab === tab.name }"
        :aria-selected="activeTab === tab.name"
        @click="onTabChange(tab.name)"
      >
        {{ tab.label }}
      </button>
    </div>
    <div v-show="activeTab === 'quick'" class="settings-pane" role="tabpanel">
      <AccountPackage />
    </div>
    <div v-show="activeTab === 'accounts'" class="settings-pane" role="tabpanel">
      <UserManagement />
    </div>
    <div v-show="activeTab === 'policy'" class="settings-pane" role="tabpanel">
      <PermissionPolicyTab />
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { useRouterSafe } from '@/composables/useRouterSafe'
import AccountPackage from './AccountPackage.vue'
import UserManagement from './UserManagement.vue'
import PermissionPolicyTab from './PermissionPolicyTab.vue'

const tabs = [
  { name: 'quick', label: '快速开通' },
  { name: 'accounts', label: '本机账户' },
  { name: 'policy', label: '权限口径' },
] as const

type SettingsTab = (typeof tabs)[number]['name']

function normalizeTab(value: unknown): SettingsTab {
  const hit = tabs.find((tab) => tab.name === value)
  return hit ? hit.name : 'quick'
}

const route = useRoute()
const { replaceSafe } = useRouterSafe()
const activeTab = ref<SettingsTab>(normalizeTab(route.query.tab))

watch(
  () => route.query.tab,
  (value) => {
    const next = normalizeTab(value)
    if (next !== activeTab.value) activeTab.value = next
  }
)

function onTabChange(name: string | number): void {
  const next = normalizeTab(String(name))
  if (activeTab.value === next) return
  activeTab.value = next
  if (route.query.tab === next) return
  replaceSafe({ query: { ...route.query, tab: next } })
}

defineExpose({ activeTab, onTabChange, normalizeTab })
</script>

<style scoped>
.settings-center {
  padding: 4px 2px;
}

.settings-tabs {
  display: flex;
  gap: 4px;
  border-bottom: 1px solid var(--color-border-light);
  overflow-x: auto;
}

.settings-tab {
  padding: 8px 16px;
  border: none;
  border-bottom: 2px solid transparent;
  background: transparent;
  font-size: 14px;
  color: var(--color-text-regular);
  cursor: pointer;
  white-space: nowrap;
}

.settings-tab:hover {
  color: var(--color-primary);
}

.settings-tab.is-active {
  color: var(--color-primary);
  border-bottom-color: var(--color-primary);
  font-weight: 600;
}

.settings-pane {
  padding-top: 12px;
}
</style>
