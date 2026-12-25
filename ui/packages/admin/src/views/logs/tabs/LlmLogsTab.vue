<script setup lang="ts">
import { computed, ref, watch, onMounted } from 'vue'
import { useRoute } from 'vue-router'
import {
  getLlmLogs,
  getLlmLogById,
  getLlmLogContent,
  getLlmLogFilters,
  createExportTask,
  toast,
  type LlmLog,
  type LlmLogContent,
  type LlmLogDetail,
  type LlmLogFilters,
} from '@aihelms/shared'
import Pagination from '../../../components/Pagination.vue'
import LlmLogDetailDrawer from '../components/LlmLogDetailDrawer.vue'
import LlmLogFiltersBar from '../components/LlmLogFiltersBar.vue'
import LlmLogTable from '../components/LlmLogTable.vue'

const logs = ref<LlmLog[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(20)
const route = useRoute()
const loading = ref(false)
const exporting = ref(false)
const exportNotice = ref('')

const filters = ref<LlmLogFilters>({ users: [], ai_keys: [], models: [], providers: [], clients: [], user_key_pairs: [], content_visible: false })
const filterStartTime = ref('')
const filterEndTime = ref('')
const filterUserId = ref<number | ''>('')
const filterAiKeyId = ref<number | ''>('')
const filterModel = ref('')
const filterOnlyActive = ref(false)
const routeModels = ref<string[]>([])
const filterProvider = ref('')
const filterStatus = ref<string>('')
const filterClient = ref('')

const drawerOpen = ref(false)
const selectedLog = ref<LlmLog | null>(null)
const detail = ref<LlmLogDetail | null>(null)
const content = ref<LlmLogContent | null>(null)
const contentLoading = ref(false)
let detailRequestId = 0

const visibleModelOptions = computed(() => {
  if (!filterOnlyActive.value) return filters.value.models
  return filters.value.models.filter((m) => m.active)
})

const userOptions = computed(() => filters.value.users.map((user) => ({
  value: user.id,
  label: user.display_name || user.username,
  searchText: `${user.username} ${user.department_name || ''}`,
})))

const userById = computed(() => new Map(filters.value.users.map((user) => [user.id, user])))

const keyUserIdsMap = computed(() => {
  const result = new Map<number, Set<number>>()
  for (const pair of filters.value.user_key_pairs) {
    const userIds = result.get(pair.ai_key_id) || new Set<number>()
    userIds.add(pair.user_id)
    result.set(pair.ai_key_id, userIds)
  }
  return result
})

const availableAiKeys = computed(() => {
  if (filterUserId.value === '') return filters.value.ai_keys
  return filters.value.ai_keys.filter((key) => (
    keyUserIdsMap.value.get(key.id)?.has(Number(filterUserId.value))
  ))
})

const aiKeyOptions = computed(() => availableAiKeys.value.map((key) => {
  const userIds = [...(keyUserIdsMap.value.get(key.id) || [])]
  const selectedUser = filterUserId.value === '' ? undefined : userById.value.get(Number(filterUserId.value))
  const userLabel = selectedUser
    ? (selectedUser.display_name || selectedUser.username)
    : userIds.length === 1
      ? (userById.value.get(userIds[0])?.display_name || userById.value.get(userIds[0])?.username || '未知人员')
      : `${userIds.length}人使用`
  const relatedUsers = userIds.map((userId) => {
    const user = userById.value.get(userId)
    return user ? `${user.display_name} ${user.username} ${user.department_name}` : ''
  }).join(' ')
  const token = key.key_token || '无 Token'
  return {
    value: key.id,
    label: `${userLabel} / ${key.name} / ${token}`,
    searchText: `${relatedUsers} ${key.name} ${token}`,
  }
}))

const modelOptions = computed(() => visibleModelOptions.value.map((model) => ({
  value: model.value,
  label: model.value,
})))

watch(visibleModelOptions, (options) => {
  if (filterModel.value && !options.some((m) => m.value === filterModel.value)) {
    filterModel.value = ''
  }
})

function buildQueryParams() {
  return {
    start_time: filterStartTime.value || undefined,
    end_time: filterEndTime.value || undefined,
    user_id: filterUserId.value === '' ? undefined : Number(filterUserId.value),
    ai_key_id: filterAiKeyId.value === '' ? undefined : Number(filterAiKeyId.value),
    model: routeModels.value.length ? undefined : filterModel.value || undefined,
    models: routeModels.value.length ? routeModels.value.join(',') : undefined,
    provider: filterProvider.value || undefined,
    status: filterStatus.value ? (filterStatus.value as 'success' | 'failure') : undefined,
    client: filterClient.value || undefined,
  }
}

async function loadLogs(): Promise<void> {
  loading.value = true
  try {
    const res = await getLlmLogs({ page: page.value, page_size: pageSize.value, ...buildQueryParams() })
    logs.value = res.items
    total.value = res.total
  } catch (e) {
    toast.error((e as { message?: string }).message || '加载失败')
  } finally {
    loading.value = false
  }
}

async function loadFilters(): Promise<void> {
  try {
    filters.value = await getLlmLogFilters()
    resetKeyIfMismatched()
  } catch {
    /* ignore */
  }
}

function resetKeyIfMismatched(): void {
  if (filterAiKeyId.value !== '' && !availableAiKeys.value.some((key) => key.id === filterAiKeyId.value)) {
    filterAiKeyId.value = ''
  }
}

function applyRouteFilters(): void {
  const q = route.query
  if (typeof q.start_date === 'string') filterStartTime.value = `${q.start_date}T00:00`
  if (typeof q.end_date === 'string') filterEndTime.value = `${q.end_date}T23:59`
  if (typeof q.user_id === 'string') filterUserId.value = Number(q.user_id)
  if (typeof q.ai_key_id === 'string') filterAiKeyId.value = Number(q.ai_key_id)
  if (typeof q.model === 'string') filterModel.value = q.model
  if (typeof q.models === 'string') routeModels.value = q.models.split(',').map((item) => item.trim()).filter(Boolean)
}

function handleSearch(): void {
  routeModels.value = []
  page.value = 1
  loadLogs()
}

function handleReset(): void {
  filterStartTime.value = ''
  filterEndTime.value = ''
  filterUserId.value = ''
  filterAiKeyId.value = ''
  filterModel.value = ''
  filterOnlyActive.value = false
  routeModels.value = []
  filterProvider.value = ''
  filterStatus.value = ''
  filterClient.value = ''
  page.value = 1
  loadLogs()
}

function handlePageChange(p: number): void {
  page.value = p
  loadLogs()
}

async function handleExport(): Promise<void> {
  exporting.value = true
  try {
    await createExportTask({
      source: 'usage_logs',
      export_type: 'llm',
      task_name: '模型调用日志导出',
      params: buildQueryParams(),
    })
    exportNotice.value = '导出任务已创建，请到资源审计 > 导出任务下载表格'
  } catch (e) {
    toast.error((e as { message?: string }).message || '创建导出任务失败')
  } finally {
    exporting.value = false
  }
}

async function loadDetail(logId: number, requestId: number): Promise<void> {
  try {
    const result = await getLlmLogById(logId)
    if (requestId === detailRequestId) detail.value = result
  } catch (e) {
    if (requestId === detailRequestId) toast.error((e as { message?: string }).message || '加载详情失败')
  }
}

async function loadContent(logId: number, requestId: number): Promise<void> {
  try {
    const result = await getLlmLogContent(logId)
    if (requestId === detailRequestId) content.value = result
  } catch (e) {
    if (requestId === detailRequestId) toast.error((e as { message?: string }).message || '加载正文失败')
  } finally {
    if (requestId === detailRequestId) contentLoading.value = false
  }
}

function handleOpenDetail(log: LlmLog): void {
  const requestId = ++detailRequestId
  selectedLog.value = log
  detail.value = null
  content.value = null
  contentLoading.value = true
  drawerOpen.value = true
  loadDetail(log.id, requestId)
  loadContent(log.id, requestId)
}

function handleCloseDetail(): void {
  detailRequestId += 1
  drawerOpen.value = false
  setTimeout(() => {
    selectedLog.value = null
    detail.value = null
    content.value = null
    contentLoading.value = false
  }, 100)
}

onMounted(() => {
  applyRouteFilters()
  loadFilters()
  loadLogs()
})
</script>

<template>
  <div>
    <LlmLogFiltersBar
      v-model:start-time="filterStartTime"
      v-model:end-time="filterEndTime"
      v-model:user-id="filterUserId"
      v-model:ai-key-id="filterAiKeyId"
      v-model:only-active="filterOnlyActive"
      v-model:model="filterModel"
      v-model:provider="filterProvider"
      v-model:client="filterClient"
      v-model:status="filterStatus"
      :filters="filters"
      :user-options="userOptions"
      :ai-key-options="aiKeyOptions"
      :model-options="modelOptions"
      :exporting="exporting"
      @user-change="resetKeyIfMismatched"
      @search="handleSearch"
      @reset="handleReset"
      @export="handleExport"
    />

    <div v-if="exportNotice" class="mb-4 flex items-center justify-between rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800">
      <span>{{ exportNotice }}</span>
      <RouterLink to="/export-tasks" class="rounded-md border border-emerald-300 bg-white px-3 py-1 text-xs font-semibold text-emerald-700 hover:bg-emerald-100">去下载</RouterLink>
    </div>

    <LlmLogTable :logs="logs" :loading="loading" @open="handleOpenDetail" />

    <Pagination
      v-if="total > 0"
      :page="page"
      v-model:page-size="pageSize"
      :total="total"
      @change="handlePageChange"
    />

    <LlmLogDetailDrawer
      v-if="selectedLog"
      :open="drawerOpen"
      :log="selectedLog"
      :detail="detail"
      :content="content"
      :content-loading="contentLoading"
      @close="handleCloseDetail"
    />
  </div>
</template>
