<template>
  <div id="data-space-management" class="data-spaces">
    <PageHeader
      title="数据空间"
      subtitle="查看本安装的数据空间，并将备份恢复为一个全新的独立空间；原空间保持不变。"
    />

    <el-alert
      v-if="!isControlAdmin"
      type="warning"
      :closable="false"
      show-icon
      title="只有默认数据空间的活动超级管理员可以管理控制面。当前账号无数据空间管理权限。"
    />

    <template v-else>
      <el-alert v-if="loadError" type="error" :closable="false" show-icon :title="loadError" />

      <el-card class="spaces-card">
        <template #header>
          <div class="card-header">
            <span class="card-title">空间列表</span>
            <el-button :loading="loading" @click="loadAll">刷新</el-button>
          </div>
        </template>
        <el-table v-loading="loading" border :data="spaces" style="width: 100%">
          <el-table-column prop="display_name" label="单位 / 空间名称" min-width="180">
            <template #default="{ row }">
              {{ row.display_name || row.id }}
              <el-tag v-if="row.is_default || row.id === 'default'" type="success" size="small">
                默认
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column prop="id" label="空间标识" min-width="180" />
          <el-table-column label="状态" width="110">
            <template #default="{ row }">
              <el-tag :type="statusTagType(row.status)">
                {{ statusLabel(row.status) }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="140" fixed="right">
            <template #default="{ row }">
              <el-button
                v-if="row.id !== 'default' && row.status === 'active'"
                type="primary"
                link
                :loading="enteringId === row.id"
                @click="handleEnter(row)"
              >
                进入该空间
              </el-button>
              <span v-else class="muted">—</span>
            </template>
          </el-table-column>
        </el-table>
        <p v-if="disabledSpaces.length" class="state-hint">
          {{
            disabledSpaces
              .map((s) => `${s.display_name || s.id}（${statusLabel(s.status)}）`)
              .join('、')
          }}： 已禁用或隔离的空间不可登录、不可进入，也不能恢复为新空间。
        </p>
        <p v-else class="state-hint">
          默认空间是当前安装的控制面入口；恢复出来的空间是独立数据空间，不共享账号或权限。
        </p>
      </el-card>

      <el-card class="restore-card">
        <template #header>
          <div class="card-header">
            <span class="card-title">恢复为新数据空间</span>
            <el-tag type="info">不会覆盖任何现有空间</el-tag>
          </div>
        </template>

        <el-alert
          type="warning"
          :closable="false"
          show-icon
          title="恢复会创建一个全新的独立空间，原空间保持不变。只有默认空间本地超级管理员可以恢复、复核与进入空间。"
        />

        <el-form label-width="180px" class="restore-form" @submit.prevent>
          <el-form-item label="备份包" required>
            <input
              ref="fileInputEl"
              type="file"
              accept=".zip,application/zip"
              class="file-input"
              @change="onFileChange"
            />
            <div v-if="selectedFile" class="backup-summary">
              <div><strong>备份摘要（本地文件）</strong></div>
              <div>文件名：{{ selectedFile.name }}</div>
              <div>大小：{{ formatSize(selectedFile.size) }}</div>
              <div>最后修改：{{ formatTime(selectedFile.lastModified) }}</div>
            </div>
            <div v-else class="field-hint">
              请选择 .zip 备份包；提交后由服务端校验并进入后台恢复流程。
            </div>
          </el-form-item>

          <el-form-item label="新空间名称" required>
            <el-input
              v-model="restoreForm.displayName"
              maxlength="60"
              show-word-limit
              placeholder="例如：上级单位 / 某某县数据空间"
            />
          </el-form-item>

          <el-form-item label="备份密码">
            <el-input
              v-model="restoreForm.backupPassword"
              type="password"
              show-password
              autocomplete="new-password"
              placeholder="加密备份的解密密码（未加密备份可留空）"
            />
          </el-form-item>

          <el-form-item label="当前管理员登录密码" required>
            <el-input
              v-model="restoreForm.confirmPassword"
              type="password"
              show-password
              autocomplete="current-password"
              placeholder="用于本次高风险操作的本人密码确认"
            />
          </el-form-item>

          <el-form-item label="说明">
            <el-input
              v-model="restoreForm.note"
              type="textarea"
              :rows="2"
              maxlength="300"
              show-word-limit
              placeholder="例如：备份来源、恢复目的、复核联系人"
            />
          </el-form-item>

          <el-form-item>
            <el-button
              type="danger"
              :loading="restoring"
              :disabled="restoring"
              @click="submitRestore"
            >
              提交恢复为新空间
            </el-button>
          </el-form-item>
        </el-form>

        <div class="risk-box">
          <strong>操作前须知</strong>
          <ul>
            <li>原空间的数据、账号、权限与附件不会被覆盖或修改；备份会写入新空间目录。</li>
            <li>
              只有默认空间的活动超级管理员（本机超级管理员）可以发起恢复、复核与进入其他空间。
            </li>
            <li>
              来自备份的超管不会自动获得登录与权限，须由本地超管在目标空间复核；批准后也只是该空间的超管。
            </li>
            <li>
              跨机且未携带个人信息密钥的旧备份包：恢复后身份证号、联系电话等敏感字段可能无法解密，
              <strong>系统不承诺可解密</strong
              >；请优先使用本机生成的新备份，或先通过服务端只读预检确认可用性。
            </li>
            <li>
              服务端提供只读的恢复前预检（按备份文件名，仅返回“是否存在 / 是否加密 /
              密钥信息是否可用”三个提示，不改动任何数据）；
              提交后请以下方作业状态、备份摘要、失败原因与风险提示为准，失败不会显示为成功。
            </li>
          </ul>
        </div>

        <el-alert
          v-if="currentJob"
          class="job-status"
          :type="jobAlertType(currentJob.status)"
          :closable="false"
          show-icon
          :title="`恢复作业 ${currentJob.id}：${jobStatusLabel(currentJob.status)}`"
        >
          <div class="job-lines">
            <div v-if="currentJob.target_space_id">目标空间：{{ currentJob.target_space_id }}</div>
            <div v-if="currentJob.error_message">错误：{{ currentJob.error_message }}</div>
            <div v-if="currentJob.preflight">
              <strong>服务端预检差异：</strong>
              <pre class="preflight-json">{{ pretty(currentJob.preflight) }}</pre>
            </div>
            <div v-if="currentJob.summary || currentJob.backup_summary">
              <strong>备份摘要：</strong>
              <pre class="preflight-json">{{
                pretty(currentJob.summary || currentJob.backup_summary)
              }}</pre>
            </div>
            <div v-if="currentJob.warnings?.length">
              <strong>风险提示：</strong>{{ currentJob.warnings.join('；') }}
            </div>
          </div>
        </el-alert>

        <div v-if="currentJob" class="review-steps">
          <strong>后续复核步骤</strong>
          <ol>
            <li>等待恢复作业完成（本页会自动刷新状态；失败时按错误提示处理）。</li>
            <li>
              在下方“恢复超级管理员复核”中填写目标空间 ID 并加载列表，逐项核对备份里恢复出的超管。
            </li>
            <li>
              复核（批准保留或停用）由默认空间本地超级管理员完成；来自备份的超管不会自动获得登录与权限。
            </li>
            <li>
              如需在该空间操作，使用空间列表中的“进入该空间”；成功后本机会切换为该空间的独立会话。
            </li>
          </ol>
          <el-button
            v-if="currentJob.target_space_id && jobSucceeded(currentJob.status)"
            type="primary"
            @click="reloginSpace(currentJob.target_space_id)"
          >
            重新登录目标空间
          </el-button>
        </div>
      </el-card>

      <el-card class="jobs-card">
        <template #header>
          <div class="card-header">
            <span class="card-title">恢复作业</span>
            <el-button :loading="jobsLoading" @click="refreshJobs">刷新作业</el-button>
          </div>
        </template>
        <el-table v-loading="jobsLoading" border :data="jobs" style="width: 100%">
          <el-table-column prop="id" label="作业 ID" min-width="150" />
          <el-table-column prop="display_name" label="新空间名称" min-width="150" />
          <el-table-column label="状态" width="140">
            <template #default="{ row }">
              <el-tag :type="jobTagType(row.status)">
                {{ jobStatusLabel(row.status) }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column prop="target_space_id" label="目标空间" min-width="160" />
          <el-table-column label="错误" min-width="180">
            <template #default="{ row }">
              {{ row.error_message || '—' }}
            </template>
          </el-table-column>
          <el-table-column label="创建时间" width="180">
            <template #default="{ row }">
              {{ formatTime(row.created_at) }}
            </template>
          </el-table-column>
        </el-table>
        <el-empty v-if="!jobsLoading && !jobs.length" description="暂无恢复作业" :image-size="64" />
      </el-card>

      <el-card class="preauth-card">
        <template #header>
          <div class="card-header">
            <span class="card-title">导入预授权</span>
            <el-button :loading="authsLoading" @click="refreshAuthorizations">刷新</el-button>
          </div>
        </template>
        <p class="state-hint">
          预授权只允许被授权的默认空间活动账号发起一次“恢复为新空间”，不能进入空间、管理空间或复核。
          本机超级管理员发起恢复无需预授权。
        </p>
        <el-form :inline="true" class="preauth-form" @submit.prevent>
          <el-form-item label="被授权账号">
            <el-input
              v-model="preauthForm.granteeUsername"
              placeholder="默认空间活动账号 username"
              autocomplete="off"
            />
          </el-form-item>
          <el-form-item label="有效小时">
            <el-input-number v-model="preauthForm.hours" :min="1" :max="168" />
          </el-form-item>
          <el-form-item label="说明">
            <el-input v-model="preauthForm.note" maxlength="200" placeholder="可选" />
          </el-form-item>
          <el-form-item>
            <el-button type="primary" :loading="creatingAuth" @click="createPreauthorization">
              创建导入预授权
            </el-button>
          </el-form-item>
        </el-form>
        <el-table v-loading="authsLoading" border :data="authorizations" style="width: 100%">
          <el-table-column prop="id" label="授权 ID" min-width="120" />
          <el-table-column label="被授权主管" min-width="150">
            <template #default="{ row }">
              {{ row.grantee_username || row.grantee_user_id }}
            </template>
          </el-table-column>
          <el-table-column label="到期时间" width="180">
            <template #default="{ row }">
              {{ formatTime(row.expires_at) }}
            </template>
          </el-table-column>
          <el-table-column label="状态" width="130">
            <template #default="{ row }">
              <el-tag :type="authorizationStatus(row).type">
                {{ authorizationStatus(row).label }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="110" fixed="right">
            <template #default="{ row }">
              <el-button
                v-if="authorizationStatus(row).label === '有效'"
                type="danger"
                link
                @click="revokeAuthorization(row)"
              >
                撤销
              </el-button>
              <span v-else class="muted">—</span>
            </template>
          </el-table-column>
        </el-table>
        <el-empty
          v-if="!authsLoading && !authorizations.length"
          description="暂无预授权；仅需要在允许其他活动账号发起恢复时创建"
          :image-size="64"
        />
      </el-card>

      <el-card class="reviews-card">
        <template #header>
          <div class="card-header">
            <span class="card-title">待复核恢复超级管理员</span>
            <div class="review-filter">
              <el-input
                v-model="reviewSpaceId"
                placeholder="输入已恢复的目标空间 ID"
                class="space-filter-input"
              />
              <el-button :loading="reviewsLoading" @click="loadReviews">加载复核列表</el-button>
            </div>
          </div>
        </template>
        <p class="state-hint">
          复核由默认空间本地超级管理员操作，且必须指定已完成恢复的目标空间。 当前操作空间：<strong
            >{{ currentSpaceId }}</strong
          >。 复核只影响目标空间内对应的恢复超管账号，不会授予默认空间权限。
        </p>
        <el-alert
          v-if="reviewError"
          type="error"
          :closable="false"
          show-icon
          :title="reviewError"
        />
        <el-alert
          v-if="reviewSuccessSpaceId"
          class="review-success"
          type="success"
          :closable="false"
          show-icon
          title="复核操作已提交；来自备份的超管须复核批准后才可登录目标空间。"
        >
          <el-button type="primary" link @click="reloginSpace(reviewSuccessSpaceId)">
            重新登录目标空间以刷新会话
          </el-button>
        </el-alert>
        <el-table v-loading="reviewsLoading" border :data="reviews" style="width: 100%">
          <el-table-column label="用户名" min-width="150">
            <template #default="{ row }">
              {{ row.username || row.user_name }}
            </template>
          </el-table-column>
          <el-table-column prop="user_id" label="用户 ID" min-width="110" />
          <el-table-column prop="status" label="状态" width="130" />
          <el-table-column label="操作" min-width="220" fixed="right">
            <template #default="{ row }">
              <el-button
                v-if="row.status === 'pending'"
                type="success"
                link
                @click="submitReview(row, 'approve')"
              >
                批准保留
              </el-button>
              <el-button
                v-if="row.status === 'pending'"
                type="danger"
                link
                @click="submitReview(row, 'deactivate')"
              >
                停用该超管
              </el-button>
              <span v-if="row.status !== 'pending'" class="muted">{{
                statusLabel(row.status)
              }}</span>
            </template>
          </el-table-column>
        </el-table>
        <el-empty
          v-if="!reviewsLoading && !reviews.length"
          description="当前空间暂无待复核记录"
          :image-size="64"
        />
      </el-card>
    </template>

    <!-- 四段式错误弹窗（管理员支持能力 §4 / S5） -->
    <ErrorDialog
      v-model="errorDialogVisible"
      :message="errorDialogMessage"
      :tech-detail="errorDialogTechDetail"
      :can-diagnose="canDiagnose"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import PageHeader from '@/components/common/PageHeader.vue'
import ErrorDialog from '@/components/common/ErrorDialog.vue'
import { buildErrorTechnicalDetail, hasFourPartLabels } from '@/utils/errorDialog'
import { getErrorMessage } from '@/utils/getErrorMessage'
import { isAdminUser } from '@/utils/roleAccess'
import { useAuthStore } from '@/stores/auth'
import { useDangerConfirm } from '@/composables/useDangerConfirm'
import { useRouterSafe } from '@/composables/useRouterSafe'
import { setSelectedSpaceId, getTokenSpaceId, setCurrentSpaceId } from '@/utils/dataSpace'
import { formatDateTime as formatTime } from '@/utils/datetime'
import {
  createRestoreAuthorization,
  getRestoreAuthorizations,
  getRestoreJobs,
  getSpaces,
  getSpaceReviews,
  restoreAsNewSpace,
  reviewRestoredSpaceUser,
  revokeRestoreAuthorization,
  type RestoreAuthorization,
  type RestoreJob,
  type SpaceItem,
  type SpaceReview,
} from '@/api/spaces'

defineOptions({ name: 'DataSpaces' })

const authStore = useAuthStore()
const router = useRouterSafe()
const { confirmDanger } = useDangerConfirm()

const currentSpaceId = computed(
  () => authStore.currentSpaceId || getTokenSpaceId(authStore.token || '') || ''
)
const isControlAdmin = computed(() => {
  const user: any = authStore.user
  return Boolean(
    user &&
    (user.role === 'super_admin' || user.is_superuser === true) &&
    currentSpaceId.value === 'default'
  )
})

const loading = ref(false)
const jobsLoading = ref(false)
const authsLoading = ref(false)
const creatingAuth = ref(false)
const reviewsLoading = ref(false)
const enteringId = ref('')
const restoring = ref(false)
const loadError = ref('')
const reviewError = ref('')
const reviewSuccessSpaceId = ref('')

const spaces = ref<SpaceItem[]>([])
const jobs = ref<RestoreJob[]>([])
const authorizations = ref<RestoreAuthorization[]>([])
const reviews = ref<SpaceReview[]>([])
const currentJob = ref<RestoreJob | null>(null)
const selectedFile = ref<File | null>(null)
const fileInputEl = ref<HTMLInputElement | null>(null)
const reviewSpaceId = ref('')
// 管理员支持能力 §4 / S5：四段式错误（后端 detail）用 ErrorDialog 弹窗，其余仍走 toast
const errorDialogVisible = ref(false)
const errorDialogMessage = ref('')
const errorDialogTechDetail = ref('')
const canDiagnose = isAdminUser()

const restoreForm = reactive({
  displayName: '',
  backupPassword: '',
  confirmPassword: '',
  note: '',
})
const preauthForm = reactive({
  granteeUsername: '',
  hours: 24,
  note: '',
})

const disabledSpaces = computed(() =>
  spaces.value.filter((s) => s.id !== 'default' && s.status !== 'active')
)

let pollTimer: ReturnType<typeof setInterval> | null = null
let polling = false

function errorMessage(error: any, fallback: string): string {
  const message = getErrorMessage(error, fallback)
  if (message !== fallback) return message
  // 兼容旧接口返回的 { error: "…" } 形态；新接口统一走 message/detail。
  const legacy = error?.response?.data?.error ?? error?.data?.error
  return typeof legacy === 'string' && legacy.trim() ? legacy.trim() : fallback
}

function statusLabel(status?: string): string {
  const labels: Record<string, string> = {
    active: '可用',
    restoring: '恢复中',
    staging: '暂存中',
    validating: '校验中',
    snapshotting: '快照中',
    activating: '激活中',
    rolled_back: '已回滚',
    quarantined: '已隔离',
    disabled: '已禁用',
    pending: '待处理',
    running: '处理中',
    completed: '已完成',
    completed_pending_review: '待复核',
    failed: '失败',
    revoked: '已撤销',
    consumed: '已使用',
    expired: '已过期',
  }
  const key = status || 'active'
  return labels[key] ?? key
}

function statusTagType(status?: string): 'success' | 'warning' | 'danger' | 'info' {
  if (!status || status === 'active') return 'success'
  if (status === 'restoring') return 'warning'
  if (status === 'quarantined' || status === 'disabled') return 'danger'
  return 'info'
}

function jobSucceeded(status?: string): boolean {
  return status === 'completed'
}

function jobActive(status?: string): boolean {
  return [
    'pending',
    'queued',
    'running',
    'verifying',
    'restoring',
    'staging',
    'validating',
    'snapshotting',
    'activating',
  ].includes(status || '')
}

function jobAlertType(status?: string): 'success' | 'warning' | 'error' | 'info' {
  if (jobSucceeded(status)) return 'success'
  if (status === 'failed') return 'error'
  if (jobActive(status)) return 'warning'
  return 'info'
}

function jobTagType(status?: string): 'success' | 'warning' | 'danger' | 'info' {
  const type = jobAlertType(status)
  return type === 'error' ? 'danger' : type
}

function jobStatusLabel(status?: string): string {
  if (jobActive(status)) return `${statusLabel(status)}（自动刷新）`
  return statusLabel(status)
}

function authorizationStatus(auth: any): {
  label: string
  type: 'success' | 'warning' | 'danger' | 'info'
} {
  if (auth.revoked_at) return { label: '已撤销', type: 'info' }
  if (auth.consumed_at || auth.consumed_job_id) return { label: '已使用', type: 'info' }
  if (auth.expires_at && new Date(auth.expires_at).getTime() <= Date.now()) {
    return { label: '已过期', type: 'info' }
  }
  return { label: '有效', type: 'success' }
}

function formatSize(size?: number): string {
  if (!size || size < 0) return '0 B'
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  if (size < 1024 * 1024 * 1024) return `${(size / 1024 / 1024).toFixed(1)} MB`
  return `${(size / 1024 / 1024 / 1024).toFixed(2)} GB`
}

function pretty(value: unknown): string {
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

function onFileChange(event: Event): void {
  const files = (event.target as HTMLInputElement).files
  selectedFile.value = files && files.length ? files[0] : null
}

async function loadSpaces(): Promise<void> {
  spaces.value = await getSpaces()
}

async function refreshJobs(): Promise<void> {
  if (jobsLoading.value) return
  jobsLoading.value = true
  try {
    const page = await getRestoreJobs()
    jobs.value = page.items
    if (currentJob.value) {
      const updated = page.items.find((j) => j.id === currentJob.value?.id)
      if (updated) currentJob.value = { ...currentJob.value, ...updated }
    }
    if (jobSucceeded(currentJob.value?.status)) {
      await loadSpaces().catch(() => undefined)
      if (currentJob.value?.target_space_id && !reviewSpaceId.value) {
        reviewSpaceId.value = currentJob.value.target_space_id
        await loadReviews()
      }
    }
  } catch (error) {
    loadError.value = errorMessage(error, '加载恢复作业失败，请稍后重试')
  } finally {
    jobsLoading.value = false
  }
}

async function refreshAuthorizations(): Promise<void> {
  authsLoading.value = true
  try {
    authorizations.value = (await getRestoreAuthorizations()).items
  } catch (error) {
    loadError.value = errorMessage(error, '加载恢复预授权失败，请稍后重试')
  } finally {
    authsLoading.value = false
  }
}

async function loadAll(): Promise<void> {
  loading.value = true
  loadError.value = ''
  try {
    await loadSpaces()
    await Promise.all([refreshJobs(), refreshAuthorizations()])
    await loadReviews()
  } catch (error) {
    loadError.value = errorMessage(error, '加载数据空间失败，请稍后重试')
  } finally {
    loading.value = false
  }
}

async function loadReviews(): Promise<void> {
  const spaceId = reviewSpaceId.value.trim()
  if (!spaceId) {
    reviews.value = []
    reviewError.value = ''
    return
  }
  reviewsLoading.value = true
  reviewError.value = ''
  try {
    reviews.value = (await getSpaceReviews(spaceId)).items
  } catch (error) {
    reviews.value = []
    reviewError.value = errorMessage(error, '加载待复核恢复超级管理员失败')
  } finally {
    reviewsLoading.value = false
  }
}

async function handleEnter(space: any): Promise<void> {
  const ok = await confirmDanger({
    title: '进入其他数据空间',
    message: `将切换到「${space.display_name || space.id}」（${space.id}）并替换当前浏览器会话。\n当前默认空间的登录状态会退出，跨空间账号和权限不会混用。`,
    confirmButtonText: '进入该空间',
  })
  if (!ok) return
  enteringId.value = space.id
  try {
    await authStore.enterDataSpace(space.id)
    ElMessage.success(`已进入 ${space.display_name || space.id}`)
    openDashboard()
  } catch (error) {
    ElMessage.error(errorMessage(error, '进入数据空间失败'))
  } finally {
    enteringId.value = ''
  }
}

function openDashboard(): void {
  router.pushSafe('/dashboard')
}

async function submitRestore(): Promise<void> {
  const displayName = restoreForm.displayName.trim()
  if (!selectedFile.value) {
    ElMessage.warning('请先选择备份包')
    return
  }
  if (!displayName) {
    ElMessage.warning('请填写新空间名称')
    return
  }
  if (!restoreForm.confirmPassword) {
    ElMessage.warning('请输入当前管理员登录密码以确认本次操作')
    return
  }
  const ok = await confirmDanger({
    title: '确认恢复为新数据空间',
    message:
      '系统将把所选备份包恢复成一个全新的独立数据空间，原空间保持不变。\n' +
      `新空间：${displayName}\n` +
      '提交后进入后台恢复流程。来自备份的超管须由默认空间本地超级管理员复核后才可用。',
    confirmButtonText: '确认恢复为新空间',
    typedConfirmation: displayName,
  })
  if (!ok) return

  restoring.value = true
  loadError.value = ''
  try {
    const result: any = await restoreAsNewSpace({
      display_name: displayName,
      backup_file: selectedFile.value,
      password: restoreForm.backupPassword || undefined,
      note: restoreForm.note.trim() || undefined,
      confirmPassword: restoreForm.confirmPassword,
    })
    const jobId = result?.job_id ?? result?.id
    if (!jobId) throw new Error('恢复任务已提交但服务端未返回作业编号，请刷新作业列表确认')
    currentJob.value = {
      id: String(jobId),
      status: result?.status || 'pending',
      target_space_id: result?.target_space_id,
      display_name: displayName,
    }
    ElMessage.success('恢复任务已受理，正在后台处理')
    restoreForm.confirmPassword = ''
    selectedFile.value = null
    if (fileInputEl.value) fileInputEl.value.value = ''
    await Promise.all([refreshJobs(), refreshAuthorizations()])
  } catch (error) {
    loadError.value = errorMessage(error, '提交恢复为新空间失败')
    if (hasFourPartLabels(loadError.value)) {
      errorDialogMessage.value = loadError.value
      errorDialogTechDetail.value = buildErrorTechnicalDetail(error)
      errorDialogVisible.value = true
    } else {
      ElMessage.error(loadError.value)
    }
    await refreshAuthorizations().catch(() => undefined)
  } finally {
    restoring.value = false
  }
}

async function createPreauthorization(): Promise<void> {
  const username = preauthForm.granteeUsername.trim()
  if (!username) {
    ElMessage.warning('请填写被授权账号')
    return
  }
  const ok = await confirmDanger({
    title: '创建导入预授权',
    message: `确认授权默认空间活动账号「${username}」在 ${preauthForm.hours} 小时内发起一次“恢复为新空间”？\n该授权不能用于进入空间、管理空间或复核。`,
    confirmButtonText: '创建预授权',
    typedConfirmation: username,
  })
  if (!ok) return
  creatingAuth.value = true
  try {
    await createRestoreAuthorization({
      grantee_username: username,
      expires_at: new Date(Date.now() + preauthForm.hours * 60 * 60 * 1000).toISOString(),
      note: preauthForm.note.trim() || undefined,
    })
    ElMessage.success('导入预授权已创建')
    preauthForm.granteeUsername = ''
    preauthForm.note = ''
    await refreshAuthorizations()
  } catch (error) {
    loadError.value = errorMessage(error, '创建预授权失败')
    ElMessage.error(loadError.value)
  } finally {
    creatingAuth.value = false
  }
}

async function revokeAuthorization(auth: any): Promise<void> {
  const ok = await confirmDanger({
    title: '撤销导入预授权',
    message: `确认撤销对「${auth.grantee_username || auth.grantee_user_id}」的恢复预授权吗？撤销后该主管不能再消费此授权。`,
    confirmButtonText: '撤销预授权',
  })
  if (!ok) return
  try {
    await revokeRestoreAuthorization(auth.id)
    ElMessage.success('预授权已撤销')
    await refreshAuthorizations()
  } catch (error) {
    ElMessage.error(errorMessage(error, '撤销预授权失败'))
  }
}

async function submitReview(row: any, decision: 'approve' | 'deactivate'): Promise<void> {
  const spaceId = reviewSpaceId.value.trim()
  if (!spaceId) {
    ElMessage.warning('请先填写已恢复的目标空间 ID')
    return
  }
  const username = row.username || row.user_name || String(row.user_id)
  const approve = decision === 'approve'
  const ok = await confirmDanger({
    title: approve ? '批准恢复超级管理员' : '停用恢复超级管理员',
    message: approve
      ? `确认在目标空间 ${spaceId} 中批准恢复超级管理员「${username}」？批准后该账号可在该空间行使超级管理员权限。`
      : `确认在目标空间 ${spaceId} 中停用恢复超级管理员「${username}」？停用后该账号将无法登录该空间。`,
    confirmButtonText: approve ? '批准保留' : '停用该超管',
    typedConfirmation: username,
  })
  if (!ok) return
  try {
    await reviewRestoredSpaceUser(spaceId, row.user_id, decision)
    ElMessage.success(approve ? '已批准保留' : '已停用该超管')
    reviewSuccessSpaceId.value = spaceId
    await loadReviews()
  } catch (error) {
    ElMessage.error(errorMessage(error, '提交复核失败'))
  }
}

async function reloginSpace(spaceId: string): Promise<void> {
  if (!spaceId) return
  const ok = await confirmDanger({
    title: '重新登录目标空间',
    message: `将退出当前浏览器会话，并把登录页的数据空间切换为 ${spaceId}。\n请使用目标空间内已开通的账号重新登录；默认空间会话不会带入目标空间。`,
    confirmButtonText: '退出并重新登录',
  })
  if (!ok) return
  setSelectedSpaceId(spaceId)
  setCurrentSpaceId('')
  try {
    await authStore.logout()
  } catch {
    /* 本地退出始终继续 */
  }
  router.pushSafe('/login')
}

onMounted(() => {
  if (isControlAdmin.value) {
    void loadAll()
    pollTimer = setInterval(() => {
      if (polling || loading.value) return
      if (jobs.value.some((j) => jobActive(j.status))) {
        polling = true
        refreshJobs()
          .catch(() => undefined)
          .finally(() => {
            polling = false
          })
      }
    }, 3000)
  }
})

onUnmounted(() => {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = null
  }
})
</script>

<style scoped>
.data-spaces {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.card-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}

.card-title {
  font-weight: 700;
  color: var(--color-text-primary);
}

.state-hint,
.field-hint,
.muted {
  margin: 8px 0 0;
  color: var(--color-text-secondary);
  font-size: 13px;
}

.restore-form {
  margin-top: 16px;
  max-width: 820px;
}

.file-input {
  max-width: 100%;
}

.backup-summary {
  margin-top: 8px;
  padding: 10px 12px;
  border-radius: var(--radius-md);
  background: var(--color-bg-hover);
  line-height: 1.8;
  font-size: 13px;
}

.risk-box {
  margin: 8px 0 16px;
  padding: 12px 16px;
  border: 1px solid var(--color-warning);
  border-radius: var(--radius-md);
  color: var(--color-text-primary);
}

.risk-box ul {
  margin: 6px 0 0;
  padding-left: 20px;
  line-height: 1.8;
}

.job-status {
  margin-top: 16px;
}

.job-lines {
  margin-top: 6px;
  line-height: 1.8;
  word-break: break-word;
}

.preflight-json {
  margin: 4px 0;
  padding: 8px;
  max-height: 240px;
  overflow: auto;
  white-space: pre-wrap;
  border-radius: var(--radius-sm);
  background: var(--color-bg-hover);
  font-size: 12px;
}

.review-steps {
  margin-top: 16px;
  line-height: 1.9;
}

.review-steps ol {
  margin: 6px 0 12px;
  padding-left: 20px;
}

.jobs-card,
.preauth-card,
.reviews-card {
  margin-top: 0;
}

.review-filter {
  display: flex;
  align-items: center;
  gap: 8px;
}

.space-filter-input {
  width: 260px;
}

.review-success {
  margin: 12px 0;
}
</style>
