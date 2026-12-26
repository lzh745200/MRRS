<!--
  汇总中心 · 单位管理（B4，独立全屏页）
  新主体（center_admin）登录后落地页：登记单位、查看单位列表、维护单位表单授权。
-->
<template>
  <div class="center-units-page">
    <header class="page-header">
      <h1>单位管理</h1>
      <button type="button" class="btn-refresh" :disabled="loading" @click="loadUnits">
        {{ loading ? '加载中…' : '刷新' }}
      </button>
    </header>

    <p v-if="errorMsg" class="error-msg">{{ errorMsg }}</p>

    <section class="create-card">
      <h2>登记新单位</h2>
      <div class="form-row">
        <label>
          单位编码
          <input v-model="form.unit_code" class="input-code" placeholder="如 C001" />
        </label>
        <label>
          单位名称
          <input v-model="form.name" class="input-name" placeholder="单位全称" />
        </label>
        <label>
          单位类型
          <select v-model="form.unit_type" class="select-type">
            <option value="center">汇总中心</option>
            <option value="grassroots">基层单位</option>
          </select>
        </label>
        <button type="button" class="btn-create" :disabled="creating" @click="createUnit">
          {{ creating ? '创建中…' : '创建' }}
        </button>
      </div>
    </section>

    <section class="list-card">
      <table>
        <thead>
          <tr>
            <th>编码</th>
            <th>名称</th>
            <th>类型</th>
            <th>状态</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="unit in units" :key="unit.id">
            <td>{{ unit.unit_code }}</td>
            <td>{{ unit.name }}</td>
            <td>{{ UNIT_TYPE_LABELS[unit.unit_type] }}</td>
            <td>{{ unit.status }}</td>
            <td>
              <button type="button" class="btn-grants" @click="openGrants(unit)">授权</button>
            </td>
          </tr>
        </tbody>
      </table>
      <p v-if="units.length === 0" class="empty">暂无单位</p>
    </section>

    <section v-if="grantsVisible" class="grants-panel">
      <h2>{{ grantsTitle }} · 表单授权</h2>
      <p v-if="grantsError" class="grants-error">{{ grantsError }}</p>
      <table>
        <thead>
          <tr>
            <th>表单编码</th>
            <th>授权级别</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(grant, idx) in grants" :key="idx">
            <td><input v-model="grant.form_code" class="grant-code" /></td>
            <td>
              <select v-model="grant.grant_level" class="grant-level">
                <option value="edit">可编辑</option>
                <option value="view">只读</option>
                <option value="none">不可见</option>
              </select>
            </td>
          </tr>
        </tbody>
      </table>
      <div class="grants-actions">
        <button type="button" class="btn-add-grant" @click="addGrantRow">新增授权</button>
        <button type="button" class="btn-save-grants" :disabled="savingGrants" @click="saveGrants">
          保存授权
        </button>
        <button type="button" class="btn-close-grants" @click="grantsVisible = false">关闭</button>
      </div>
    </section>
  </div>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import {
  createCenterUnit,
  fetchCenterUnits,
  fetchUnitGrants,
  saveUnitGrants,
  UNIT_TYPE_LABELS,
  type GrantDraft,
  type UnitGrantItem,
  type UnitItem,
  type UnitType,
} from '@/api/units'
import { getErrorMessage } from '@/utils/getErrorMessage'

const units = ref<UnitItem[]>([])
const loading = ref(false)
const errorMsg = ref('')
const creating = ref(false)
const form = reactive({
  unit_code: '',
  name: '',
  unit_type: 'center' as UnitType,
})

const grantsVisible = ref(false)
const grantsTitle = ref('')
const grants = ref<GrantDraft[]>([])
const grantsError = ref('')
const savingGrants = ref(false)
const activeUnit = ref<UnitItem | null>(null)

function toDrafts(items: UnitGrantItem[]): GrantDraft[] {
  return items.map((item) => ({ form_code: item.form_code, grant_level: item.grant_level }))
}

async function loadUnits() {
  loading.value = true
  errorMsg.value = ''
  try {
    const res = await fetchCenterUnits()
    units.value = res.items
  } catch (err) {
    errorMsg.value = getErrorMessage(err)
  } finally {
    loading.value = false
  }
}

async function createUnit() {
  if (!form.unit_code.trim() || !form.name.trim()) {
    errorMsg.value = '请填写单位编码和名称'
    return
  }
  creating.value = true
  errorMsg.value = ''
  try {
    await createCenterUnit({
      unit_code: form.unit_code.trim(),
      name: form.name.trim(),
      unit_type: form.unit_type,
    })
    ElMessage.success('单位创建成功')
    form.unit_code = ''
    form.name = ''
    await loadUnits()
  } catch (err) {
    errorMsg.value = getErrorMessage(err)
  } finally {
    creating.value = false
  }
}

async function openGrants(unit: UnitItem) {
  activeUnit.value = unit
  grantsTitle.value = unit.name
  grantsVisible.value = true
  grantsError.value = ''
  grants.value = []
  try {
    const res = await fetchUnitGrants(unit.id)
    grants.value = toDrafts(res.items)
  } catch (err) {
    grantsError.value = getErrorMessage(err)
  }
}

function addGrantRow() {
  grants.value.push({ form_code: '', grant_level: 'view' })
}

async function saveGrants() {
  // 保存按钮仅在 openGrants 之后渲染（activeUnit 已赋值），此处非空断言避免无效分支
  const unit = activeUnit.value as UnitItem
  savingGrants.value = true
  grantsError.value = ''
  try {
    const res = await saveUnitGrants(unit.id, grants.value)
    grants.value = toDrafts(res.items)
    ElMessage.success('授权已保存')
  } catch (err) {
    grantsError.value = getErrorMessage(err)
  } finally {
    savingGrants.value = false
  }
}

onMounted(loadUnits)
</script>
