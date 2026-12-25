<script setup lang="ts">
import type { LlmLog } from '@aihelms/shared'

defineProps<{ logs: LlmLog[]; loading: boolean }>()
const emit = defineEmits<{ open: [log: LlmLog] }>()

function formatTime(value: string | null): string {
  return value ? value.slice(0, 19) : '—'
}

function userLabel(log: LlmLog): string {
  if (!log.user) return '—'
  const department = log.user.department_name ? ` (${log.user.department_name})` : ''
  return `${log.user.display_name || log.user.username}${department}`
}

function clientLabel(log: LlmLog): string {
  return log.client || '—'
}
</script>

<template>
  <div v-if="loading" class="py-12 text-center text-sm text-slate-500">加载中...</div>
  <div v-else-if="logs.length === 0" class="py-12 text-center text-sm text-slate-500">暂无模型调用日志</div>
  <div v-else class="overflow-hidden rounded-xl border border-slate-200 bg-white">
    <table class="w-full text-sm">
      <thead class="bg-slate-50">
        <tr>
          <th v-for="title in ['时间', '用户', 'Key', '模型', '客户端', '状态', 'Tokens', '外部', '内部', '耗时']" :key="title" class="px-4 py-2.5 text-left font-medium text-slate-700">{{ title }}</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="log in logs" :key="log.id" class="cursor-pointer border-t border-slate-100 hover:bg-slate-50" @click="emit('open', log)">
          <td class="px-4 py-2.5 text-xs text-slate-500">{{ formatTime(log.started_at) }}</td>
          <td class="px-4 py-2.5 text-slate-900">{{ userLabel(log) }}</td>
          <td class="px-4 py-2.5 font-mono text-xs text-slate-700">{{ log.ai_key?.key_token || '—' }}</td>
          <td class="px-4 py-2.5 text-slate-700">{{ log.model }}</td>
          <td class="px-4 py-2.5 text-slate-700">{{ clientLabel(log) }}</td>
          <td class="px-4 py-2.5">
            <span class="rounded px-2 py-0.5 text-xs" :class="log.status === 'success' ? 'bg-green-50 text-green-700' : 'bg-red-50 text-red-700'">{{ log.status === 'success' ? '成功' : '失败' }}</span>
          </td>
          <td class="px-4 py-2.5 text-xs text-slate-600">
            <div>输入：{{ log.prompt_tokens }}</div><div>输出：{{ log.completion_tokens }}</div>
            <div>缓存读：{{ log.cache_read_tokens }}</div><div>缓存写：{{ log.cache_creation_tokens }}</div>
          </td>
          <td class="px-4 py-2.5 text-xs text-slate-600">¥{{ log.external_cost }}</td>
          <td class="px-4 py-2.5 text-xs text-slate-600">¥{{ log.internal_cost }}</td>
          <td class="px-4 py-2.5 text-xs text-slate-500">{{ log.duration_ms !== null ? `${log.duration_ms} ms` : '—' }}</td>
        </tr>
      </tbody>
    </table>
  </div>
</template>
