<template>
  <ConsoleTabs test-id="health-center" :tabs="tabs" default-key="overview" />
</template>

<script setup lang="ts">
import { markRaw } from 'vue'
import ConsoleTabs from './ConsoleTabs.vue'
import SettingsOverview from '@/views/system/SettingsOverview.vue'
import HealthCheck from '@/views/system/HealthCheck.vue'

defineOptions({ name: 'HealthCenter' })

const tabs = [
  { key: 'overview', label: '总览', component: markRaw(SettingsOverview) },
  { key: 'check', label: '体检详情', component: markRaw(HealthCheck) },
]
</script>
