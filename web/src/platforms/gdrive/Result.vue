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
    resumable_commit: '分块断点续传提交（resumable_commit）',
    zero_byte_create: '空文件直创（zero_byte_create）',
    remote_verified: '预绑定 ID 远端核实（remote_verified）',
    manual: '人工核验',
  }[src] ?? src
})
</script>
<template>
  <div class="gdrive-receipt">
    <h3>Google Drive 上传回执（历史不可篡改）</h3>
    <dl v-if="evidence" class="kv">
      <dt>远端展示路径</dt><dd>{{ evidence.remote_path ?? '—' }}</dd>
      <dt>对象标识（fileId）</dt><dd><code>{{ evidence.remote_fs_id ?? '—' }}</code></dd>
      <dt>文件大小</dt><dd>{{ typeof evidence.size === 'number' ? formatBytes(evidence.size) : '—' }}</dd>
      <dt v-if="evidence.md5">MD5 摘要</dt><dd v-if="evidence.md5"><code>{{ evidence.md5 }}</code></dd>
      <dt>回执来源</dt><dd>{{ sourceLabel }}</dd>
      <dt>已核验账号 ID</dt><dd>{{ evidence.verified_uid ?? '—' }}</dd>
      <dt>核验时间</dt><dd>{{ typeof evidence.verified_at === 'number' ? date(evidence.verified_at) : '—' }}</dd>
    </dl>
    <p v-else class="muted">来源：{{ sourceLabel }}</p>

    <template v-if="observation">
      <h4 style="margin-top: 12px">最近一次远端只读观察</h4>
      <dl class="kv">
        <dt>当前存在状态</dt>
        <dd>
          {{
            observation.exists
              ? '仍存在于个人云端硬盘（未入回收站）'
              : observation.trashed
                ? '对象已被移入 Google Drive 回收站（历史回执不受影响）'
                : '按 fileId 未找到或无读取权限（历史回执不受影响）'
          }}
        </dd>
        <dt>观察时间</dt><dd>{{ typeof observation.queried_at === 'number' ? date(observation.queried_at) : '—' }}</dd>
        <dt v-if="observation.remote_fs_id">对象 fileId</dt>
        <dd v-if="observation.remote_fs_id"><code>{{ observation.remote_fs_id }}</code></dd>
      </dl>
    </template>
    <p v-if="receipt.query_error" class="notice">最近远端查询异常（保留上次可靠观察）：{{ receipt.query_error }}</p>
    <details><summary>原始回执 JSON</summary><pre>{{ JSON.stringify(receipt, null, 2) }}</pre></details>
  </div>
</template>
