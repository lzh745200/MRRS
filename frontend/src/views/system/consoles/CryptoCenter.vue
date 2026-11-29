<template>
  <ConsoleTabs test-id="crypto-center" :tabs="tabs" default-key="keys" />
</template>

<script setup lang="ts">
import { markRaw } from 'vue'
import ConsoleTabs from './ConsoleTabs.vue'
import SecretsManagement from '@/views/system/SecretsManagement.vue'
import EncryptionSettings from '@/views/system/EncryptionSettings.vue'

defineOptions({ name: 'CryptoCenter' })

const tabs = [
  { key: 'keys', label: '密钥轮换', component: markRaw(SecretsManagement) },
  { key: 'database', label: '数据库加密', component: markRaw(EncryptionSettings) },
]
</script>
