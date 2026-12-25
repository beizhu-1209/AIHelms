<script setup lang="ts">
import { Download } from 'lucide-vue-next'
import type { LlmLogFilters } from '@aihelms/shared'
import SearchableSelect from '../../../components/SearchableSelect.vue'

interface SelectOption { value: string | number; label: string; searchText?: string }
interface Props {
  filters: LlmLogFilters
  userOptions: SelectOption[]
  aiKeyOptions: SelectOption[]
  modelOptions: SelectOption[]
  exporting: boolean
}

defineProps<Props>()
const emit = defineEmits<{ search: []; reset: []; export: []; userChange: [] }>()
const startTime = defineModel<string>('startTime', { required: true })
const endTime = defineModel<string>('endTime', { required: true })
const userId = defineModel<number | ''>('userId', { required: true })
const aiKeyId = defineModel<number | ''>('aiKeyId', { required: true })
const onlyActive = defineModel<boolean>('onlyActive', { required: true })
const model = defineModel<string>('model', { required: true })
const provider = defineModel<string>('provider', { required: true })
const client = defineModel<string>('client', { required: true })
const status = defineModel<string>('status', { required: true })
</script>

<template>
  <div class="mb-4 flex flex-wrap items-center gap-3">
    <input v-model="startTime" type="datetime-local" class="rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-sm focus:border-purple-500 focus:outline-none" />
    <span class="text-sm text-slate-400">至</span>
    <input v-model="endTime" type="datetime-local" class="rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-sm focus:border-purple-500 focus:outline-none" />
    <SearchableSelect v-model="userId" :options="userOptions" placeholder="全部人员" search-placeholder="搜索姓名、账号或部门" class="w-44" @change="emit('userChange')" />
    <SearchableSelect v-model="aiKeyId" :options="aiKeyOptions" placeholder="全部 Key" search-placeholder="搜索人员、Key 或 Token" class="w-[26rem]" />
    <label class="inline-flex items-center gap-1.5 text-sm text-slate-600">
      <input v-model="onlyActive" type="checkbox" class="h-4 w-4 rounded border-slate-300 text-purple-600 focus:ring-purple-500" />
      仅看在用
    </label>
    <SearchableSelect v-model="model" :options="modelOptions" placeholder="全部模型" search-placeholder="搜索模型" class="w-52" />
    <select v-model="provider" class="rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-sm focus:border-purple-500 focus:outline-none">
      <option value="">全部供应商</option>
      <option v-for="item in filters.providers" :key="item" :value="item">{{ item }}</option>
    </select>
    <select v-model="client" class="rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-sm focus:border-purple-500 focus:outline-none">
      <option value="">全部客户端</option>
      <option v-for="item in filters.clients" :key="item" :value="item">{{ item }}</option>
    </select>
    <select v-model="status" class="rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-sm focus:border-purple-500 focus:outline-none">
      <option value="">全部状态</option>
      <option value="success">成功</option>
      <option value="failure">失败</option>
    </select>
    <button class="rounded-lg bg-purple-600 px-4 py-1.5 text-sm font-medium text-white hover:bg-purple-700" @click="emit('search')">查询</button>
    <button class="rounded-lg bg-slate-100 px-4 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-200" @click="emit('reset')">重置</button>
    <button class="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-60" :disabled="exporting" @click="emit('export')">
      <Download class="h-4 w-4" /> {{ exporting ? '导出中' : '导出' }}
    </button>
  </div>
</template>
