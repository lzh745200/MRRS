<template>
  <div class="help-center">
    <!-- 搜索栏 -->
    <div class="help-header">
      <h2 class="help-title">帮助中心</h2>
      <div class="search-bar">
        <el-input
          v-model="searchQuery"
          placeholder="搜索帮助文档..."
          :prefix-icon="Search"
          size="large"
          clearable
          class="search-input"
          @keyup.enter="doSearch"
        >
          <template #append>
            <el-button :icon="Search" :loading="searching" @click="doSearch"> 搜索 </el-button>
          </template>
        </el-input>
      </div>
    </div>

    <!-- 搜索结果 -->
    <div v-if="searchResults.length > 0 && searchQuery" class="search-results-section">
      <el-card>
        <template #header>
          <div class="section-header">
            <span>搜索结果 ({{ searchTotal }} 条)</span>
            <el-button type="primary" link @click="clearSearch">清除</el-button>
          </div>
        </template>
        <div
          v-for="item in searchResults"
          :key="item.id"
          class="search-result-item"
          @click="viewArticle(item)"
        >
          <h4>{{ item.title }}</h4>
          <el-tag type="info" style="margin-right: 8px">{{ item.category }}</el-tag>
          <span class="search-snippet" v-html="highlightKeyword(item.snippet)" />
        </div>
        <EmptyState v-if="searchTotal === 0" type="no-search" text="未找到相关文档" />
      </el-card>
    </div>

    <!-- 主内容区 -->
    <div v-if="!searchQuery || searchResults.length === 0" class="help-body">
      <!-- 左侧分类树 -->
      <div class="help-sidebar">
        <el-card class="sidebar-card">
          <template #header>
            <span>文档分类</span>
          </template>
          <div class="category-list">
            <div
              v-for="cat in categories"
              :key="cat.key"
              class="category-item"
              :class="{ active: activeCategory === cat.key }"
              @click="selectCategory(cat.key)"
            >
              <span class="category-name">{{ cat.name }}</span>
              <el-tag type="info">{{ cat.count }}</el-tag>
            </div>
          </div>
          <EmptyState
            v-if="categories.length === 0 && !loadingCategories"
            text="暂无分类"
            :size="40"
          />
        </el-card>
      </div>

      <!-- 右侧内容区 -->
      <div class="help-content">
        <!-- 文章列表 -->
        <el-card v-if="viewMode === 'list'" class="content-card">
          <template #header>
            <div class="section-header">
              <span>{{ activeCategoryName || '全部文档' }}</span>
              <span class="article-count">共 {{ articlesTotal }} 篇</span>
            </div>
          </template>

          <el-table
            v-loading="loadingArticles"
            border
            :data="articles"
            style="cursor: pointer"
            @row-click="viewArticle"
          >
            <el-table-column prop="title" label="标题" min-width="250">
              <template #default="{ row }">
                <el-link type="primary" :underline="false">{{ row.title }}</el-link>
              </template>
            </el-table-column>
            <el-table-column prop="category" label="分类" width="120">
              <template #default="{ row }">
                <el-tag>{{ row.category }}</el-tag>
              </template>
            </el-table-column>
            <el-table-column label="标签" min-width="200">
              <template #default="{ row }">
                <el-tag v-for="tag in row.tags" :key="tag" type="info" style="margin-right: 4px">
                  {{ tag }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column prop="summary" label="摘要" min-width="200" show-overflow-tooltip />
          </el-table>

          <el-pagination
            v-if="articlesTotal > pageSize"
            v-model:current-page="currentPage"
            :page-size="pageSize"
            :total="articlesTotal"
            layout="prev, pager, next"
            class="pagination"
            @current-change="loadArticles"
          />

          <EmptyState v-if="!loadingArticles && articles.length === 0" text="暂无文档" />
        </el-card>

        <!-- 文章详情 -->
        <el-card v-if="viewMode === 'detail'" class="content-card">
          <template #header>
            <div class="section-header">
              <el-button type="primary" link :icon="ArrowLeft" @click="backToList">
                返回列表
              </el-button>
              <span style="flex: 1; text-align: center">{{ articleDetail?.title }}</span>
              <el-button
                v-if="isOnePager"
                type="primary"
                link
                :icon="Printer"
                class="one-pager-print"
                data-test="btn-print-one-pager"
                @click="printPage"
              >
                打印本页
              </el-button>
              <el-tag>{{ articleDetail?.category }}</el-tag>
            </div>
          </template>

          <div v-if="articleDetail" class="article-detail">
            <div v-if="isOnePager" class="one-pager-version" data-test="one-pager-version">
              管理员一页纸 · 版本 {{ appVersion }}
            </div>
            <div v-if="articleDetail.tags?.length" class="article-tags">
              <el-tag
                v-for="tag in articleDetail.tags"
                :key="tag"
                type="info"
                style="margin-right: 8px"
              >
                {{ tag }}
              </el-tag>
            </div>
            <!-- 结构化分层渲染：识别【小标题】分段 + 目录导航 -->
            <div v-if="articleSections.length > 1" class="article-toc">
              <span class="toc-label">目录</span>
              <a
                v-for="(sec, i) in articleSections.filter((s) => s.heading)"
                :key="i"
                class="toc-link"
                :href="`#help-sec-${i}`"
                >{{ sec.heading }}</a
              >
            </div>
            <div
              v-for="(sec, i) in articleSections"
              :id="`help-sec-${i}`"
              :key="i"
              class="article-section"
            >
              <h3 v-if="sec.heading" class="article-section-title">{{ sec.heading }}</h3>
              <p
                v-for="(ln, j) in sec.lines"
                :key="j"
                class="article-section-line"
                :class="{ 'shot-placeholder': isShotPlaceholder(ln) }"
              >
                {{ displayLine(ln) }}
              </p>
            </div>
            <div v-if="!articleSections.length" class="article-content" v-html="sanitizedContent" />
          </div>
          <EmptyState v-else type="error" text="文档加载失败" />
        </el-card>

        <!-- 系统信息 -->
        <el-card v-if="systemInfo && viewMode === 'list'" class="system-info-card">
          <template #header>
            <span>系统信息</span>
          </template>
          <el-descriptions :column="2" border>
            <el-descriptions-item label="系统名称">{{ systemInfo.name }}</el-descriptions-item>
            <el-descriptions-item label="简称">{{ systemInfo.short_name }}</el-descriptions-item>
            <el-descriptions-item label="版本">{{ systemInfo.version }}</el-descriptions-item>
            <el-descriptions-item label="说明">{{ systemInfo.description }}</el-descriptions-item>
            <el-descriptions-item label="技术支持">{{
              systemInfo.contact?.technical_support
            }}</el-descriptions-item>
            <el-descriptions-item label="反馈渠道">{{
              systemInfo.contact?.feedback
            }}</el-descriptions-item>
            <el-descriptions-item label="功能特性" :span="2">
              <el-tag
                v-for="feat in systemInfo.features"
                :key="feat"
                type="success"
                style="margin-right: 6px; margin-bottom: 4px"
              >
                {{ feat }}
              </el-tag>
            </el-descriptions-item>
          </el-descriptions>
        </el-card>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import EmptyState from '@/components/business/EmptyState/EmptyState.vue'
import { unwrapList } from '@/utils/unwrapList'
import { ref, computed, onMounted } from 'vue'
import { ElMessage } from 'element-plus'
import { Search, ArrowLeft, Printer } from '@element-plus/icons-vue'
import { SYSTEM_VERSION } from '@/config/constants'
import { helpApi } from '@/api/help'
import { sanitizeHtml } from '@/utils/sanitize'
import type {
  HelpCategory,
  HelpArticleSummary,
  HelpArticle,
  HelpSearchResult,
  SystemInfo,
} from '@/api/help'

type ViewMode = 'list' | 'detail'

const viewMode = ref<ViewMode>('list')
const activeCategory = ref('')
const searchQuery = ref('')
const searching = ref(false)
const loadingCategories = ref(false)
const loadingArticles = ref(false)

const categories = ref<HelpCategory[]>([])
const articles = ref<HelpArticleSummary[]>([])
const articlesTotal = ref(0)
const currentPage = ref(1)
const pageSize = ref(20)

const articleDetail = ref<HelpArticle | null>(null)

const searchResults = ref<HelpSearchResult[]>([])
const searchTotal = ref(0)

const systemInfo = ref<SystemInfo | null>(null)

const activeCategoryName = computed(() => {
  const cat = categories.value.find((c) => c.key === activeCategory.value)
  return cat?.name || ''
})

/** 解析纯文本帮助内容为结构化分段：[{heading, lines[]}] */
function parseArticleSections(raw: string): Array<{ heading: string; lines: string[] }> {
  if (!raw) return []
  const sections: Array<{ heading: string; lines: string[] }> = []
  let current: { heading: string; lines: string[] } | null = null
  for (const rawLine of raw.split(/\r?\n/)) {
    const line = rawLine.trim()
    if (!line) continue
    const head = /^【(.+?)】/.exec(line)
    if (head) {
      current = { heading: head[1], lines: [] }
      sections.push(current)
      const rest = line.slice(head[0].length).trim()
      if (rest) current.lines.push(rest)
    } else if (current) {
      current.lines.push(line)
    } else {
      sections.push({ heading: '', lines: [line] })
    }
  }
  return sections
}

const articleSections = computed(() => parseArticleSections(articleDetail.value?.content || ''))

/** 管理员一页纸（帮助文章 id=31）：显示打印按钮与版本页眉（版本号动态取，不硬编码）。 */
const ONE_PAGER_ARTICLE_ID = 31
const appVersion = SYSTEM_VERSION
const isOnePager = computed(() => articleDetail.value?.id === ONE_PAGER_ARTICLE_ID)

/** 截图占位标记：〔截图占位：画面名｜元素｜补拍人〕（未补齐不阻塞打印，渲染为灰框）。 */
const SHOT_PLACEHOLDER_RE = /^〔截图占位：(.+?)〕$/

function isShotPlaceholder(line: string): boolean {
  return SHOT_PLACEHOLDER_RE.test(line)
}

function displayLine(line: string): string {
  const matched = SHOT_PLACEHOLDER_RE.exec(line)
  if (!matched) return line
  return `截图待补：${matched[1].split('｜')[0]}`
}

function printPage(): void {
  window.print()
}

const sanitizedContent = computed(() => {
  if (!articleDetail.value?.content) return '(无内容)'
  return sanitizeHtml(articleDetail.value.content)
})

async function loadCategories() {
  loadingCategories.value = true
  try {
    const res = await helpApi.getCategories()
    categories.value = res.data?.categories || []
  } catch {
    ElMessage.error('加载分类列表失败')
  } finally {
    loadingCategories.value = false
  }
}

async function loadArticles() {
  loadingArticles.value = true
  try {
    const params: any = {
      page: currentPage.value,
      page_size: pageSize.value,
    }
    if (activeCategory.value) params.category = activeCategory.value
    const res = await helpApi.getArticles(params)
    articles.value = unwrapList<HelpArticleSummary>(res).items
    articlesTotal.value = res.data?.total || 0
  } catch {
    ElMessage.error('加载文档列表失败')
  } finally {
    loadingArticles.value = false
  }
}

async function viewArticle(row: { id: number }) {
  if (!row.id) return
  try {
    const res = await helpApi.getArticle(row.id)
    articleDetail.value = res.data || null
    viewMode.value = 'detail'
  } catch {
    ElMessage.error('加载文档详情失败')
  }
}

function selectCategory(key: string) {
  activeCategory.value = key
  currentPage.value = 1
  viewMode.value = 'list'
  articleDetail.value = null
  loadArticles()
}

function backToList() {
  viewMode.value = 'list'
  articleDetail.value = null
}

async function doSearch() {
  const q = searchQuery.value.trim()
  if (!q) {
    searchResults.value = []
    searchTotal.value = 0
    return
  }
  searching.value = true
  try {
    const res = await helpApi.search(q, 20)
    searchResults.value = unwrapList<HelpSearchResult>(res).items
    searchTotal.value = res.data?.total || 0
  } catch {
    ElMessage.error('搜索失败')
  } finally {
    searching.value = false
  }
}

function clearSearch() {
  searchQuery.value = ''
  searchResults.value = []
  searchTotal.value = 0
}

function highlightKeyword(snippet: string): string {
  // 先清理输入，防止 XSS
  const safe = sanitizeHtml(snippet || '')
  if (!searchQuery.value) return safe
  const escaped = searchQuery.value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
  // 注意：高亮必须用 class 而非内联 style —— sanitizeHtml 的 ALLOWED_ATTR 不含 style，
  // 内联样式会在第二次 sanitize 时被剥离导致高亮失效（class 在白名单内可保留）
  return sanitizeHtml(
    safe.replace(new RegExp(`(${escaped})`, 'gi'), '<span class="search-highlight">$1</span>')
  )
}

async function loadSystemInfo() {
  try {
    const res = await helpApi.getSystemInfo()
    systemInfo.value = res.data || null
  } catch {
    // 系统信息非必须，静默失败
  }
}

onMounted(() => {
  loadCategories()
  loadArticles()
  loadSystemInfo()
})
</script>

<style scoped lang="scss">
.help-center {
  padding: 20px;
  height: calc(100vh - 100px);
  overflow-y: auto;
}

.help-header {
  text-align: center;
  margin-bottom: 24px;
}

.help-title {
  font-size: 24px;
  font-weight: 600;
  color: $military-dark;
  margin: 0 0 16px;
}

.search-bar {
  max-width: 600px;
  margin: 0 auto;
}

.search-input {
  :deep(.el-input-group__append) {
    padding: 0;
  }
}

/* Search Results */
.search-results-section {
  margin-bottom: 20px;
}

.search-result-item {
  padding: 12px 0;
  border-bottom: 1px solid var(--color-bg-hover);
  cursor: pointer;
  transition: background 0.2s;

  &:hover {
    background: var(--color-bg-hover);
    padding-left: 8px;
  }

  h4 {
    margin: 0 0 8px;
    font-size: 15px;
    color: var(--color-primary);
  }
}

.search-snippet {
  font-size: 13px;
  color: var(--color-info);

  :deep(.search-highlight) {
    background: #fff3cd;
    padding: 0 2px;
    border-radius: 2px;
  }
}

.section-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
}

/* Body Layout */
.help-body {
  display: flex;
  gap: 20px;
}

.help-sidebar {
  width: 220px;
  flex-shrink: 0;
}

.sidebar-card {
  position: sticky;
  top: 20px;
}

.category-list {
  display: flex;
  flex-direction: column;
}

.category-item {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 10px 8px;
  cursor: pointer;
  border-radius: 4px;
  transition: background 0.2s;

  &:hover {
    background: var(--color-bg-hover);
  }

  &.active {
    background: var(--color-bg-active);
    color: var(--color-primary);
  }
}

.category-name {
  font-size: 14px;
}

.help-content {
  flex: 1;
  min-width: 0;
}

.content-card {
  margin-bottom: 20px;
}

.article-count {
  font-size: 12px;
  color: var(--color-info);
}

.pagination {
  margin-top: 16px;
  justify-content: center;
}

/* Article Detail */
.article-detail {
  padding: 8px 0;
}

.article-tags {
  margin-bottom: 16px;
}

.article-toc {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 14px;
  padding: 10px 14px;
  margin-bottom: 16px;
  background: #f2f7f4;
  border: 1px solid #dce8e0;
  border-radius: 6px;

  .toc-label {
    font-weight: 600;
    color: $military-dark;
  }

  .toc-link {
    color: #2e6b55;
    font-size: 13px;
    text-decoration: none;

    &:hover {
      text-decoration: underline;
    }
  }
}

.article-section {
  margin-bottom: 14px;

  .article-section-title {
    margin: 14px 0 8px;
    font-size: 16px;
    font-weight: 600;
    color: $military-dark;
    padding-left: 10px;
    border-left: 3px solid var(--color-accent-gold);
  }

  .article-section-line {
    margin: 6px 0;
    line-height: 1.8;
    color: var(--color-text-primary);
    font-size: 14px;
  }
}

.article-content {
  line-height: 1.8;
  color: var(--color-text-primary);
  font-size: 14px;
  /* 兜底分支渲染纯文本时保留换行（主渲染路径为 articleSections 分段） */
  white-space: pre-line;

  :deep(h2),
  :deep(h3) {
    color: $military-dark;
    margin: 16px 0 8px;
  }

  :deep(p) {
    margin: 8px 0;
  }

  :deep(code) {
    background: var(--color-bg-hover);
    padding: 2px 6px;
    border-radius: 3px;
    font-size: 13px;
  }

  :deep(pre) {
    background: var(--color-text-primary);
    color: var(--color-border-light);
    padding: 16px;
    border-radius: 6px;
    overflow-x: auto;
  }
}

.system-info-card {
  margin-bottom: 0;
}

/* 管理员一页纸（id=31） */
.one-pager-version {
  margin-bottom: 8px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.article-section-line.shot-placeholder {
  display: inline-block;
  padding: 6px 10px;
  border: 1px dashed var(--el-border-color);
  border-radius: 4px;
  color: var(--el-text-color-secondary);
  background: var(--el-fill-color-lighter);
  font-size: 12px;
}

/* 打印：隐藏导航/搜索/按钮，正文全宽，避免段内断页（仅作用于本页，不写全局规则） */
@media print {
  .help-header,
  .search-bar,
  .article-toc,
  .article-tags,
  .one-pager-print,
  .el-button,
  .el-tag {
    display: none !important;
  }

  .article-detail,
  .article-section {
    width: 100% !important;
  }

  .article-section {
    break-inside: avoid;
  }
}

@page {
  size: A4;
  margin: 12mm;
}
</style>
