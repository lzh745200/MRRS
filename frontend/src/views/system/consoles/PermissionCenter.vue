<template>
  <ConsoleTabs test-id="permission-center" :tabs="tabs" default-key="packs" />
</template>

<script setup lang="ts">
import { markRaw } from 'vue'
import ConsoleTabs from './ConsoleTabs.vue'
import PermissionPacks from '@/views/system/PermissionPacks.vue'
import Role from '@/views/system/Role.vue'

defineOptions({ name: 'PermissionCenter' })

const tabs = [
  { key: 'packs', label: '权限包', component: markRaw(PermissionPacks) },
  { key: 'roles', label: '权限包角色', component: markRaw(Role) },
]
</script>
