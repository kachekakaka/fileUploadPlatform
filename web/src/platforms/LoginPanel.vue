<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { boundResource, get, manage } from '../api/client'
import type { Login } from '../api/types'
import { notify } from '../embed/protocol'
import { date, message, shortId } from '../shared/display'

type LoginPlatform = 'bilibili' | 'baidu'

interface LoginPlatformConfig {
  heading: string
  hint?: string
  startNewLabel: string
  startAccountLabel: string
  qrAlt: string
  phases: Record<string, string>
  formatError: (err: NonNullable<Login['error']>) => string
}

const PLATFORM_CONFIG: Record<LoginPlatform, LoginPlatformConfig> = {
  bilibili: {
    heading: 'Bilibili 扫码',
    startNewLabel: '开始扫码',
    startAccountLabel: '为选中账号开始扫码',
    qrAlt: 'Bilibili 扫码登录二维码',
    phases: {
      queued: '等待启动',
      waiting_for_executions: '等待正在执行的任务',
      starting: '启动扫码',
      waiting_confirmation: '请扫码并确认',
      verifying_identity: '正在核对账号',
      waiting_for_account: '等待账号可用',
      finalizing: '保存登录结果',
      cancelling: '取消中',
      recovering: '可恢复的扫码操作',
      succeeded: '登录完成',
      failed: '登录失败',
      cancelled: '已取消',
      expired: '二维码已过期',
    },
    formatError: err => err.message,
  },
  baidu: {
    heading: '百度网盘扫码登录',
    hint: '凭据仅保留在本机私有引擎目录，前端不会展示 Cookie。重新登录已有账号时会强制核对同一 UID。',
    startNewLabel: '开始百度扫码',
    startAccountLabel: '为选中百度账号重新扫码',
    qrAlt: '百度网盘扫码登录二维码',
    phases: {
      queued: '等待启动',
      waiting_for_executions: '等待正在执行的任务与目录操作退出',
      starting: '正在获取百度二维码',
      waiting_confirmation: '请使用百度网盘 App 扫码并确认',
      verifying_identity: '正在核验百度账号 UID',
      waiting_for_account: '等待原账号安全空闲',
      finalizing: '正在保存版本化凭据',
      cancelling: '取消中',
      recovering: '可恢复的扫码操作',
      succeeded: '百度网盘登录完成',
      failed: '登录失败',
      cancelled: '已取消',
      expired: '二维码已过期',
    },
    formatError: err =>
      err.code === 'UID_MISMATCH' ? '扫码账号 UID 与原绑定账号不一致，已拒绝替换凭据。' : err.message,
  },
}

const props = defineProps<{
  platform: LoginPlatform
  accountId: string | null
  available: boolean
  open: boolean
  initialSessions?: Login[]
  initialError?: string
}>()
const emit = defineEmits<{ changed: [] }>()

const config = computed(() => PLATFORM_CONFIG[props.platform])
const sessions = ref<Login[]>([])
const error = ref('')
const busy = ref(false)
let stopped = false
let pollTimer: ReturnType<typeof setTimeout> | undefined
const keys = new Map<string, string>()

function belongsToPlatform(item: Login) {
  return (item.platform ?? 'bilibili') === props.platform
}

function clearPoll() {
  if (pollTimer !== undefined) {
    clearTimeout(pollTimer)
    pollTimer = undefined
  }
}

function schedulePoll() {
  if (stopped) return
  const hasPending = sessions.value.some(value => !value.outcome)
  if (!hasPending) {
    clearPoll()
    return
  }
  if (pollTimer === undefined) {
    pollTimer = setTimeout(() => void poll(), 2000)
  }
}

function merge(value: Login) {
  if (!belongsToPlatform(value)) return
  const previous = sessions.value.find(item => item.session_id === value.session_id)
  if (previous && previous.revision > value.revision) return
  sessions.value = previous
    ? sessions.value.map(item => (item.session_id === value.session_id ? value : item))
    : [value, ...sessions.value]
  if (!previous?.outcome && value.outcome === 'succeeded') {
    emit('changed')
    const account = value.account_summary
    if (account) notify('account-updated', account.id, account.availability)
  }
  schedulePoll()
}

async function poll() {
  pollTimer = undefined
  try {
    if (!busy.value) {
      const pending = sessions.value.filter(value => !value.outcome)
      if (pending.length) {
        await Promise.all(
          pending.map(async value => merge(await get<Login>('/account-login-sessions/' + value.session_id))),
        )
      }
    }
  } catch (failure) {
    error.value = message(failure)
  } finally {
    schedulePoll()
  }
}

async function action(kind: 'start' | 'resume' | 'cancel', login?: Login) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  const account = login?.account_id ?? (login ? null : props.accountId)
  const path =
    kind === 'start' ? '/account-login-sessions' : `/account-login-sessions/${login?.session_id}/${kind}`
  const operation = kind + ':' + (kind === 'start' ? account : login?.session_id)
  const key = keys.get(operation) ?? crypto.randomUUID()
  keys.set(operation, key)
  try {
    merge(
      await manage<Login>(
        path,
        kind === 'start' ? { platform: props.platform, account_id: account } : {},
        'POST',
        key,
      ),
    )
    keys.delete(operation)
  } catch (failure) {
    error.value = message(failure)
  } finally {
    busy.value = false
    schedulePoll()
  }
}

watch(
  () => props.initialSessions,
  list => {
    if (!list?.length) return
    for (const value of [...list].reverse()) merge(value)
  },
  { immediate: true },
)

watch(
  () => props.initialError,
  value => {
    if (value && !error.value) error.value = value
  },
  { immediate: true },
)

onUnmounted(() => {
  stopped = true
  clearPoll()
})
</script>
<template>
  <section v-if="open || sessions.length || error" class="panel">
    <div class="row"><h2>{{ config.heading }}</h2></div>
    <p v-if="config.hint" class="muted">{{ config.hint }}</p>
    <p v-if="error" class="notice error" role="alert">{{ error }}</p>
    <ElButton v-if="open" type="primary" :disabled="!available || busy" @click="action('start')">
      {{ accountId ? config.startAccountLabel : config.startNewLabel }}
    </ElButton>
    <article v-for="login in sessions" :key="login.session_id">
      <p>
        <strong>{{ config.phases[login.outcome ?? login.phase] ?? login.phase }}</strong>
        <span class="muted"> · {{ shortId(login.session_id) }}</span>
      </p>
      <template v-if="login.challenge">
        <img class="qr" :src="boundResource(login.challenge.image_path)" :alt="config.qrAlt" />
        <p class="muted">本机确认时限 {{ date(Date.parse(login.challenge.deadline_at) / 1000) }}</p>
      </template>
      <p v-if="login.error" class="notice error" role="alert">{{ config.formatError(login.error) }}</p>
      <div class="row">
        <ElButton v-if="login.can_cancel" :disabled="busy" @click="action('cancel', login)">取消扫码</ElButton>
        <ElButton v-if="login.can_resume" :disabled="busy" @click="action('resume', login)">恢复扫码</ElButton>
        <ElButton v-if="login.can_retry" :disabled="busy || !available" @click="action('start', login)">重新扫码</ElButton>
      </div>
    </article>
  </section>
</template>
