<script setup lang="ts">
import { computed } from 'vue'
import { date, formatBytes } from '../../shared/display'

const props = defineProps<{ receipt: Record<string, unknown> }>()
const evidence = computed(() => {
  const raw = props.receipt.evidence
  return raw && typeof raw === 'object' && !Array.isArray(raw)
    ? (raw as Record<string, unknown>)
    : null
})
const observation = computed(() => {
  const raw = props.receipt.review_status
  return raw && typeof raw === 'object' && !Array.isArray(raw)
    ? (raw as Record<string, unknown>)
    : null
})
const sourceLabel = computed(() => {
  const src = String(evidence.value?.source ?? props.receipt.source ?? '')
  return {
    create: '标准分片合并（create）',
    precreate_rapid: '预创建秒传（precreate_rapid）',
    manual: '人工核验',
  }[src] ?? src
})
</script>
<template>
  <div class="baidu-receipt">
    <h3>百度网盘上传回执（历史不可篡改）</h3>
    <dl v-if="evidence" class="kv">
      <dt>远端路径</dt><dd>{{ evidence.remote_path ?? '—' }}</dd>
      <dt>文件标识（fs_id）</dt><dd>{{ evidence.remote_fs_id ?? '—' }}</dd>
      <dt>文件大小</dt><dd>{{ typeof evidence.size === 'number' ? formatBytes(evidence.size) : '—' }}</dd>
      <dt>回执来源</dt><dd>{{ sourceLabel }}</dd>
      <dt>已核验 UID</dt><dd>{{ evidence.verified_uid ?? '—' }}</dd>
      <dt>核验时间</dt><dd>{{ typeof evidence.verified_at === 'number' ? date(evidence.verified_at) : '—' }}</dd>
    </dl>
    <p v-else class="muted">来源：{{ sourceLabel }}</p>

    <template v-if="observation">
      <h4 style="margin-top: 12px">最近一次远端只读观察</h4>
      <dl class="kv">
        <dt>当前存在状态</dt>
        <dd>{{ observation.exists ? '仍存在于远端路径' : '远端路径未找到（历史回执不受影响）' }}</dd>
        <dt>观察时间</dt><dd>{{ typeof observation.queried_at === 'number' ? date(observation.queried_at) : '—' }}</dd>
        <dt v-if="observation.remote_fs_id">当前 fs_id</dt>
        <dd v-if="observation.remote_fs_id">{{ observation.remote_fs_id }}</dd>
      </dl>
    </template>
    <p v-if="receipt.query_error" class="notice">最近远端查询异常（保留上次可靠观察）：{{ receipt.query_error }}</p>
    <details><summary>原始回执 JSON</summary><pre>{{ JSON.stringify(receipt, null, 2) }}</pre></details>
  </div>
</template>
