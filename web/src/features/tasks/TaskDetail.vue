<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import { eventStream, get, manage } from '../../api/client'
import type { Page, Task, TaskEvent, TaskEventPage } from '../../api/types'
import { detailPath, pageLocation } from '../../app/paths'
import { notify } from '../../embed/protocol'
import { platformName, registry } from '../../platforms/registry'
import { collectionState, date, message, shortId, state } from '../../shared/display'
import Status from '../../shared/Status.vue'
import ManifestView from '../works/ManifestView.vue'

const route = useRoute()
const id = String(route.params.id)
const path = '/tasks/' + id
const TERMINAL_TASK_STATES = new Set(['SUCCEEDED', 'FAILED', 'CANCELLED', 'EXPIRED', 'BLOCKED', 'UNCERTAIN'])
const AUTO_ADVANCING_COLLECTION_STATES = new Set(['pending', 'uncertain'])
const PROGRESS_EVENTS = new Set(['engine.progress', 'host.progress'])
const EVENT_WINDOW_SIZE = 200
const MAX_EVENT_WINDOW = 1000
const task = ref<Task>()
const error = ref('')
const actionError = ref('')
const operation = ref('')
const busy = ref(false)
const loading = ref(true)
const newTask = ref<string>()
const conclusion = ref('uncertain')
const rationale = ref('')
const evidence = ref('')
const candidateAid = ref<number>()
const confirmable = computed(() => task.value?.available_actions?.['collection/retry']?.confirmation_sequence)
const records = ref<Record<string, unknown>[][]>([[], [], []])
const events = ref<TaskEvent[]>([])
const hasEarlierEvents = ref(false)
const loadingEarlier = ref(false)
const eventWindowReached = computed(() => hasEarlierEvents.value && events.value.length >= MAX_EVENT_WINDOW)
const canLoadEarlier = computed(() => hasEarlierEvents.value && events.value.length < MAX_EVENT_WINDOW)
const disconnected = ref(false)
const categories = [{ path: 'attempts', label: '执行尝试' }, { path: 'queries', label: '远端查询' },
  { path: 'resolutions', label: '人工核验' }]
const operations: Record<string, string> = { cancel: '取消任务', resubmit: '重新提交', query: '远端查询', resolve: '人工核验' }
const resultComponent = computed(() => task.value && registry[task.value.snapshot.target.platform]?.result)
const needsBilibiliVerification = computed(() => {
  const detail = task.value
  if (detail?.status !== 'UNCERTAIN' || detail.snapshot.target.platform !== 'bilibili') return false
  const attempt = detail.attempt
  const history = attempt?.result?.history ?? Object.values(attempt?.execution?.observed_events ?? {})
  return history.some(event => event.phase === 'submit_response' && event.details?.code === 601)
})
type RefreshScope = {
  events: boolean
  attempts: boolean
  queries: boolean
  resolutions: boolean
}
const FULL_SCOPE: RefreshScope = { events: true, attempts: true, queries: true, resolutions: true }
let stream: EventSource | undefined
let refreshTimer: ReturnType<typeof setTimeout> | undefined
let pendingRefresh: RefreshScope | undefined
let after = 0
let earliestSequence: number | null = null
let windowCap = EVENT_WINDOW_SIZE
let initializedEvents = false
let alive = true
let detailIssued = 0
const categoryIssued = [0, 0, 0]
let intent: { signature: string; key: string } | undefined

function needsStream(detail?: Task) {
  if (!detail) return false
  if (!TERMINAL_TASK_STATES.has(detail.status)) return true
  // 仅当任务已成功且 B 站归集待办仍处于后台自动推进态（pending / uncertain）时继续维持 SSE；
  // 失败/取消/过期/阻塞/待核验任务的 awaiting_upload 不会自动推进，不维持空转连接。
  return (
    detail.status === 'SUCCEEDED' &&
    !!detail.collection &&
    AUTO_ADVANCING_COLLECTION_STATES.has(detail.collection.state)
  )
}

function closeStream() {
  if (stream) {
    stream.close()
    stream = undefined
  }
  disconnected.value = false
}

function cancelScheduledRefresh() {
  if (refreshTimer) {
    clearTimeout(refreshTimer)
    refreshTimer = undefined
  }
  pendingRefresh = undefined
}

function sortDedupe(base: TaskEvent[], incoming: TaskEvent[]) {
  const known = new Map(base.map(event => [event.sequence, event]))
  for (const event of incoming) known.set(event.sequence, event)
  return [...known.values()].sort((a, b) => a.sequence - b.sequence)
}

function applyTrim(sorted: TaskEvent[], cap: number) {
  if (sorted.length > cap) {
    const trimmed = sorted.slice(sorted.length - cap)
    events.value = trimmed
    hasEarlierEvents.value = true
    earliestSequence = trimmed[0]?.sequence ?? earliestSequence
    return
  }
  events.value = sorted
  if (sorted.length) {
    earliestSequence = sorted[0].sequence
  }
}

function mergeLive(incoming: TaskEvent[]) {
  if (!incoming.length) return
  const sorted = sortDedupe(events.value, incoming)
  // 正在向前翻页时不从旧端裁剪，避免与在途 before_sequence 回包拼接产生缺口
  if (loadingEarlier.value) {
    events.value = sorted
    return
  }
  applyTrim(sorted, windowCap)
}

async function loadLatestEvents() {
  const value = await get<TaskEventPage>(`${path}/events?limit=${EVENT_WINDOW_SIZE}`)
  if (!alive) return
  events.value = value.items
  hasEarlierEvents.value = value.has_more
  earliestSequence = value.earliest_sequence ?? (value.items[0]?.sequence ?? null)
  windowCap = EVENT_WINDOW_SIZE
  after = Math.max(after, value.next_sequence)
  initializedEvents = true
}

async function loadEarlier() {
  if (loadingEarlier.value || !canLoadEarlier.value || earliestSequence === null) return
  const remaining = MAX_EVENT_WINDOW - events.value.length
  if (remaining <= 0) return
  const requestLimit = Math.min(EVENT_WINDOW_SIZE, remaining)
  loadingEarlier.value = true
  try {
    const value = await get<TaskEventPage>(
      `${path}/events?before_sequence=${earliestSequence}&limit=${requestLimit}`,
    )
    if (!alive) return
    let trimmed = false
    if (value.items.length) {
      const sorted = sortDedupe(events.value, value.items)
      windowCap = Math.min(MAX_EVENT_WINDOW, Math.max(windowCap, sorted.length))
      trimmed = sorted.length > MAX_EVENT_WINDOW
      applyTrim(sorted, MAX_EVENT_WINDOW)
      after = Math.max(after, value.next_sequence)
    }
    hasEarlierEvents.value = trimmed || (value.has_more && value.items.length > 0)
  } catch (failure) {
    if (alive) error.value = message(failure)
  } finally {
    if (alive) loadingEarlier.value = false
  }
}

async function catchUp() {
  if (!initializedEvents) {
    await loadLatestEvents()
    return
  }
  const value = await get<TaskEventPage>(
    `${path}/events?limit=${EVENT_WINDOW_SIZE}&after_sequence=${after}`,
  )
  if (!alive) return
  if (value.has_more) {
    await loadLatestEvents()
    return
  }
  mergeLive(value.items)
  after = Math.max(after, value.next_sequence)
}

function scopeForEvent(eventType: string): RefreshScope | null {
  if (PROGRESS_EVENTS.has(eventType)) return null
  return {
    events: false,
    attempts:
      eventType.startsWith('attempt.') ||
      eventType.startsWith('recovery.') ||
      eventType.startsWith('host.') ||
      eventType.startsWith('engine.') ||
      (eventType.startsWith('task.') &&
        eventType !== 'task.remote_queried' &&
        eventType !== 'task.resolved'),
    queries: eventType === 'task.remote_queried',
    resolutions: eventType === 'task.resolved',
  }
}

function refresh(scope: Partial<RefreshScope> = {}) {
  pendingRefresh = {
    events: (pendingRefresh?.events ?? false) || !!scope.events,
    attempts: (pendingRefresh?.attempts ?? false) || !!scope.attempts,
    queries: (pendingRefresh?.queries ?? false) || !!scope.queries,
    resolutions: (pendingRefresh?.resolutions ?? false) || !!scope.resolutions,
  }
  if (refreshTimer) clearTimeout(refreshTimer)
  refreshTimer = setTimeout(() => {
    const nextScope = pendingRefresh ?? FULL_SCOPE
    pendingRefresh = undefined
    refreshTimer = undefined
    void load(nextScope.events, nextScope)
  }, 300)
}

function watchStream() {
  if (!alive || stream) return
  stream = eventStream(id, after)
  stream.addEventListener('task', event => {
    const item = JSON.parse((event as MessageEvent).data) as TaskEvent
    mergeLive([item])
    after = Math.max(after, item.sequence)
    const scope = scopeForEvent(item.type)
    if (scope) refresh(scope)
  })
  stream.onopen = () => { disconnected.value = false }
  stream.onerror = () => {
    if (!alive || !needsStream(task.value)) {
      closeStream()
      return
    }
    disconnected.value = true
    refresh(FULL_SCOPE)
  }
}

function syncStream(detail?: Task) {
  if (needsStream(detail)) watchStream()
  else closeStream()
}

async function load(withEvents = false, scope?: Partial<RefreshScope>) {
  const isFullReload = !scope
  if (isFullReload) cancelScheduledRefresh()
  const detailSeq = ++detailIssued
  const wanted = [
    scope?.attempts ?? true,
    scope?.queries ?? true,
    scope?.resolutions ?? true,
  ]
  const catSeqs = wanted.map((flag, idx) => (flag ? ++categoryIssued[idx] : 0))
  try {
    if (withEvents) await catchUp()
    const detailPromise = get<Task>(path)
    const categoryPromises = categories.map((item, idx) =>
      wanted[idx]
        ? get<Page<Record<string, unknown>>>(path + '/' + item.path).then(page => page.items)
        : Promise.resolve(null),
    )
    const [detail, ...pages] = await Promise.all([detailPromise, ...categoryPromises])
    if (!alive) return
    pages.forEach((items, idx) => {
      if (items !== null && catSeqs[idx] === categoryIssued[idx]) {
        const next = records.value.slice()
        next[idx] = items
        records.value = next
      }
    })
    if (detailSeq !== detailIssued) return
    const before = task.value?.status
    task.value = detail
    error.value = ''
    if (before && before !== detail.status) notify('task-updated', id, detail.status)
    syncStream(detail)
  } catch (failure) { if (alive && detailSeq === detailIssued) error.value = message(failure) }
  finally { if (alive && detailSeq === detailIssued) loading.value = false }
}
async function execute() {
  if (!task.value || !operation.value || busy.value) return
  cancelScheduledRefresh()
  const name = operation.value
  const body = name === 'resolve' ? {
    expected_task_version: task.value.version,
    conclusion: conclusion.value, reason: rationale.value.trim(),
    evidence_refs: evidence.value.split('\n').map(line => line.trim()).filter(Boolean),
  } : name === 'collection/verify' ? { aid: candidateAid.value }
    : name === 'collection/confirm-absent' ? { confirmed_absent_at_sequence: confirmable.value } : {}
  const endpoint = name === 'collection/confirm-absent' ? 'collection/retry' : name
  const signature = name + JSON.stringify(body)
  if (intent?.signature !== signature) intent = { signature, key: crypto.randomUUID() }
  busy.value = true
  actionError.value = ''
  try {
    const value = await manage<{ tasks?: { task_id: string }[] }>(path + '/' + endpoint, body, 'POST', intent.key)
    newTask.value = value.tasks?.[0]?.task_id
    intent = undefined
    operation.value = ''
    await load(true)
  } catch (failure) {
    actionError.value = message(failure)
    await load(true)
  } finally { busy.value = false }
}
onMounted(() => load(true))
onUnmounted(() => {
  alive = false
  closeStream()
  cancelScheduledRefresh()
})
</script>
<template>
  <RouterLink class="back" :to="pageLocation('/tasks')">← 任务</RouterLink>
  <header class="page-head"><div><h1>{{ task?.snapshot.remote_path || task?.snapshot.metadata?.title || '任务详情' }}</h1><p>{{ id }}</p></div>
    <span v-if="task?.collection && task.status === 'SUCCEEDED'">已投稿，{{ collectionState(task.collection.state) }}</span>
    <Status v-else-if="task" :value="task.status" />
  </header>
  <p v-if="loading" class="muted" role="status">正在读取任务…</p>
  <p v-if="error" class="notice error" role="alert">{{ error }} <ElButton @click="load(true)">重试</ElButton></p>
  <p v-if="disconnected" class="notice" role="status">实时连接已断开，正在通过接口回查并重连</p>
  <template v-if="task">
    <section v-if="task.collection" class="panel"><h2>合集归属</h2>
      <p>{{ task.collection.name }} <span v-if="task.collection.season_id">（编号 {{ task.collection.season_id }}）</span></p>
      <p v-if="task.collection.bvid || task.collection.aid">稿件 {{ task.collection.bvid || task.collection.aid }}</p>
      <p v-if="task.collection.notice">{{ task.collection.notice }}</p><p v-if="task.collection.error">{{ task.collection.error }}</p>
      <form v-if="task.collection.state === 'needs_id'" @submit.prevent="operation = 'collection/verify'; execute()">
        <label>原稿件 AID <input v-model.number="candidateAid" type="number" min="1" required /></label>
        <ElButton native-type="submit" :disabled="busy">核对稿件编号</ElButton>
      </form>
      <ElButton v-if="task.available_actions?.['collection/retry']?.allowed" :disabled="busy"
        @click="operation = 'collection/retry'; execute()">重试加入合集</ElButton>
      <template v-if="confirmable">
        <p>普通重试会查回原稿件。若已用投稿账号在创作中心核实稿件 {{ task.collection.aid }} 确实未加入合集 {{ task.collection.season_id }}，可补办一次。</p>
        <ElButton :disabled="busy" @click="operation = 'collection/confirm-absent'; execute()">我已核实未加入，补办原稿件</ElButton>
      </template>
    </section>
    <p v-if="needsBilibiliVerification" class="notice">B 站尚未确认收稿，可能需要本人验证。请先查回原任务，避免重复投稿。</p>
    <p v-else-if="task.status === 'UNCERTAIN'" class="notice">远端结果待核验。请检查原稿件并记录核验依据。</p>
    <section class="panel">
      <h2>任务操作</h2>
      <div class="row">
        <ElButton v-for="(label, name) in operations" :key="name" :disabled="busy || !task.available_actions?.[name]?.allowed"
          :title="task.available_actions?.[name]?.reason || undefined" @click="operation = name">{{ label }}</ElButton>
      </div>
      <form v-if="operation && !operation.startsWith('collection/')" @submit.prevent="execute">
        <p>确认{{ operations[operation] }}？</p>
        <div v-if="operation === 'resolve'" class="filters">
          <label class="field">结论<select v-model="conclusion"><option value="uncertain">仍待核验</option>
            <option value="succeeded">已成功</option><option value="failed">失败</option></select></label>
          <label class="field">核验说明<textarea v-model="rationale" required /></label>
          <label class="field">核验依据（每行一条）<textarea v-model="evidence" :placeholder="task.evidence_ref" /></label>
        </div>
        <div class="row"><ElButton native-type="submit" type="primary" :loading="busy">确认</ElButton>
          <ElButton :disabled="busy" @click="operation = ''">返回</ElButton></div>
      </form>
      <p v-if="actionError" role="alert" class="notice error">{{ actionError }}</p>
      <p v-if="newTask" class="notice">已提交新一轮任务 <RouterLink :to="detailPath('tasks', newTask)">{{ shortId(newTask) }}</RouterLink></p>
    </section>
    <section class="panel"><h2>任务快照</h2>
      <dl class="kv">
        <dt>作品</dt><dd><RouterLink :to="detailPath('works', task.work_id)">{{ task.work_id }}</RouterLink></dd>
        <dt>投稿/上传目标</dt><dd>{{ platformName(task.snapshot.target.platform) }} · {{ task.snapshot.target.account }}</dd>
        <template v-if="task.snapshot.remote_path"><dt>远端目标路径</dt><dd><code>{{ task.snapshot.remote_path }}</code></dd></template>
        <template v-if="task.snapshot.blocked_reason"><dt>阻塞原因</dt><dd>{{ task.snapshot.blocked_reason }}</dd></template>
        <dt>配置版本</dt><dd>{{ task.snapshot.config_version || '—' }}</dd>
        <dt>素材根目录</dt><dd>{{ task.snapshot.directory }}</dd>
        <dt>创建时间</dt><dd>{{ date(task.created_at) }}</dd>
        <dt>计划时间</dt><dd>{{ date(task.scheduled_at) }}</dd>
        <dt>提交轮次</dt><dd>{{ task.submission_round }}</dd>
      </dl>
      <template v-if="task.snapshot.parts?.length">
        <h3 style="margin-top: 18px">视频顺序</h3>
        <ol><li v-for="part in task.snapshot.parts" :key="part.video_id">{{ part.title }}</li></ol>
      </template>
      <details><summary>素材及投稿选项</summary><pre>{{ JSON.stringify({
        assets: task.snapshot.assets, options: task.snapshot.target.options,
      }, null, 2) }}</pre></details>
      <details v-if="task.snapshot.manifest"><summary>任务使用的配置</summary><ManifestView :manifest="task.snapshot.manifest" /></details>
    </section>
    <section class="panel"><h2>事件时间线</h2>
      <div v-if="canLoadEarlier" class="row" style="margin-bottom: 10px">
        <ElButton size="small" :loading="loadingEarlier" @click="loadEarlier">加载更早事件</ElButton>
      </div>
      <p v-else-if="eventWindowReached" class="muted" style="margin-bottom: 10px">
        已达页面展示上限（{{ MAX_EVENT_WINDOW }} 条），更早记录可通过 CLI 使用 <code>--before-sequence</code> 查阅。
      </p>
      <ol v-if="events.length" class="timeline"><li v-for="event in events" :key="event.sequence">
        <details><summary>{{ date(event.created_at) }} · {{ event.type.startsWith('task.') ?
          state(event.type.slice(5).toUpperCase()) : event.type }}</summary><pre>{{ JSON.stringify(event.payload, null, 2) }}</pre></details>
      </li></ol><div v-else class="empty">暂无事件</div>
    </section>
    <section class="panel"><h2>执行和回执</h2>
      <component :is="resultComponent" v-if="resultComponent && task.receipt" :receipt="task.receipt" />
      <details v-else-if="task.receipt"><summary>投稿回执</summary><pre>{{ JSON.stringify(task.receipt, null, 2) }}</pre></details>
      <p v-else class="muted">暂无投稿回执</p>
      <details v-for="(category, index) in categories" :key="category.path">
        <summary>{{ category.label }}（{{ records[index]?.length || 0 }}）</summary>
        <pre v-if="records[index]?.length">{{ JSON.stringify(records[index], null, 2) }}</pre>
        <p v-else class="muted">暂无记录</p>
      </details>
    </section>
  </template>
</template>
