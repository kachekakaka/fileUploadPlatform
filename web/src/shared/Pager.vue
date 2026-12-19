<script setup lang="ts">
import { computed } from 'vue'

const props = withDefaults(
  defineProps<{
    total: number
    page: number
    pageSize?: number
    label?: string
  }>(),
  { pageSize: 100, label: '分页导航' },
)
const emit = defineEmits<{ 'update:page': [value: number] }>()

const totalPages = computed(() => Math.max(1, Math.ceil(props.total / props.pageSize)))
const currentPage = computed(() => Math.min(Math.max(1, props.page), totalPages.value))
const start = computed(() => (props.total ? (currentPage.value - 1) * props.pageSize + 1 : 0))
const end = computed(() => Math.min(props.total, currentPage.value * props.pageSize))

function go(next: number) {
  const clamped = Math.min(Math.max(1, next), totalPages.value)
  if (clamped !== props.page) emit('update:page', clamped)
}
</script>
<template>
  <nav v-if="total > pageSize" class="row pager" :aria-label="label">
    <span class="muted">
      第 {{ currentPage }} / {{ totalPages }} 页（共 {{ total }} 项，当前第 {{ start }}–{{ end }} 项）
    </span>
    <ElButton size="small" :disabled="currentPage <= 1" @click="go(currentPage - 1)">上一页</ElButton>
    <ElButton size="small" :disabled="currentPage >= totalPages" @click="go(currentPage + 1)">下一页</ElButton>
  </nav>
</template>
<style scoped>
.pager {
  margin-top: 10px;
  justify-content: flex-end;
}
</style>
