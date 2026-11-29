<template>
  <div class="console-tabs" :data-testid="testId">
    <el-tabs :model-value="active" class="console-sub-tabs" @update:model-value="select">
      <el-tab-pane v-for="tab in tabs" :key="tab.key" :label="tab.label" :name="tab.key" />
    </el-tabs>
    <div class="console-tab-pane" :data-testid="`${testId}-pane-${active}`">
      <component :is="activeComponent" :embedded="true" />
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { Component } from 'vue'
import { useRoute, useRouter } from 'vue-router'

export interface ConsoleSubTab {
  key: string
  label: string
  component: Component
}

const props = defineProps<{
  testId: string
  tabs: ConsoleSubTab[]
  defaultKey: string
}>()

const route = useRoute()
const router = useRouter()

const active = computed(() => {
  const querySub = String(route.query.sub || '')
  return props.tabs.some((tab) => tab.key === querySub) ? querySub : props.defaultKey
})

const activeComponent = computed(
  () => props.tabs.find((tab) => tab.key === active.value)?.component ?? props.tabs[0]?.component
)

function select(key: string | number) {
  const next = String(key)
  Promise.resolve(router.replace({ path: route.path, query: { ...route.query, sub: next } })).catch(
    () => {}
  )
}
</script>

<style scoped lang="scss">
.console-tabs {
  .console-sub-tabs {
    margin-bottom: 4px;
  }

  .console-tab-pane {
    min-width: 0;
  }
}
</style>
