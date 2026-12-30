<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ApiError, batchProgress, manage } from '../../api/client'
import type { BatchProgress, ProgressDirectory as DirectoryOperation } from '../../api/types'
import { detailPath, pageLocation } from '../../app/paths'
import { embedPrefix } from '../../embed/context'
import { date, dirResultSource, message, shortId, state } from '../../shared/display'
import Pager from '../../shared/Pager.vue'
import Status from '../../shared/Status.vue'
import { waitingReason } from '../accounts/accountState'

type StatusFilter = 'all' | 'active' | 'abnormal' | 'succeeded'
const PAGE_SIZE = 100
const ACTIVE_STATES = new Set([
  'WAITING_DEPENDENCY', 'QUEUED', 'CLAIMED', 'VALIDATING', 'RUNNING', 'RETRY_WAIT', 'RECOVERY_PENDING',
])
const ABNORMAL_STATES = new Set(['FAILED', 'UNCERTAIN', 'CANCELLED', 'EXPIRED', 'BLOCKED'])
const TERMINAL_STATES = new Set(['SUCCEEDED', ...ABNORMAL_STATES])
const route = useRoute()
const id = String(route.params.id)
const batch = ref<BatchProgress>()
let deployment: string | undefined
let pending: AbortController | undefined
let retryDelay = 2000
let waitDelay = 2000
let lastWait = ''
const loading = ref(true)
const error = ref('')
const actionError = ref('')
const actionNotice = ref('')
const createdTarget = ref<{ kind: 'batches' | 'tasks'; id: string; label: string } | null>(null)
const resubmittedIds = ref<Set<string>>(new Set())
const busy = ref(false)
const resolvingDirId = ref<string | null>(null)
const resolveConclusion = ref<'succeeded' | 'failed' | 'uncertain'>('succeeded')
const resolveReason = ref('')
const resolveEvidence = ref('')
const resolveRemoteFsId = ref('')
const statusFilter = ref<StatusFilter>('all')
const dirPage = ref(1)
const taskPage = ref(1)
let pollTimer: ReturnType<typeof setTimeout> | undefined
let alive = true
let issued = 0
const actionKeys = new Map<string, string>()

function matchesStatusFilter(status: string, filter: StatusFilter) {
  if (filter === 'all') return true
  if (filter === 'active') return ACTIVE_STATES.has(status)
  if (filter === 'abnormal') return ABNORMAL_STATES.has(status)
  return status === 'SUCCEEDED'
}

const filterOptions = computed(() => {
  const dirs = batch.value?.directory_operations ?? []
  const tasks = batch.value?.tasks ?? []
  const all = dirs.length + tasks.length
  let activeCount = 0
  let abnormalCount = 0
  let succeededCount = 0
  for (const row of dirs) {
    if (ACTIVE_STATES.has(row.status)) activeCount += 1
    else if (ABNORMAL_STATES.has(row.status)) abnormalCount += 1
    else if (row.status === 'SUCCEEDED') succeededCount += 1
  }
  for (const row of tasks) {
    if (ACTIVE_STATES.has(row.status)) activeCount += 1
    else if (ABNORMAL_STATES.has(row.status)) abnormalCount += 1
    else if (row.status === 'SUCCEEDED') succeededCount += 1
  }
  return [
    { key: 'all' as const, label: '全部', count: all },
    { key: 'active' as const, label: '进行中', count: activeCount },
    { key: 'abnormal' as const, label: '异常', count: abnormalCount },
    { key: 'succeeded' as const, label: '已成功', count: succeededCount },
  ]
})

const filteredDirs = computed(() =>
  (batch.value?.directory_operations ?? []).filter(op => matchesStatusFilter(op.status, statusFilter.value)),
)
const filteredTasks = computed(() =>
  (batch.value?.tasks ?? []).filter(task => matchesStatusFilter(task.status, statusFilter.value)),
)
const pagedDirs = computed(() => {
  const start = (dirPage.value - 1) * PAGE_SIZE
  return filteredDirs.value.slice(start, start + PAGE_SIZE)
})
const pagedTasks = computed(() => {
  const start = (taskPage.value - 1) * PAGE_SIZE
  return filteredTasks.value.slice(start, start + PAGE_SIZE)
})

function setStatusFilter(next: StatusFilter) {
  if (statusFilter.value === next) return
  statusFilter.value = next
  dirPage.value = 1
  taskPage.value = 1
  resolvingDirId.value = null
}

watch(
  () => filteredDirs.value.length,
  length => {
    const maxPage = Math.max(1, Math.ceil(length / PAGE_SIZE))
    if (dirPage.value > maxPage) dirPage.value = maxPage
  },
)
watch(
  () => filteredTasks.value.length,
  length => {
    const maxPage = Math.max(1, Math.ceil(length / PAGE_SIZE))
    if (taskPage.value > maxPage) taskPage.value = maxPage
  },
)

const hasActiveOwned = computed(() => {
  if (!batch.value) return false
  const activeTask = batch.value.tasks.some(
    t => t.ownership === 'owned' && !TERMINAL_STATES.has(t.status),
  )
  const activeDir = batch.value.directory_operations.some(
    d => d.ownership === 'owned' && !TERMINAL_STATES.has(d.status),
  )
  return activeTask || activeDir
})

const countsEntries = computed(() =>
  Object.entries(batch.value?.counts ?? {}).filter(([, count]) => count > 0),
)

const backLocation = computed(() =>
  embedPrefix === '/embed' && batch.value
    ? detailPath('works', batch.value.work_id)
    : pageLocation(embedPrefix ? '/works' : '/upload'),
)

function clearPoll() {
  if (pollTimer !== undefined) {
    clearTimeout(pollTimer)
    pollTimer = undefined
  }
}

function keyFor(signature: string) {
  const existing = actionKeys.get(signature)
  if (existing) return existing
  const fresh = crypto.randomUUID()
  actionKeys.set(signature, fresh)
  return fresh
}

function invalidate(failure: unknown) {
  ++issued
  pending?.abort()
  clearPoll()
  batch.value = undefined
  createdTarget.value = null
  actionNotice.value = ''
  resolvingDirId.value = null
  error.value = message(failure)
  loading.value = false
}

function actionFailed(failure: unknown) {
  if (failure instanceof ApiError && (failure.code === 'binding' || [401, 403].includes(failure.status))) {
    invalidate(failure)
  } else {
    actionError.value = message(failure)
  }
}

function nextInterval(data: BatchProgress) {
  const waiting = data.waiting_accounts ?? []
  const count = waiting.reduce((sum, item) => sum + item.count, 0)
  const active = (row: { ownership: string; status: string }) =>
    row.ownership === 'owned' && !TERMINAL_STATES.has(row.status) && row.status !== 'WAITING_DEPENDENCY'
  const onlyWaiting = count && count === data.tasks.filter(active).length + data.directory_operations.filter(active).length
  const signature = onlyWaiting ? JSON.stringify([waiting, data.counts]) : ''
  waitDelay = signature && signature === lastWait ? Math.min(waitDelay * 2, 30000) : 2000
  lastWait = signature
  return waitDelay
}

async function load(auto = false) {
  if (!alive) return
  if (!auto) lastWait = ''
  clearPoll()
  pending?.abort()
  const controller = new AbortController()
  pending = controller
  const timeout = setTimeout(() => controller.abort(), 15000)
  const seq = ++issued
  try {
    const result = await batchProgress(id, controller.signal, deployment)
    if (!alive || seq !== issued) return
    const data = result.data
    deployment = result.deployment
    retryDelay = 2000
    batch.value = data
    error.value = ''
    if (hasActiveOwned.value) {
      pollTimer = setTimeout(() => void load(true), nextInterval(data))
    }
  } catch (failure) {
    if (!alive || seq !== issued) return
    if (failure instanceof ApiError && failure.status && ![408, 429].includes(failure.status) && failure.status < 500) {
      invalidate(failure)
      return
    }
    const problem = controller.signal.aborted ? '读取进度超时' : message(failure)
    error.value = problem + (batch.value ? ' 当前显示上次进度，正在自动重试。' : ' 正在自动重试。')
    pollTimer = setTimeout(() => void load(true), retryDelay)
    retryDelay = Math.min(retryDelay * 2, 30000)
  } finally {
    clearTimeout(timeout)
    if (pending === controller) pending = undefined
    if (alive && seq === issued) loading.value = false
  }
}

async function cancelBatch() {
  if (busy.value) return
  busy.value = true
  actionError.value = ''
  actionNotice.value = ''
  createdTarget.value = null
  const sig = 'cancel-batch:' + id
  try {
    const res = await manage<{
      cancelled_task_ids: string[]
      cancelled_directory_operation_ids: string[]
    }>(`/batches/${encodeURIComponent(id)}/cancel`, {}, 'POST', keyFor(sig), deployment)
    actionKeys.delete(sig)
    actionNotice.value = `已请求取消 ${res.cancelled_task_ids.length} 个文件任务与 ${res.cancelled_directory_operation_ids.length} 个目录操作。`
    await load()
  } catch (failure) {
    actionFailed(failure)
  } finally {
    busy.value = false
  }
}

function openDirResolve(op: DirectoryOperation) {
  resolvingDirId.value = op.id
  resolveConclusion.value = 'succeeded'
  resolveReason.value = ''
  resolveEvidence.value = ''
  const obsId = op.last_observation?.remote_fs_id
  resolveRemoteFsId.value =
    op.remote_fs_id ?? (typeof obsId === 'string' || typeof obsId === 'number' ? String(obsId) : '')
}

async function dirAction(op: DirectoryOperation, kind: 'cancel' | 'query' | 'resubmit') {
  if (busy.value) return
  busy.value = true
  actionError.value = ''
  actionNotice.value = ''
  createdTarget.value = null
  const sig = `dir:${kind}:${op.id}:${op.version}`
  try {
    const res = await manage<Record<string, unknown>>(
      `/directory-operations/${encodeURIComponent(op.id)}/${kind}`,
      {},
      'POST',
      keyFor(sig),
      deployment,
    )
    actionKeys.delete(sig)
    if (kind === 'query') {
      if (res.error) {
        actionError.value = `目录 ${op.remote_path} 远端查询异常（${String(res.error)}），已保留此前可靠观察。`
      } else {
        actionNotice.value = `已刷新目录 ${op.remote_path} 的远端只读观察。`
      }
    } else if (kind === 'resubmit') {
      resubmittedIds.value = new Set([...resubmittedIds.value, op.id])
      actionNotice.value = `已为目录 ${op.remote_path} 提交新一轮目录操作。`
      if (typeof res.batch_id === 'string') {
        createdTarget.value = {
          kind: 'batches',
          id: res.batch_id,
          label: `查看新批次 ${shortId(res.batch_id)}`,
        }
      }
    } else {
      actionNotice.value = `已请求取消目录 ${op.remote_path}。`
    }
    await load()
  } catch (failure) {
    actionFailed(failure)
  } finally {
    busy.value = false
  }
}

async function submitDirResolve(op: DirectoryOperation) {
  if (busy.value) return
  busy.value = true
  actionError.value = ''
  actionNotice.value = ''
  createdTarget.value = null
  const trimmedFsId = resolveRemoteFsId.value.trim()
  const body: Record<string, unknown> = {
    expected_version: op.version,
    conclusion: resolveConclusion.value,
    reason: resolveReason.value.trim(),
    evidence_refs: resolveEvidence.value
      .split('\n')
      .map(line => line.trim())
      .filter(Boolean),
  }
  if (resolveConclusion.value === 'succeeded' && trimmedFsId) {
    body.remote_fs_id = trimmedFsId
  }
  const sig = `dir:resolve:${op.id}:${JSON.stringify(body)}`
  try {
    await manage(
      `/directory-operations/${encodeURIComponent(op.id)}/resolve`,
      body,
      'POST',
      keyFor(sig),
      deployment,
    )
    actionKeys.delete(sig)
    resolvingDirId.value = null
    resolveReason.value = ''
    resolveEvidence.value = ''
    resolveRemoteFsId.value = ''
    actionNotice.value = `已记录目录 ${op.remote_path} 的人工核验结论。`
    await load()
  } catch (failure) {
    actionFailed(failure)
  } finally {
    busy.value = false
  }
}

async function resubmitTask(taskId: string) {
  if (busy.value) return
  busy.value = true
  actionError.value = ''
  actionNotice.value = ''
  createdTarget.value = null
  const sig = `task:resubmit:${taskId}`
  try {
    const res = await manage<{ batch_id?: string; tasks?: { task_id: string }[] }>(
      `/tasks/${encodeURIComponent(taskId)}/resubmit`,
      {},
      'POST',
      keyFor(sig),
      deployment,
    )
    actionKeys.delete(sig)
    resubmittedIds.value = new Set([...resubmittedIds.value, taskId])
    const newTaskId = res.tasks?.[0]?.task_id
    actionNotice.value = `已定向重提失败/已取消文件任务 ${shortId(taskId)}，不重传已成功文件。`
    if (res.batch_id) {
      createdTarget.value = {
        kind: 'batches',
        id: res.batch_id,
        label: `查看新批次 ${shortId(res.batch_id)}`,
      }
    } else if (newTaskId) {
      createdTarget.value = {
        kind: 'tasks',
        id: newTaskId,
        label: `查看新任务 ${shortId(newTaskId)}`,
      }
    }
    await load()
  } catch (failure) {
    actionFailed(failure)
  } finally {
    busy.value = false
  }
}

onMounted(() => void load())
onUnmounted(() => {
  alive = false
  pending?.abort()
  clearPoll()
})
</script>
<template>
  <RouterLink class="back" :to="backLocation">
    ← {{ embedPrefix === '/embed' ? '返回作品详情' : embedPrefix ? '返回作品列表' : '返回网盘上传' }}
  </RouterLink>
  <header class="page-head">
    <div>
      <h1>受理批次详情</h1>
      <p>{{ id }}</p>
    </div>
    <div class="row">
      <Status v-if="batch" :value="batch.status" />
      <ElButton v-if="hasActiveOwned" :disabled="busy" @click="cancelBatch">取消本批次</ElButton>
      <ElButton :disabled="busy" @click="load()">刷新</ElButton>
    </div>
  </header>

  <p v-if="loading" class="muted" role="status">正在读取批次详情…</p>
  <p v-if="error" class="notice error" role="alert">{{ error }}</p>
  <p v-if="actionError" class="notice error" role="alert">{{ actionError }}</p>
  <p v-if="actionNotice" class="notice" role="status">
    {{ actionNotice }}
    <RouterLink v-if="createdTarget" :to="detailPath(createdTarget.kind, createdTarget.id)">
      {{ createdTarget.label }}
    </RouterLink>
  </p>

  <template v-if="batch">
    <p v-for="account in batch.waiting_accounts" :key="account.id" class="notice" role="status">
      {{ account.display_name }} 有 {{ account.count }} 项等待账号恢复。{{ waitingReason(account) }}。
      <RouterLink :to="pageLocation('/accounts', { account: account.id })">查看账号</RouterLink>
    </p>
    <section class="panel">
      <h2>批次概览（不可变快照）</h2>
      <dl class="kv">
        <dt>所属作品</dt>
        <dd><RouterLink :to="detailPath('works', batch.work_id)">{{ batch.work_id }}</RouterLink></dd>
        <dt>批次类型</dt><dd>{{ batch.kind }}</dd>
        <dt>创建时间</dt><dd>{{ date(batch.created_at) }}</dd>
        <dt>成员统计</dt>
        <dd>
          {{ batch.tasks.length }} 个文件任务 · {{ batch.directory_operations.length }} 个目录操作
        </dd>
        <dt>状态汇总</dt>
        <dd>
          <span v-for="([st, count], idx) in countsEntries" :key="st">
            {{ idx > 0 ? ' · ' : '' }}{{ state(st) }} {{ count }}
          </span>
          <span v-if="!countsEntries.length" class="muted">—</span>
        </dd>
      </dl>
      <div class="row" role="group" aria-label="状态筛选" style="margin-top: 12px">
        <span class="muted">状态筛选：</span>
        <ElButton
          v-for="opt in filterOptions"
          :key="opt.key"
          size="small"
          :type="statusFilter === opt.key ? 'primary' : 'default'"
          :aria-pressed="statusFilter === opt.key"
          @click="setStatusFilter(opt.key)"
        >
          {{ opt.label }}（{{ opt.count }}）
        </ElButton>
      </div>
    </section>

    <section v-if="batch.directory_operations.length" class="panel">
      <h2>
        远端目录操作（{{
          statusFilter === 'all'
            ? batch.directory_operations.length
            : `${filteredDirs.length} / ${batch.directory_operations.length}`
        }}）
      </h2>
      <div v-if="filteredDirs.length" class="table-scroll">
        <table>
          <thead>
            <tr><th>目标网盘目录</th><th>归属</th><th>状态</th><th>来源 / fs_id</th><th>最新只读观察</th><th>操作</th></tr>
          </thead>
          <tbody>
            <template v-for="op in pagedDirs" :key="op.id">
              <tr>
                <td>
                  <code>{{ op.remote_path }}</code>
                  <small v-if="op.blocked_reason" class="cell-detail">阻塞原因：{{ op.blocked_reason }}</small>
                </td>
                <td>{{ op.ownership === 'referenced_terminal' ? '历史终态引用' : '本批拥有' }}</td>
                <td><Status :value="op.status" /></td>
                <td>
                  {{ dirResultSource(op.result_source) }}
                  <small v-if="op.remote_fs_id" class="cell-detail">fs_id {{ op.remote_fs_id }}</small>
                </td>
                <td>
                  <template v-if="op.last_observation">
                    <span>
                      {{ op.last_observation.exists ? (op.last_observation.is_dir ? '远端存在（目录）' : '远端为普通文件') : '远端未找到' }}
                    </span>
                    <small v-if="typeof op.last_observation.queried_at === 'number'" class="cell-detail">
                      {{ date(op.last_observation.queried_at) }}
                      <template v-if="op.last_observation.remote_fs_id"> · fs_id {{ op.last_observation.remote_fs_id }}</template>
                    </small>
                  </template>
                  <span v-else class="muted">—</span>
                </td>
                <td class="row">
                  <ElButton
                    v-if="op.status === 'SUCCEEDED' || op.status === 'UNCERTAIN'"
                    size="small"
                    :disabled="busy"
                    @click="dirAction(op, 'query')"
                  >
                    远端查询
                  </ElButton>
                  <template v-if="op.ownership === 'owned'">
                    <ElButton
                      v-if="op.status === 'UNCERTAIN'"
                      size="small"
                      type="primary"
                      :disabled="busy"
                      @click="openDirResolve(op)"
                    >
                      人工核验
                    </ElButton>
                    <ElButton
                      v-if="['FAILED', 'CANCELLED', 'EXPIRED', 'BLOCKED'].includes(op.status)"
                      size="small"
                      :disabled="busy || resubmittedIds.has(op.id)"
                      @click="dirAction(op, 'resubmit')"
                    >
                      {{ resubmittedIds.has(op.id) ? '已重提' : '重提目录' }}
                    </ElButton>
                    <ElButton
                      v-if="!TERMINAL_STATES.has(op.status)"
                      size="small"
                      :disabled="busy || op.cancel_requested_at != null"
                      @click="dirAction(op, 'cancel')"
                    >
                      {{ op.cancel_requested_at != null ? '取消中' : '取消' }}
                    </ElButton>
                  </template>
                </td>
              </tr>
              <tr v-if="resolvingDirId === op.id">
                <td colspan="6">
                  <form class="filters" @submit.prevent="submitDirResolve(op)">
                    <label class="field">
                      核验结论
                      <select v-model="resolveConclusion">
                        <option value="succeeded">已确认目录存在（succeeded）</option>
                        <option value="failed">确认失败（failed）</option>
                        <option value="uncertain">维持待核验（uncertain）</option>
                      </select>
                    </label>
                    <label v-if="resolveConclusion === 'succeeded'" class="field">
                      远端目录 ID（Google Drive 必填 folder_id）
                      <input
                        v-model="resolveRemoteFsId"
                        placeholder="如 Google Drive 文件夹 ID（百度网盘可留空）"
                      />
                    </label>
                    <label class="field">核验说明<input v-model="resolveReason" required /></label>
                    <label class="field">
                      核验依据（每行一条）
                      <textarea
                        v-model="resolveEvidence"
                        rows="2"
                        :required="resolveConclusion !== 'uncertain'"
                      />
                    </label>
                    <div class="row">
                      <ElButton native-type="submit" type="primary" size="small" :loading="busy">提交核验</ElButton>
                      <ElButton size="small" @click="resolvingDirId = null">关闭</ElButton>
                    </div>
                  </form>
                </td>
              </tr>
            </template>
          </tbody>
        </table>
      </div>
      <div v-else class="empty">当前筛选条件下无匹配的目录操作</div>
      <Pager
        v-model:page="dirPage"
        :total="filteredDirs.length"
        :page-size="PAGE_SIZE"
        label="批次目录分页"
      />
    </section>

    <section class="panel">
      <h2>
        文件上传任务（{{
          statusFilter === 'all'
            ? batch.tasks.length
            : `${filteredTasks.length} / ${batch.tasks.length}`
        }}）
      </h2>
      <div v-if="filteredTasks.length" class="table-scroll">
        <table>
          <thead><tr><th>目标网盘文件</th><th>归属</th><th>状态</th><th>创建时间</th><th>操作</th></tr></thead>
          <tbody>
            <tr v-for="task in pagedTasks" :key="task.id">
              <td>
                <RouterLink :to="detailPath('tasks', task.id)">
                  {{ task.remote_path || task.title || shortId(task.id) }}
                </RouterLink>
                <small v-if="task.blocked_reason" class="cell-detail">
                  阻塞原因：{{ task.blocked_reason }}
                </small>
              </td>
              <td>{{ task.ownership === 'referenced_terminal' ? '历史终态引用' : '本批拥有' }}</td>
              <td><Status :value="task.status" /></td>
              <td>{{ date(task.created_at) }}</td>
              <td>
                <ElButton
                  v-if="task.ownership === 'owned' && ['FAILED', 'CANCELLED', 'EXPIRED', 'BLOCKED'].includes(task.status)"
                  size="small"
                  :disabled="busy || resubmittedIds.has(task.id)"
                  @click="resubmitTask(task.id)"
                >
                  {{ resubmittedIds.has(task.id) ? '已重提' : '定向重提' }}
                </ElButton>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-else-if="!batch.tasks.length" class="empty">本批次仅包含目录操作，无文件上传任务</div>
      <div v-else class="empty">当前筛选条件下无匹配的文件任务</div>
      <Pager
        v-model:page="taskPage"
        :total="filteredTasks.length"
        :page-size="PAGE_SIZE"
        label="批次文件分页"
      />
    </section>
  </template>
</template>
