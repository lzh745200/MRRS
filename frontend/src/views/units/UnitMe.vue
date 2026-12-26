<!--
  基层单位 · 我的单位（B4，独立全屏页）
  新主体（unit_admin / filler）登录后落地页：只读展示本单位信息与表单授权。
-->
<template>
  <div class="unit-me-page">
    <header class="page-header">
      <h1>我的单位</h1>
      <div class="header-actions">
        <button type="button" class="btn-refresh" :disabled="loading" @click="loadMyUnit">
          {{ loading ? '加载中…' : '刷新' }}
        </button>
        <button type="button" class="btn-logout" @click="handleLogout">退出登录</button>
      </div>
    </header>

    <p v-if="errorMsg" class="error-msg">{{ errorMsg }}</p>

    <section v-if="data" class="unit-info">
      <p class="unit-code">单位编码：{{ data.unit.unit_code }}</p>
      <p class="unit-name">单位名称：{{ data.unit.name }}</p>
      <p class="unit-type">单位类型：{{ UNIT_TYPE_LABELS[data.unit.unit_type] }}</p>
      <p class="principal-type">主体类型：{{ data.principal_type }}</p>

      <h2>表单授权</h2>
      <table>
        <thead>
          <tr>
            <th>表单编码</th>
            <th>授权级别</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="grant in data.grants" :key="grant.form_code">
            <td>{{ grant.form_code }}</td>
            <td>{{ GRANT_LEVEL_LABELS[grant.grant_level] }}</td>
          </tr>
        </tbody>
      </table>
      <p v-if="data.grants.length === 0" class="empty">暂无表单授权</p>
    </section>
  </div>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useAuthStore } from '@/stores/auth'
import { fetchMyUnit, GRANT_LEVEL_LABELS, UNIT_TYPE_LABELS, type MyUnitData } from '@/api/units'
import { getErrorMessage } from '@/utils/getErrorMessage'

const router = useRouter()
const authStore = useAuthStore()
const data = ref<MyUnitData | null>(null)
const loading = ref(false)
const errorMsg = ref('')

async function handleLogout() {
  await authStore.logout()
  await router.push('/login')
}

async function loadMyUnit() {
  loading.value = true
  errorMsg.value = ''
  try {
    data.value = await fetchMyUnit()
  } catch (err) {
    errorMsg.value = getErrorMessage(err)
  } finally {
    loading.value = false
  }
}

onMounted(loadMyUnit)
</script>
