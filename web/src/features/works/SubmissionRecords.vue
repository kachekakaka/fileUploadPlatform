<script setup lang="ts">
import { ref } from 'vue'
import { detailPath } from '../../app/paths'
import { shortId } from '../../shared/display'
import type { SubmissionEntry } from './pendingSubmission'

defineProps<{ entries: SubmissionEntry[]; baidu?: boolean }>()
const expanded = ref<string>()
defineEmits<{
  recover: [entry: SubmissionEntry, action: 'lookup' | 'retry']
  dismiss: [entry: SubmissionEntry]
}>()
</script>

<template>
  <section v-for="row in entries" :key="row.intent.key" class="panel" :aria-label="'作品 ' + shortId(row.intent.workId)">
    <template v-if="row.result">
      <div role="status" class="row">
        <span>作品 {{ shortId(row.intent.workId) }}</span>
        <span v-if="row.result.batch_id">已受理 {{ row.result.task_ids.length }} 个文件任务、{{ row.result.directory_operation_ids?.length ?? 0 }} 个目录操作</span>
        <span v-else>已受理 {{ row.result.task_ids.length }} 个任务</span>
        <RouterLink v-if="row.result.batch_id" :to="detailPath('batches', row.result.batch_id)">
          查看批次 {{ shortId(row.result.batch_id) }}
        </RouterLink>
        <ElButton v-if="row.result.batch_id && row.result.task_ids.length > 1" size="small"
          :aria-expanded="expanded === row.intent.key"
          @click="expanded = expanded === row.intent.key ? undefined : row.intent.key">
          {{ expanded === row.intent.key ? '收起文件任务' : '展开文件任务' }}
        </ElButton>
      </div>
      <ul v-if="row.result.task_ids.length && (!row.result.batch_id || row.result.task_ids.length === 1 || expanded === row.intent.key)">
        <li v-for="id in row.result.task_ids" :key="id">
          <RouterLink :to="detailPath('tasks', id)">查看任务 {{ shortId(id) }}</RouterLink>
        </li>
      </ul>
    </template>
    <template v-else>
      <p>待核对作品 {{ shortId(row.intent.workId) }} · 原请求键 <code>{{ row.intent.key }}</code></p>
      <p v-if="row.busy" role="status">正在等待原请求的结果…</p>
      <div v-else class="row">
        <ElButton @click="$emit('recover', row, 'lookup')">{{ baidu ? '按原键查回结果' : '查回原请求' }}</ElButton>
        <ElButton @click="$emit('recover', row, 'retry')">{{ baidu ? '按原请求重放' : '重试原请求' }}</ElButton>
        <ElButton @click="$emit('dismiss', row)">{{ baidu ? '已知悉，清除提示' : '结束本次操作' }}</ElButton>
        <small class="muted">仅清除本机提示，不取消后台任务。</small>
      </div>
    </template>
    <p v-if="row.error" class="notice error" role="alert">{{ row.error }}</p>
  </section>
</template>
