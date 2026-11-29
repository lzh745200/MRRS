<template>
  <ConsoleTabs test-id="org-grant-center" :tabs="tabs" default-key="matrix" />
</template>

<script setup lang="ts">
import { markRaw } from 'vue'
import ConsoleTabs from './ConsoleTabs.vue'
import OrgGrant from '@/views/system/OrgGrant.vue'
import GrantImport from '@/views/system/GrantImport.vue'

defineOptions({ name: 'OrgGrantCenter' })

const tabs = [
  { key: 'matrix', label: '授权矩阵', component: markRaw(OrgGrant) },
  { key: 'import', label: '导入授权包', component: markRaw(GrantImport) },
]
</script>
