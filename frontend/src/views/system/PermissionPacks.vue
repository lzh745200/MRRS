<template>
  <div class="permission-packs-page" :class="{ 'is-embedded': embedded }">
    <el-card>
      <PageHeader
        v-if="!embedded"
        title="权限包管理"
        subtitle="配置菜单权限套餐，绑定给普通用户后可批量控制其可见功能板块"
      >
        <template #extra>
          <el-button type="primary" @click="openCreate">
            <el-icon><Plus /></el-icon>新建权限包
          </el-button>
        </template>
      </PageHeader>

      <el-table v-loading="loading" :data="packs" border>
        <el-table-column prop="name" label="名称" min-width="140" />
        <el-table-column label="描述" min-width="200">
          <template #default="{ row }">{{ row.description || '-' }}</template>
        </el-table-column>
        <el-table-column label="菜单数" width="90" align="center">
          <template #default="{ row }">{{ row.menu_keys?.length ?? 0 }}</template>
        </el-table-column>
        <el-table-column prop="bound_user_count" label="绑定人数" width="90" align="center" />
        <el-table-column label="状态" width="90" align="center">
          <template #default="{ row }">
            <el-tag :type="row.is_active ? 'success' : 'info'">
              {{ row.is_active ? '启用' : '停用' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="创建时间" width="170">
          <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="220" fixed="right">
          <template #default="{ row }">
            <el-button text type="primary" @click="openEdit(row)">编辑</el-button>
            <el-button text type="primary" @click="openBind(row)">绑定用户</el-button>
            <el-button text type="danger" @click="handleDelete(row)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-card>

    <!-- 新建/编辑对话框 -->
    <el-dialog
      v-model="editDialogVisible"
      append-to-body
      :title="editingPack ? '编辑权限包' : '新建权限包'"
      :width="DIALOG_MD"
      destroy-on-close
    >
      <el-form label-width="90px">
        <el-form-item label="名称" required>
          <el-input v-model="editForm.name" placeholder="请输入权限包名称" />
        </el-form-item>
        <el-form-item label="描述">
          <el-input
            v-model="editForm.description"
            type="textarea"
            :rows="2"
            placeholder="可选，说明该套餐用途"
          />
        </el-form-item>
        <el-form-item label="菜单权限">
          <!-- 2026-10-26：「系统配置」由「备份与存储」迁至「系统设置」。
               存量包若只勾了「备份与存储」聚合页，迁移后不再包含系统配置 —— 此处显式提示，
               避免管理员把"入口消失"误判为故障。 -->
          <el-alert
            type="info"
            :closable="false"
            show-icon
            class="pack-migration-tip"
            title="系统配置已迁至「系统设置」"
            description="若本包仅勾选了「备份与存储」聚合页，请补勾「系统设置」聚合页（或单独勾「系统配置」），否则成员将看不到系统配置入口。"
          />
          <el-tree
            ref="menuTreeRef"
            :data="menuTreeData"
            node-key="key"
            show-checkbox
            :default-checked-keys="editDefaultCheckedKeys"
            style="width: 100%; max-height: 320px; overflow: auto"
          >
            <template #default="{ data }">{{ data?.label || '' }}</template>
          </el-tree>
        </el-form-item>
        <el-form-item label="状态">
          <el-switch v-model="editForm.is_active" active-text="启用" inactive-text="停用" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="editDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="savePack">保存</el-button>
      </template>
    </el-dialog>

    <!-- 绑定用户对话框 -->
    <el-dialog
      v-model="bindDialogVisible"
      append-to-body
      :title="bindingPack ? `绑定用户到「${bindingPack.name}」` : '绑定用户'"
      :width="DIALOG_MD"
      destroy-on-close
      @opened="preselectBoundUsers"
    >
      <el-table
        ref="bindTableRef"
        :data="bindableUsers"
        border
        @selection-change="handleBindSelectionChange"
      >
        <el-table-column type="selection" width="48" />
        <el-table-column label="姓名" min-width="120">
          <template #default="{ row }">{{ row.full_name || row.username }}</template>
        </el-table-column>
        <el-table-column prop="username" label="用户名" min-width="120" />
        <el-table-column label="角色" width="110" align="center">
          <template #default="{ row }">
            <el-tag v-if="row.role === 'user'" type="primary">普通用户</el-tag>
            <el-tag v-else-if="row.role === 'viewer'" type="info">访客</el-tag>
            <el-tag v-else>{{ row.role }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="当前权限包" min-width="120">
          <template #default="{ row }">
            <el-tag v-if="bindingPack && row.permission_pack_id === bindingPack.id" type="success"
              >本包</el-tag
            >
            <el-tag v-else-if="row.permission_pack_id" type="warning">其他包</el-tag>
            <span v-else>角色默认</span>
          </template>
        </el-table-column>
      </el-table>
      <template #footer>
        <el-button @click="bindDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="binding" @click="saveBind">保存绑定</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { DIALOG_MD } from '@/config/dialog'
import { unwrapList } from '@/utils/unwrapList'
import { ref, computed, onMounted } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Plus } from '@element-plus/icons-vue'
import {
  listPermissionPacks,
  createPermissionPack,
  updatePermissionPack,
  deletePermissionPack,
  bindPackUsers,
  unbindPackUsers,
  type PermissionPack,
} from '@/api/permissionPack'
import { apiRequest } from '@/api/request'
import { useMenuStore } from '@/stores/menu'
import type { MenuEntry, MenuSection } from '@/stores/menu'

import { format } from '@/utils'
import PageHeader from '@/components/common/PageHeader.vue'

/**
 * 菜单树节点（el-tree 数据源）。
 * 契约 §6：菜单树由 `/menus/all` 的 v2 sections 渲染为"板块 → 入口 → Tab"三级；
 * 板块节点 isSection=true，仅作展示分组，不写入权限包 menu_keys（保存协议仍是旧 key 数组）。
 */
interface MenuTreeNode {
  key: string
  label: string
  children?: MenuTreeNode[]
  isSection?: boolean
}

const packs = ref<PermissionPack[]>([])
const loading = ref(false)
const menuTreeData = ref<MenuTreeNode[]>([])
const menuTreeRef = ref<any>()
const menuStore = useMenuStore()

/** 板块分组节点 key 集合：展示用，不属于后端菜单 key，保存时剔除 */
const sectionKeySet = computed(() => {
  const keys = new Set<string>()
  for (const node of menuTreeData.value) {
    if (node.isSection) keys.add(node.key)
  }
  return keys
})

// 叶子菜单 key 集合：父级 key（存在 children 的）不参与勾选回显
const leafKeySet = computed(() => {
  const parents = new Set<string>()
  const walk = (items: MenuTreeNode[]) => {
    for (const item of items) {
      if (item.children?.length) {
        parents.add(item.key)
        walk(item.children)
      }
    }
  }
  walk(menuTreeData.value)
  const leaves = new Set<string>()
  const collect = (items: MenuTreeNode[]) => {
    for (const item of items) {
      if (!parents.has(item.key)) leaves.add(item.key)
      if (item.children?.length) collect(item.children)
    }
  }
  collect(menuTreeData.value)
  return leaves
})

// ── 编辑对话框 ──
const editDialogVisible = ref(false)
const editingPack = ref<PermissionPack | null>(null)
const saving = ref(false)
const editForm = ref({ name: '', description: '', is_active: true })
const editDefaultCheckedKeys = ref<string[]>([])

function openCreate() {
  editingPack.value = null
  editForm.value = { name: '', description: '', is_active: true }
  editDefaultCheckedKeys.value = []
  editDialogVisible.value = true
}

function openEdit(row: any) {
  editingPack.value = row
  editForm.value = {
    name: row.name,
    description: row.description || '',
    is_active: row.is_active !== false,
  }
  // 仅叶子 key 回显（父级由树的半选态表达）
  editDefaultCheckedKeys.value = (row.menu_keys || []).filter((k: string) =>
    leafKeySet.value.has(k)
  )
  editDialogVisible.value = true
}

async function savePack() {
  const name = editForm.value.name.trim()
  if (!name) {
    ElMessage.error('请输入权限包名称')
    return
  }
  let menuKeys: string[] = editDefaultCheckedKeys.value
  const tree = menuTreeRef.value
  if (
    tree &&
    typeof tree.getCheckedKeys === 'function' &&
    typeof tree.getHalfCheckedKeys === 'function'
  ) {
    menuKeys = [
      ...(tree.getCheckedKeys() as string[]),
      ...(tree.getHalfCheckedKeys() as string[]),
    ].filter((key) => !sectionKeySet.value.has(key))
  }
  const payload = {
    name,
    description: editForm.value.description,
    menu_keys: menuKeys,
    is_active: editForm.value.is_active,
  }
  saving.value = true
  try {
    if (editingPack.value) {
      await updatePermissionPack(editingPack.value.id, payload)
    } else {
      await createPermissionPack(payload)
    }
    editDialogVisible.value = false
    await loadPacks()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '保存失败')
  } finally {
    saving.value = false
  }
}

// ── 删除 ──
async function handleDelete(row: any) {
  try {
    await ElMessageBox.confirm(
      `确定删除权限包「${row.name}」吗？已绑定用户将回落角色默认菜单。`,
      '删除确认',
      { type: 'warning' }
    )
  } catch {
    return
  }
  try {
    await deletePermissionPack(row.id)
    await loadPacks()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '删除失败')
  }
}

// ── 绑定用户 ──
const bindDialogVisible = ref(false)
const bindingPack = ref<PermissionPack | null>(null)
const binding = ref(false)
const bindableUsers = ref<any[]>([])
/** 表格多选结果（模板内联箭头会让 tsc 推断为隐式 any，故收敛为具名处理器） */
type PackSelectionRow = { id: number }
const bindSelection = ref<PackSelectionRow[]>([])
function handleBindSelectionChange(rows: PackSelectionRow[]) {
  bindSelection.value = rows
}
const bindTableRef = ref<any>()

async function openBind(row: any) {
  bindingPack.value = row
  bindDialogVisible.value = true
  try {
    const res: any = await apiRequest({
      method: 'GET',
      url: '/users',
      params: { page: 1, page_size: 200 },
    })
    const users = unwrapList(res).items
    // 仅普通用户/访客可绑定（管理员不受权限包限制）
    const candidate = users as Array<{
      id: number
      role?: string
      full_name?: string
      username?: string
    }>
    bindableUsers.value = candidate.filter((u) => u.role === 'user' || u.role === 'viewer')
  } catch {
    ElMessage.error('加载用户列表失败')
  }
}

function preselectBoundUsers() {
  if (!bindingPack.value) return
  const table = bindTableRef.value
  if (!table || typeof table.toggleRowSelection !== 'function') return
  for (const u of bindableUsers.value) {
    table.toggleRowSelection(u, u.permission_pack_id === bindingPack.value.id)
  }
}

async function saveBind() {
  if (!bindingPack.value) return
  const selectedIds = new Set(bindSelection.value.map((u) => u.id))
  const boundIds = new Set(
    bindableUsers.value
      .filter((u) => u.permission_pack_id === bindingPack.value!.id)
      .map((u) => u.id)
  )
  const bindIds = [...selectedIds].filter((id) => !boundIds.has(id))
  const unbindIds = [...boundIds].filter((id) => !selectedIds.has(id))

  if (!bindIds.length && !unbindIds.length) {
    bindDialogVisible.value = false
    return
  }
  binding.value = true
  try {
    if (bindIds.length) await bindPackUsers(bindingPack.value.id, bindIds)
    if (unbindIds.length) await unbindPackUsers(bindingPack.value.id, unbindIds)
    bindDialogVisible.value = false
    await loadPacks()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '绑定保存失败')
  } finally {
    binding.value = false
  }
}

// ── 加载 ──
async function loadPacks() {
  loading.value = true
  try {
    packs.value = await listPermissionPacks()
  } catch {
    ElMessage.error('加载权限包列表失败')
    packs.value = []
  } finally {
    loading.value = false
  }
}

/** v2 入口（page/group/console）→ 树节点；console 的 tabs 作为第三级子节点 */
function toEntryNode(entry: MenuEntry): MenuTreeNode {
  const children =
    entry.kind === 'console'
      ? (entry.tabs ?? []).map((tab) => ({ key: tab.key, label: tab.label }))
      : (entry.children ?? []).map(toEntryNode)
  return children.length
    ? { key: entry.key, label: entry.label, children }
    : { key: entry.key, label: entry.label }
}

/** v2 sections → 三级 el-tree 数据：板块（分组）→ 入口 → Tab/子页面 */
function buildMenuTree(sections: MenuSection[]): MenuTreeNode[] {
  return sections.map((section) => ({
    key: section.key,
    label: section.label,
    isSection: true,
    children: section.items.map(toEntryNode),
  }))
}

/**
 * 加载全量菜单树。
 * 契约 §6：/menus/all 的 v2 sections 由 menuStore.fetchAllMenus() 统一获取
 * （不再读取前端静态菜单配置 menu-config，该文件已删除）。
 */
async function loadMenuTree() {
  try {
    menuTreeData.value = buildMenuTree(await menuStore.fetchAllMenus())
  } catch {
    // 菜单树加载失败不阻断页面：保存仍按既有 key 数组协议提交
    menuTreeData.value = []
  }
}

const formatDateTime = (v?: string | null): string =>
  format.formatDateTime(v, 'YYYY-MM-DD HH:mm', '-')

defineProps<{ embedded?: boolean }>()

onMounted(() => {
  loadPacks()
  loadMenuTree()
})
</script>

<style lang="scss" scoped>
.permission-packs-page {
  padding: 20px;
}

.permission-packs-page.is-embedded {
  padding: 0;
}

.page-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 16px;
}

.page-header h2 {
  margin: 0 0 4px;
  font-size: 20px;
}

.description {
  margin: 0;
  color: var(--color-text-secondary);
  font-size: 13px;
}

/* 权限包迁移提示：与菜单树留出间距，避免贴边 */
.pack-migration-tip {
  margin-bottom: 8px;
  width: 100%;
}
</style>
