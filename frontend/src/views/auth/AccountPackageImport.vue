<template>
  <div class="account-import-page">
    <el-card class="import-card" shadow="always">
      <template #header>
        <div class="import-header">
          <div class="import-header-nav">
            <el-button
              link
              type="primary"
              :icon="ArrowLeft"
              data-testid="back-to-login"
              @click="goLogin"
            >
              返回登录
            </el-button>
          </div>
          <h2>导入账号开通包</h2>
          <p>
            全新机器可直接在登录前导入；已初始化机器可导入本机签发或已受信任签发机的账号包。其他来源的账号包请登录管理员后在「组织与权限
            → 账号开通包」导入。
          </p>
        </div>
      </template>

      <el-alert
        type="warning"
        :closable="false"
        show-icon
        title="账号包与包口令必须来自不同渠道。首次登录必须修改初始密码。导入不会修改本机超级管理员口令。"
      />

      <template v-if="!result">
        <el-upload
          drag
          action="#"
          accept=".apkg"
          :auto-upload="false"
          :limit="1"
          :on-change="onFileChange"
          :on-remove="onFileRemove"
        >
          <div class="upload-tip">拖拽账号包（.apkg）到此处，或点击选择</div>
        </el-upload>
        <el-input
          v-model="password"
          type="password"
          show-password
          autocomplete="off"
          placeholder="包口令"
          class="password-input"
        />
        <el-button type="primary" :loading="previewing" @click="preview">校验并预览</el-button>

        <div v-if="previewData" class="preview" data-testid="account-import-preview">
          <h3>包内容预览</h3>
          <p>组织：{{ previewData.organization_name }}（{{ previewData.organization_code }}）</p>
          <p>过期时间：{{ formatExpiry(previewData.expires_at) }}</p>
          <el-alert
            v-if="previewData.organization_exists"
            type="info"
            :closable="false"
            show-icon
            data-testid="account-import-existing-org"
            title="目标单位已存在：导入不会新建单位，将为该单位追加账号，并与现有授权合并（只增不减）。"
          />
          <div
            v-if="previewData.signer_fingerprint"
            class="signer-trust"
            data-testid="signer-trust"
          >
            <el-alert
              v-if="previewData.signer_trusted"
              type="success"
              :closable="false"
              show-icon
              title="信任状态：已信任（签发机已在本机信任列表中）"
            />
            <el-alert
              v-else
              type="warning"
              :closable="false"
              show-icon
              title="信任状态：未信任。首次来自该签发机，请通过独立渠道核对后再确认导入。"
            />
            <p v-if="previewData.signer_public_key">
              签发机公钥：<code data-testid="import-signer-public-key">{{
                previewData.signer_public_key
              }}</code>
            </p>
            <p>
              签发机指纹：<code data-testid="import-signer-fingerprint">{{
                previewData.signer_fingerprint
              }}</code>
            </p>
            <template v-if="!previewData.signer_trusted">
              <p class="trust-help">
                未在本机信任列表：已初始化机器需由超级管理员在「账号开通包」登记签发机信任；全新空库可按指纹核对后确认导入。
              </p>
              <el-checkbox v-model="trustAcknowledged" data-testid="ack-signer-fingerprint">
                我已通过独立渠道核对上述指纹
              </el-checkbox>
            </template>
          </div>
          <p v-if="previewData.authorization" data-testid="account-import-authorization">
            授权范围：页面 {{ previewData.authorization.page_count }} 个（可操作
            {{ previewData.authorization.edit_page_count }} / 只读
            {{ previewData.authorization.view_page_count }}），接口模块
            {{ previewData.authorization.module_count }} 个
          </p>
          <ul>
            <li v-for="account in previewData.accounts || []" :key="account.username">
              {{ account.full_name || account.username }}（{{ account.username }} /
              {{ account.role || '-' }} / {{ account.data_scope || '-' }}）
            </li>
          </ul>
          <div class="preview-actions">
            <el-button data-testid="back-to-upload" :disabled="confirming" @click="backToUpload">
              返回上一步
            </el-button>
            <el-button type="danger" :loading="confirming" @click="confirm">
              确认导入并创建账号
            </el-button>
          </div>
        </div>
      </template>

      <div v-else class="result" data-testid="account-import-result">
        <el-result icon="success" title="账号包导入成功" />
        <p>组织编码：{{ result.organization_code }}</p>
        <p v-if="result.organization_created === false">已向既有单位追加账号并合并授权。</p>
        <el-alert
          type="warning"
          :closable="false"
          show-icon
          title="导入只创建包内账号，不会修改本机超级管理员口令；若本机仍是出厂口令，请登录后立即修改。"
        />
        <p v-for="user in result.users" :key="user.user_id">
          {{ user.username }}（首次登录须修改密码）
        </p>
        <el-button type="primary" @click="goLogin">前往登录</el-button>
      </div>
    </el-card>
  </div>
</template>

<script setup lang="ts">
import { ref } from 'vue'
import { ElMessage, type UploadFile } from 'element-plus'
import { ArrowLeft } from '@element-plus/icons-vue'
import { post } from '@/api/request'
import { getErrorMessage } from '@/utils/getErrorMessage'
import { formatDateTimeLocale } from '@/utils/datetime'
import { useRouterSafe } from '@/composables/useRouterSafe'

interface PreviewAccount {
  username?: string
  full_name?: string
  role?: string
  data_scope?: string
}

interface PreviewData {
  organization_code: string
  organization_name: string
  expires_at: string | null
  organization_exists?: boolean
  accounts?: PreviewAccount[]
  signer_public_key?: string
  signer_fingerprint?: string
  signer_trusted?: boolean
  trust_required?: boolean
  authorization?: {
    page_count: number
    edit_page_count: number
    view_page_count: number
    module_count: number
  }
}

interface ImportResult {
  organization_code: string
  organization_created?: boolean
  users: Array<{ user_id: number; username: string }>
}

const { pushSafe } = useRouterSafe()
const file = ref<File | null>(null)
const password = ref('')
const previewing = ref(false)
const confirming = ref(false)
const previewData = ref<PreviewData | null>(null)
const result = ref<ImportResult | null>(null)
const trustAcknowledged = ref(false)
// 预览请求序号：返回上一步/换文件后，迟到的响应不得把预览态又写回来
let previewSeq = 0

function formatExpiry(value?: string | null): string {
  return value ? formatDateTimeLocale(value) : '长期有效'
}

function errorText(error: unknown, fallback: string): string {
  const detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
  if (detail && typeof detail === 'object' && 'message' in detail) {
    const message = (detail as { message?: unknown }).message
    if (typeof message === 'string' && message) return message
  }
  return getErrorMessage(error, fallback)
}

function invalidatePreview(): void {
  previewSeq += 1
  previewData.value = null
  trustAcknowledged.value = false
  previewing.value = false
}

function onFileChange(uploadFile: UploadFile): void {
  file.value = uploadFile.raw || null
  invalidatePreview()
}

function onFileRemove(): void {
  file.value = null
  invalidatePreview()
}

/** 从预览返回上传步：保留已选文件与包口令，方便直接再次预览或修改 */
function backToUpload(): void {
  if (confirming.value) return
  invalidatePreview()
}

function formData(): FormData {
  const form = new FormData()
  form.append('file', file.value as File)
  form.append('password', password.value)
  if (trustAcknowledged.value && previewData.value?.signer_fingerprint) {
    form.append('confirmed_fingerprint', previewData.value.signer_fingerprint)
  }
  return form
}

async function preview(): Promise<void> {
  if (!file.value || !password.value) {
    ElMessage.warning('请选择账号包并输入包口令')
    return
  }
  const seq = ++previewSeq
  previewing.value = true
  try {
    const data = await post<PreviewData>('/account-packages/preview', formData())
    if (seq !== previewSeq) return
    previewData.value = data
    trustAcknowledged.value = false
  } catch (error) {
    if (seq !== previewSeq) return
    previewData.value = null
    ElMessage.error(errorText(error, '账号包预览失败'))
  } finally {
    if (seq === previewSeq) previewing.value = false
  }
}

async function confirm(): Promise<void> {
  if (!file.value || !password.value || !previewData.value) {
    ElMessage.warning('请先完成账号包预览')
    return
  }
  if (previewData.value.trust_required && !trustAcknowledged.value) {
    ElMessage.warning('请先通过独立渠道核对签发机指纹并勾选确认')
    return
  }
  confirming.value = true
  try {
    result.value = await post<ImportResult>('/account-packages/confirm', formData())
    ElMessage.success('账号包导入成功')
  } catch (error) {
    ElMessage.error(errorText(error, '确认导入失败'))
  } finally {
    confirming.value = false
  }
}

function goLogin(): void {
  pushSafe('/login')
}
</script>

<style scoped>
.account-import-page {
  min-height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  background: var(--el-bg-color-page);
}
.import-card {
  width: min(680px, 100%);
}

@media (max-width: 480px) {
  .account-import-page {
    padding: 12px;
  }
}
.import-header h2 {
  margin: 0 0 8px;
}
.import-header-nav {
  margin-bottom: 4px;
  margin-left: -8px;
}
.import-header p {
  margin: 0;
  color: var(--el-text-color-secondary);
  font-size: 13px;
}
.upload-tip {
  padding: 28px 0;
  color: var(--el-text-color-secondary);
}
.password-input {
  margin: 16px 0;
}
.preview {
  margin-top: 20px;
}
.preview-actions {
  display: flex;
  justify-content: space-between;
  gap: 12px;
}
.signer-trust {
  margin: 12px 0;
  padding: 10px 12px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
}
.signer-trust code {
  word-break: break-all;
}
.result {
  margin-top: 16px;
}
</style>
