<script setup lang="ts">
import { computed } from 'vue'
import type { LlmLog, LlmLogContent, LlmLogDetail } from '@aihelms/shared'
import LogDrawer from './LogDrawer.vue'

interface Props {
  open: boolean
  log: LlmLog
  detail: LlmLogDetail | null
  content: LlmLogContent | null
  contentLoading: boolean
}

const props = defineProps<Props>()
const emit = defineEmits<{ close: [] }>()
const current = computed(() => props.detail || props.log)

function formatTime(value: string | null): string {
  return value ? value.slice(0, 19) : '—'
}

function clientLabel(log: LlmLog): string {
  if (!log.client) return '—'
  return log.client_version ? `${log.client} ${log.client_version}` : log.client
}

const detailInfo = computed(() => {
  const log = current.value
  const detail = props.detail
  return [
    { label: '时间', value: formatTime(log.started_at) },
    { label: '操作人', value: log.user ? `${log.user.display_name || log.user.username} / ${log.user.department_name || '—'}` : '—' },
    { label: 'Key', value: log.ai_key?.key_token || '—' },
    { label: '模型', value: log.model },
    { label: '客户端', value: clientLabel(log) },
    { label: '工作区', value: detail?.workspace ?? '—' },
    { label: '任务', value: detail?.task ?? '—' },
    { label: '来源 IP', value: detail?.requester_ip_address ?? '—', mono: true },
    { label: 'Provider', value: log.provider },
    { label: 'Call Type', value: log.call_type },
    { label: 'Tokens', value: `输入 ${log.prompt_tokens} / 输出 ${log.completion_tokens} / 合计 ${log.total_tokens}` },
    { label: '缓存读', value: log.cache_read_tokens },
    { label: '缓存写', value: log.cache_creation_tokens },
    { label: '外部成本', value: `¥${log.external_cost}` },
    { label: '外部成本细项', value: `输入 ¥${log.external_input_cost} / 输出 ¥${log.external_output_cost} / 缓存命中 ¥${log.external_cache_read_cost} / 缓存创建 ¥${log.external_cache_creation_cost}` },
    { label: '内部成本', value: `¥${log.internal_cost}` },
    { label: '内部成本细项', value: `输入 ¥${log.internal_input_cost} / 输出 ¥${log.internal_output_cost} / 缓存命中 ¥${log.internal_cache_read_cost} / 缓存创建 ¥${log.internal_cache_creation_cost}` },
    { label: '耗时', value: log.duration_ms !== null ? `${log.duration_ms} ms` : '—' },
    { label: '首 Token', value: log.ttft_ms !== null ? `${log.ttft_ms} ms` : '—' },
    { label: 'Session ID', value: log.session_id, mono: true },
    { label: '错误', value: log.error_message },
  ]
})

const blocks = computed(() => [
  { label: '请求', value: props.content?.messages, collapsed: true },
  { label: '返回', value: props.content?.response, collapsed: true },
  { label: 'Metadata', value: props.content?.metadata, collapsed: true },
])
</script>

<template>
  <LogDrawer
    :open="open"
    :title="current.model"
    :subtitle="current.request_id"
    :header-tag="{ text: current.status === 'success' ? '成功' : '失败', color: current.status === 'success' ? 'bg-green-50 text-green-700' : 'bg-red-50 text-red-700' }"
    :info="detailInfo"
    :content-hidden="content?.content_hidden"
    :content-loading="contentLoading"
    :json-blocks="blocks"
    @close="emit('close')"
  />
</template>
