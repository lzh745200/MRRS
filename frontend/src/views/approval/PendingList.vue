<template>
  <div class="pending-list">
    <!-- 页面标题 -->
    <PageHeader title="待审批任务" subtitle="查看并处理待审批的帮扶业务申请">
      <template #extra>
        <el-button :loading="loading" @click="loadTasks">
          <el-icon><Refresh /></el-icon>
          刷新
        </el-button>
        <el-button
          type="success"
          :disabled="tasks.length === 0"
          :loading="autoApproving"
          @click="handleAutoApproveAll"
        >
          <el-icon><Check /></el-icon>
          一键全部通过
        </el-button>
        <el-button
          type="primary"
          :disabled="selectedTasks.length === 0"
          @click="handleBatchApprove"
        >
          <el-icon><Check /></el-icon>
          批量通过 ({{ selectedTasks.length }})
        </el-button>
      </template>
    </PageHeader>

    <!-- 统计信息 -->
    <el-row :gutter="20">
      <el-col :span="6">
        <el-statistic title="待审批" :value="tasks.length" />
      </el-col>
      <el-col :span="6">
        <el-statistic
          title="高优先级"
          :value="highPriorityCount"
          value-style="color: var(--color-danger)"
        />
      </el-col>
      <el-col :span="6">
        <el-statistic title="今日新增" :value="todayCount" />
      </el-col>
      <el-col :span="6">
        <el-statistic title="已选择" :value="selectedTasks.length" />
      </el-col>
    </el-row>

    <!-- 筛选条件 -->
    <el-card class="filter-card" shadow="never">
      <el-form inline>
        <el-form-item label="类型">
          <el-select v-model="filterType" placeholder="全部类型" clearable>
            <el-option
              v-for="t in entityTypeOptions"
              :key="t.value"
              :label="t.label"
              :value="t.value"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="提交时间">
          <el-date-picker
            v-model="filterDateRange"
            type="daterange"
            range-separator="至"
            start-placeholder="开始日期"
            end-placeholder="结束日期"
            value-format="YYYY-MM-DD"
          />
        </el-form-item>
      </el-form>
    </el-card>

    <!-- 任务列表 -->
    <el-card class="list-card">
      <el-table
        ref="tableRef"
        v-loading="loading"
        border
        :data="filteredTasks"
        row-key="id"
        @selection-change="handleSelectionChange"
      >
        <el-table-column type="selection" width="48" />
        <el-table-column label="优先级" width="80" align="center">
          <template #default="{ row }">
            <el-tag :type="row.priority > 0 ? 'danger' : 'info'" effect="dark">
              {{ row.priority > 0 ? '高' : '普通' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="title" label="审批标题" min-width="200">
          <template #default="{ row }">
            <el-link type="primary" @click="handleViewDetail(row)">
              {{ row.title || `${formatEntityType(row.entity_type)} #${row.entity_id}` }}
            </el-link>
          </template>
        </el-table-column>
        <el-table-column label="业务摘要" min-width="220">
          <template #default="{ row }">
            <span v-if="entitySummary(row)" class="entity-summary">{{ entitySummary(row) }}</span>
            <span v-else class="entity-summary muted">-</span>
          </template>
        </el-table-column>
        <el-table-column label="类型" width="100">
          <template #default="{ row }">
            {{ formatEntityType(row.entity_type) }}
          </template>
        </el-table-column>
        <el-table-column label="提交人" width="110">
          <template #default="{ row }">
            {{ row.submitter_name || '-' }}
          </template>
        </el-table-column>
        <el-table-column label="当前级别" width="100" align="center">
          <template #default="{ row }">
            <el-tag>第 {{ row.current_level }} 级</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="提交时间" width="180">
          <template #default="{ row }">
            {{ formatDateTime(row.created_at) }}
            <el-tag v-if="isOverdue(row)" type="danger" effect="dark" style="margin-left: 4px"
              >超时</el-tag
            >
          </template>
        </el-table-column>
        <el-table-column label="操作" width="260" fixed="right">
          <template #default="{ row }">
            <el-button-group>
              <el-button @click="handleViewDetail(row)">
                <el-icon><View /></el-icon>
                详情
              </el-button>
              <el-button @click="handleViewDiff(row)">
                <el-icon><Document /></el-icon>
                对比
              </el-button>
              <el-button
                v-if="row.entity_type === 'rural_work'"
                type="primary"
                @click="handleEditWork(row)"
              >
                <el-icon><Edit /></el-icon>
                编辑
              </el-button>
              <el-button type="success" @click="handleQuickApprove(row)">
                <el-icon><Check /></el-icon>
                快速通过
              </el-button>
              <el-button @click="handleTransfer(row)">
                <el-icon><Switch /></el-icon>
                转交
              </el-button>
              <el-button type="danger" @click="handleReject(row)">
                <el-icon><Close /></el-icon>
                拒绝
              </el-button>
            </el-button-group>
          </template>
        </el-table-column>
      </el-table>

      <!-- 分页 -->
      <el-pagination
        v-if="total > pageSize"
        v-model:current-page="page"
        v-model:page-size="pageSize"
        class="pagination"
        :total="total"
        :page-sizes="[10, 20, 50, 100]"
        layout="total, sizes, prev, pager, next, jumper"
        @size-change="handleSizeChange"
        @current-change="loadTasks"
      />
    </el-card>

    <!-- 拒绝对话框 -->
    <el-dialog v-model="rejectDialogVisible" append-to-body title="拒绝确认" :width="DIALOG_SM">
      <el-form :model="rejectForm" label-width="80px">
        <el-form-item label="拒绝原因" required>
          <el-input
            v-model="rejectForm.opinion"
            type="textarea"
            :rows="4"
            placeholder="请输入拒绝原因"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="rejectDialogVisible = false">取消</el-button>
        <el-button type="danger" :loading="submitting" @click="confirmReject"> 确认拒绝 </el-button>
      </template>
    </el-dialog>

    <!-- 转交对话框 -->
    <el-dialog v-model="transferDialogVisible" append-to-body title="转交审批" :width="DIALOG_SM">
      <el-form :model="transferForm" label-width="80px">
        <el-form-item label="转交对象" required>
          <el-select
            v-model="transferForm.transferToId"
            filterable
            remote
            clearable
            :remote-method="searchTransferUsers"
            :loading="transferSearching"
            placeholder="输入用户名搜索（T034 远程检索，解除200上限）"
            style="width: 100%"
          >
            <el-option
              v-for="u in candidateUsers"
              :key="u.id"
              :label="`${u.username}（${u.role || 'user'}）`"
              :value="u.id"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="转交原因">
          <el-input
            v-model="transferForm.reason"
            type="textarea"
            :rows="3"
            placeholder="请输入转交原因（可选）"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="transferDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="submitting" @click="confirmTransfer">
          确认转交
        </el-button>
      </template>
    </el-dialog>

    <!-- 变更对比对话框 -->
    <el-dialog v-model="diffDialogVisible" append-to-body title="审批详情" :width="DIALOG_LG">
      <div v-if="taskDiff" class="diff-view detail-split">
        <!-- 左：申请内容 + 变更 diff（复用既有 diffTableData computed） -->
        <div class="detail-left">
          <h4 class="detail-subtitle">变更对比</h4>
          <el-table :data="diffTableData" border>
            <el-table-column prop="field" label="字段" width="150" />
            <el-table-column prop="original" label="旧值">
              <template #default="{ row }">
                <span :class="{ 'diff-changed': row.changed }">{{ row.original ?? '-' }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="changed" label="新值">
              <template #default="{ row }">
                <span
                  :class="{
                    'diff-changed': row.changed,
                    'diff-new': row.changed,
                  }"
                >
                  {{ row.new ?? '-' }}
                </span>
              </template>
            </el-table-column>
          </el-table>
        </div>
        <!-- 右：审批轨迹时间线（审批历史 + 状态日志聚合） -->
        <div class="detail-right">
          <h4 class="detail-subtitle">审批轨迹</h4>
          <el-timeline v-if="approvalTimeline.length">
            <el-timeline-item
              v-for="(node, i) in approvalTimeline"
              :key="i"
              :timestamp="node.time"
              :type="node.type === 'status' ? 'primary' : 'success'"
            >
              <div class="tl-action">{{ node.action }}</div>
              <div class="tl-operator">操作人：{{ node.operator }}</div>
            </el-timeline-item>
          </el-timeline>
          <div v-else class="tl-empty">暂无审批轨迹</div>
        </div>
      </div>
      <EmptyState v-else text="加载中..." />
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { DIALOG_SM, DIALOG_LG } from '@/config/dialog'
import { unwrapList } from '@/utils/unwrapList'
import EmptyState from '@/components/business/EmptyState/EmptyState.vue'
import PageHeader from '@/components/common/PageHeader.vue'
import { buildApprovalTimeline } from '@/utils/approvalTimeline'
import { ref, computed, onMounted } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Refresh, Check, Close, View, Edit, Switch, Document } from '@element-plus/icons-vue'
import {
  getPendingTasksWithTotal,
  approveTask,
  rejectTask,
  batchApprove,
  getTaskDiff,
  formatEntityType,
  autoApproveSingleTask,
  autoApproveAll,
  transferTask,
  type ApprovalTask,
  type TaskDiff,
} from '@/api/approval'
import { listStaff } from '@/api/queries/user'
import { getEntityTypeLabel } from '@/config/enums'

// ==================== 状态 ====================

const loading = ref(false)
const submitting = ref(false)
const autoApproving = ref(false)
const tasks = ref<ApprovalTask[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(20)
const selectedTasks = ref<ApprovalTask[]>([])
const currentTask = ref<ApprovalTask | null>(null)

// 对话框
const rejectDialogVisible = ref(false)
const diffDialogVisible = ref(false)
const transferDialogVisible = ref(false)

// 表单
const rejectForm = ref({ opinion: '' })
const transferForm = ref({ transferToId: undefined as number | undefined, reason: '' })
/** 可转交用户（后端 /staff 列表项的最小子集） */
type StaffUser = { id: number; username: string; role?: string }
const candidateUsers = ref<StaffUser[]>([])

/**
 * 从 /staff 响应里取用户列表：兼容裸数组与分页信封两种形态，
 * 并按 id 是否为数字过滤脏数据（以前用 `宽松断言[]` 直接强转，脏数据会溜进下拉框）。
 */
function pickStaffUsers(raw: unknown): StaffUser[] {
  const items = Array.isArray(raw) ? raw : unwrapList<StaffUser>(raw).items
  return items.filter((u): u is StaffUser => !!u && typeof (u as StaffUser).id === 'number')
}

// 变更对比
const taskDiff = ref<TaskDiff | null>(null)

// 筛选条件（类型/提交时间）
const filterType = ref('')
const filterDateRange = ref<[string, string] | null>(null)
// 筛选下拉仅暴露审批常用实体；中文标签单一取自 src/config/enums.ts ENTITY_TYPES
const entityTypeFilterValues = ['supported_village', 'project', 'fund', 'school', 'rural_work']
const entityTypeOptions = entityTypeFilterValues.map((value) => ({
  value,
  label: getEntityTypeLabel(value),
}))

const filteredTasks = computed(() => {
  let list = tasks.value
  if (filterType.value) {
    list = list.filter((t) => t.entity_type === filterType.value)
  }
  if (filterDateRange.value && filterDateRange.value.length === 2) {
    const [start, end] = filterDateRange.value
    list = list.filter((t) => {
      const day = (t.created_at || '').slice(0, 10)
      return day >= start && day <= end
    })
  }
  return list
})

// ==================== 计算属性 ====================

const highPriorityCount = computed(() => tasks.value.filter((t) => t.priority > 0).length)

const todayCount = computed(() => {
  const today = new Date().toDateString()
  return tasks.value.filter((t) => new Date(t.created_at).toDateString() === today).length
})

// 超时判断：超过24小时未审批
const OVERDUE_HOURS = 24
function isOverdue(task: any): boolean {
  if (!task.created_at) return false
  const created = new Date(task.created_at).getTime()
  const now = Date.now()
  return (now - created) / (1000 * 60 * 60) > OVERDUE_HOURS
}

const diffTableData = computed(() => {
  if (!taskDiff.value) return []

  const { original_data, change_data, diff_fields } = taskDiff.value
  // 兼容旧接口返回 changed/original 键名
  const original = original_data ?? taskDiff.value.original ?? {}
  const changed = change_data ?? taskDiff.value.changed ?? {}
  const allFields = new Set([...Object.keys(original || {}), ...Object.keys(changed || {})])

  return Array.from(allFields).map((field) => ({
    field,
    original: original?.[field],
    new: changed?.[field],
    changed: diff_fields?.includes(field),
  }))
})

// T033：审批轨迹时间线（左 diff / 右 timeline 双栏）。复用既有 diffTableData，不重复实现。
// 事件源 = 审批历史 + 状态日志聚合（buildApprovalTimeline）。
const approvalTimeline = computed(() => {
  const task = currentTask.value
  const diff = taskDiff.value
  const history: any[] = []
  if (task) {
    history.push({
      operator: task.submitter_name || task.applicant || '-',
      action: '提交申请',
      time: task.created_at || task.submit_time || '',
      type: 'submit',
    })
  }
  if (diff?.history) history.push(...diff.history)
  const statusLogs: unknown[] = diff?.status_logs ?? []
  return buildApprovalTimeline(history, statusLogs)
})

/**
 * 从审批任务变更数据中提取业务摘要（经费名称/金额等）
 */
function entitySummary(task: any): string {
  const cd = task?.change_data
  if (!cd || typeof cd !== 'object') return ''
  if (task?.entity_type === 'fund') {
    const parts: string[] = []
    if (cd.name) parts.push(String(cd.name))
    if (cd.amount != null) parts.push(`¥${Number(cd.amount).toLocaleString('zh-CN')}`)
    if (cd.applicant) parts.push(`申请人: ${cd.applicant}`)
    if (cd.status) parts.push(`状态: ${cd.status}`)
    return parts.join(' · ')
  }
  if (task?.entity_type === 'project') {
    const parts: string[] = []
    if (cd.name || cd.project_name) parts.push(String(cd.name || cd.project_name))
    if (cd.budget != null) parts.push(`预算: ¥${Number(cd.budget).toLocaleString('zh-CN')}`)
    return parts.join(' · ')
  }
  if (cd.name) return String(cd.name)
  return ''
}

// ==================== 方法 ====================

/**
 * 加载待审批任务（分页）
 */
async function loadTasks() {
  loading.value = true
  try {
    const result: any = await getPendingTasksWithTotal({
      skip: (page.value - 1) * pageSize.value,
      limit: pageSize.value,
    })
    // 兼容直接返回数组的旧形态
    const items = Array.isArray(result)
      ? result
      : result?.items || (Array.isArray(result?.data) ? result.data : [])
    const resultTotal = Number(result?.total ?? items.length) || items.length
    tasks.value = Array.isArray(items) ? items : []
    total.value = resultTotal
    // 删除/审批后当前页可能为空，自动回退到最后一页
    if (tasks.value.length === 0 && page.value > 1) {
      page.value = Math.max(1, Math.ceil(resultTotal / pageSize.value) || 1)
      if (page.value > 1) {
        await loadTasks()
        return
      }
    }
  } catch (error) {
    ElMessage.error('加载任务列表失败')
  } finally {
    loading.value = false
  }
}

/**
 * 选择变化
 */
function handleSelectionChange(selection: any[]) {
  selectedTasks.value = selection
}

function handleSizeChange() {
  page.value = 1
  loadTasks()
}

import { useRouterSafe } from '@/composables/useRouterSafe'
import { format } from '@/utils'
const { pushSafe } = useRouterSafe()

// ... existing code ...

/**
 * 查看详情：经费/项目/学校/帮扶村跳转对应业务页面，其余展示变更对比
 */
function handleViewDetail(task: any) {
  const detailRoutes: Record<string, string> = {
    fund: `/funds/${task.entity_id}`,
    project: `/projects/${task.entity_id}`,
    school: `/schools/${task.entity_id}`,
    supported_village: `/supported-villages/${task.entity_id}`,
  }
  if (task.entity_type === 'rural_work') {
    pushSafe({
      path: '/rural-works',
      query: { id: task.entity_id, action: 'view' },
    })
  } else if (detailRoutes[task.entity_type] && Number(task.entity_id) > 0) {
    // 批量操作任务（entity_id=0）无实体详情页 → 展示变更对比
    pushSafe(detailRoutes[task.entity_type])
  } else {
    handleViewDiff(task)
  }
}

function handleEditWork(task: any) {
  if (task.entity_type === 'rural_work') {
    pushSafe({
      path: '/rural-works',
      query: { id: task.entity_id, action: 'edit' },
    })
  } else {
    ElMessage.info('请在对应管理页面进行编辑')
  }
}

/**
 * 查看变更对比
 */
async function handleViewDiff(task: any) {
  currentTask.value = task
  diffDialogVisible.value = true
  taskDiff.value = null

  try {
    taskDiff.value = await getTaskDiff(task.id)
  } catch (error) {
    ElMessage.error('加载变更对比失败')
  }
}

/**
 * 审批拒绝
 */
function handleReject(task: any) {
  currentTask.value = task
  rejectForm.value = { opinion: '' }
  rejectDialogVisible.value = true
}

/**
 * 转交审批：打开转交对话框并加载可转交用户列表
 */
async function handleTransfer(task: any) {
  currentTask.value = task
  transferForm.value = { transferToId: undefined, reason: '' }
  transferDialogVisible.value = true
  transferSearching.value = false
  try {
    const res: unknown = await listStaff({ page_size: 200 })
    // 排除当前审批人自己
    candidateUsers.value = pickStaffUsers(res).filter((u) => u.id !== task.current_approver_id)
  } catch {
    candidateUsers.value = []
  }
}

/** T034：转交对象远程搜索——按关键词拉取，解除一次性 page_size=200 截断 */
const transferSearching = ref(false)

async function searchTransferUsers(query: string) {
  if (!currentTask.value) return
  transferSearching.value = true
  try {
    const params: Record<string, unknown> = { page_size: 50 }
    if (query && query.trim()) params.keyword = query.trim()
    const res: unknown = await listStaff(params)
    candidateUsers.value = pickStaffUsers(res).filter(
      (u) => u.id !== currentTask.value?.current_approver_id
    )
  } catch {
    candidateUsers.value = []
  } finally {
    transferSearching.value = false
  }
}

/** 确认转交 */
async function confirmTransfer() {
  if (!currentTask.value) return
  if (!transferForm.value.transferToId) {
    ElMessage.warning('请选择转交对象')
    return
  }
  submitting.value = true
  try {
    await transferTask(
      currentTask.value.id,
      transferForm.value.transferToId,
      transferForm.value.reason || undefined
    )
    ElMessage.success('已转交')
    transferDialogVisible.value = false
    loadTasks()
  } catch (error: any) {
    ElMessage.error(error.response?.data?.detail || '转交失败')
  } finally {
    submitting.value = false
  }
}

/**
 * 确认拒绝
 */
async function confirmReject() {
  if (!currentTask.value) return

  if (!rejectForm.value.opinion) {
    ElMessage.warning('请输入拒绝原因')
    return
  }

  submitting.value = true
  try {
    await rejectTask(currentTask.value.id, rejectForm.value.opinion)
    ElMessage.success('已拒绝')
    rejectDialogVisible.value = false
    loadTasks()
  } catch (error: any) {
    ElMessage.error(error.response?.data?.detail || '操作失败')
  } finally {
    submitting.value = false
  }
}

/**
 * 快速通过：优先走标准审批（校验当前审批人），无权限时回退到单机版自动审批
 */
async function handleQuickApprove(task: any) {
  try {
    await ElMessageBox.confirm(
      `确定要快速通过「${task.title || `${formatEntityType(task.entity_type)} #${task.entity_id}`}」吗？`,
      '快速审批',
      { type: 'info', confirmButtonText: '确认通过', cancelButtonText: '取消' }
    )
    try {
      await approveTask(task.id, '快速审批通过')
    } catch {
      await autoApproveSingleTask(task.id, '单机版快速审批通过')
    }
    ElMessage.success('审批通过')
    loadTasks()
  } catch (e: any) {
    // 用户取消（ElMessageBox 拒绝值为 'cancel' 字符串或 Error('cancel')）
    const isCancel =
      e === 'cancel' ||
      e?.message === 'cancel' ||
      e?.toString?.() === 'cancel' ||
      String(e?.message ?? '').includes('cancel')
    if (!isCancel) {
      ElMessage.error(e?.response?.data?.detail || '审批失败')
    }
  }
}

/**
 * 单机版一键审批所有待处理任务
 */
async function handleAutoApproveAll() {
  if (tasks.value.length === 0) return

  try {
    await ElMessageBox.confirm(
      `确定要一键通过所有 ${tasks.value.length} 个待审批任务吗？`,
      '一键全部通过',
      {
        type: 'warning',
        confirmButtonText: '全部通过',
        cancelButtonText: '取消',
      }
    )
  } catch {
    // 用户取消确认：静默返回
    return
  }

  autoApproving.value = true
  try {
    const result: any = await autoApproveAll('单机版一键批量审批通过')
    // 兼容两种返回结构：{total_pending, approved, failed} 与 {success, failed}
    const approvedCount =
      result?.approved ?? (Array.isArray(result?.success) ? result.success.length : 0)
    const failedCount = Array.isArray(result?.failed)
      ? result.failed.length
      : typeof result?.failed === 'number'
        ? result.failed
        : 0
    ElMessage.success(
      `批量审批完成：成功 ${approvedCount}${failedCount ? `，失败 ${failedCount}` : ''}`
    )
    loadTasks()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '一键审批失败')
  } finally {
    autoApproving.value = false
  }
}

/**
 * 批量通过
 */
async function handleBatchApprove() {
  if (selectedTasks.value.length === 0) return

  try {
    await ElMessageBox.confirm(
      `确定要批量通过选中的 ${selectedTasks.value.length} 个任务吗？`,
      '批量审批确认',
      { type: 'warning' }
    )
  } catch {
    // 用户取消确认：不继续
    return
  }

  let opinion = ''
  try {
    const res = (await ElMessageBox.prompt('请输入审批意见（可选）', '批量审批', {
      inputPlaceholder: '审批意见',
    })) as { value?: string } | undefined
    opinion = res?.value ?? ''
  } catch {
    // 用户取消意见输入：终止批量审批，不能把取消当成空意见继续提交
    return
  }

  loading.value = true
  try {
    const taskIds = selectedTasks.value.map((t) => t.id)
    const result = await batchApprove(taskIds, opinion)

    ElMessage.success(`批量审批完成：成功 ${result.success.length}，失败 ${result.failed.length}`)
    loadTasks()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '批量审批失败')
  } finally {
    loading.value = false
  }
}

/**
 * 格式化日期时间
 */
const formatDateTime = (dateStr?: string | null): string => format.formatDateTimeLocale(dateStr)

// ==================== 生命周期 ====================

onMounted(() => {
  loadTasks()
})
</script>

<style scoped lang="scss">
.detail-split {
  display: flex;
  gap: 20px;
  align-items: flex-start;
}
.detail-left {
  flex: 1 1 55%;
  min-width: 0;
}
.detail-right {
  flex: 1 1 45%;
  min-width: 0;
  border-left: 1px solid var(--color-border-light);
  padding-left: 20px;
}
.detail-subtitle {
  margin: 0 0 12px;
  font-size: 14px;
  font-weight: 600;
  color: var(--color-text-primary);
}
.tl-action {
  font-weight: 500;
}
.tl-operator {
  font-size: 12px;
  color: var(--color-text-secondary);
  margin-top: 2px;
}
@media (max-width: 768px) {
  .detail-split {
    flex-direction: column;
  }
  .detail-right {
    border-left: none;
    padding-left: 0;
    border-top: 1px solid var(--color-border-light);
    padding-top: 16px;
  }
}
.pending-list {
  padding: 20px;
}

.filter-card {
  margin-bottom: 20px;

  :deep(.el-form-item) {
    margin-bottom: 0;
  }
}

.header-card {
  margin-bottom: 20px;

  .card-header {
    display: flex;
    justify-content: space-between;
    align-items: center;

    .title {
      font-size: 18px;
      font-weight: 600;
    }

    .actions {
      display: flex;
      gap: 10px;
    }
  }
}

.list-card {
  :deep(.el-button-group) {
    .el-button {
      padding: 5px 8px;
    }
  }

  .entity-summary {
    color: $military-dark;
    font-size: 13px;

    &.muted {
      color: var(--color-text-placeholder, var(--color-text-disabled));
    }
  }

  .pagination {
    margin-top: 16px;
    justify-content: flex-end;
  }
}

.diff-view {
  .diff-changed {
    font-weight: 600;
  }

  .diff-new {
    color: var(--color-success);
  }
}
</style>
