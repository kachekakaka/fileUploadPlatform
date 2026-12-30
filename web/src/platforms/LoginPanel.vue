<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { boundResource, get, manage } from '../api/client'
import type { Login } from '../api/types'
import { notify } from '../embed/protocol'
import { date, message, shortId } from '../shared/display'

type LoginPlatform = 'bilibili' | 'baidu' | 'gdrive'

interface LoginPlatformConfig {
  heading: string
  hint?: string
  startNewLabel: string
  startAccountLabel: string
  cancelLabel: string
  resumeLabel: string
  retryLabel: string
  qrAlt: string
  phases: Record<string, string>
  formatError: (err: NonNullable<Login['error']>) => string
}

const PLATFORM_CONFIG: Record<LoginPlatform, LoginPlatformConfig> = {
  bilibili: {
    heading: 'Bilibili 扫码',
    startNewLabel: '开始扫码',
    startAccountLabel: '为选中账号开始扫码',
    cancelLabel: '取消扫码',
    resumeLabel: '恢复扫码',
    retryLabel: '重新扫码',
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
    cancelLabel: '取消扫码',
    resumeLabel: '恢复扫码',
    retryLabel: '重新扫码',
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
  gdrive: {
    heading: 'Google Drive 浏览器授权登录',
    hint: '点击打开系统浏览器完成一次 Google 官方授权（PKCE S256），长期凭据仅保留在本机私有引擎目录，后续自动静默续期。重新授权已有账号时会强制核对同一账号 ID。',
    startNewLabel: '开始 Google 授权',
    startAccountLabel: '为选中 Google 账号重新授权',
    cancelLabel: '取消授权',
    resumeLabel: '恢复授权',
    retryLabel: '重新授权',
    qrAlt: 'Google Drive 授权',
    phases: {
      queued: '等待启动',
      waiting_for_executions: '等待正在执行的任务与目录操作退出',
      starting: '正在准备本机回环授权地址',
      waiting_confirmation: '请在浏览器打开 Google 授权页并完成确认',
      verifying_identity: '正在交换令牌并核验 Google 账号 ID',
      waiting_for_account: '等待原账号安全空闲',
      finalizing: '正在保存版本化凭据',
      cancelling: '取消中',
      recovering: '可恢复的授权操作',
      succeeded: 'Google Drive 授权完成',
      failed: '授权失败',
      cancelled: '已取消',
      expired: '本机授权等待超时',
    },
    formatError: err => {
      if (err.code === 'UID_MISMATCH') {
        return '浏览器登录的 Google 账号与原绑定账号不一致，已拒绝替换原凭据。'
      }
      if (err.code === 'OAUTH_CLIENT_NOT_CONFIGURED' || err.code === 'OAUTH_CLIENT_INVALID') {
        return '本地 Google OAuth 桌面客户端配置缺失或无效，请核对私有配置文件中的 oauth_client_file。'
      }
      return err.message
    },
  },
}

const props = defineProps<{
  platform: LoginPlatform
  accountId: string | null
  available: boolean
  open: boolean
  initialSessions?: Login[]
  initialError?: string
  allowLoopbackOauth?: boolean
}>()
const emit = defineEmits<{ changed: [] }>()

const config = computed(() => PLATFORM_CONFIG[props.platform])
const sessions = ref<Login[]>([])
const error = ref('')
const copyNotice = ref('')
const busy = ref(false)

function isSafeGoogleOAuthUrl(raw: string | null | undefined): raw is string {
  if (!raw || /[\s\x00-\x1f\x7f]/.test(raw)) return false
  try {
    const u = new URL(raw)
    if (u.username || u.password || u.hash || u.search.length <= 1) return false
    if (u.protocol === 'https:' && u.host === 'accounts.google.com' && u.pathname.startsWith('/o/oauth2/')) {
      return true
    }
    if (
      props.allowLoopbackOauth &&
      u.protocol === 'http:' &&
      u.hostname === '127.0.0.1' &&
      u.port !== '' &&
      u.pathname === '/o/oauth2/v2/auth'
    ) {
      return true
    }
    return false
  } catch {
    return false
  }
}

function openOAuthBrowser(raw: string | null | undefined) {
  if (!isSafeGoogleOAuthUrl(raw)) {
    error.value = '授权链接未通过安全域名核验，已拦截打开。'
    return
  }
  copyNotice.value = ''
  window.open(raw, '_blank', 'noopener,noreferrer')
}

async function copyOAuthUrl(raw: string | null | undefined) {
  if (!isSafeGoogleOAuthUrl(raw)) {
    error.value = '授权链接未通过安全域名核验，已拒绝复制。'
    return
  }
  try {
    await navigator.clipboard.writeText(raw)
    copyNotice.value = '已复制 Google 授权链接，可粘贴到系统浏览器打开。'
  } catch {
    copyNotice.value = '当前环境不支持自动写入剪贴板，请直接手动选中下方链接复制。'
  }
}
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
        <template v-if="login.challenge.kind === 'oauth_url' && isSafeGoogleOAuthUrl(login.challenge.auth_url)">
          <div class="row" style="margin: 8px 0">
            <ElButton type="primary" @click="openOAuthBrowser(login.challenge.auth_url)">
              在浏览器中打开 Google 授权页
            </ElButton>
            <ElButton @click="copyOAuthUrl(login.challenge.auth_url)">复制授权链接</ElButton>
          </div>
          <input
            :value="login.challenge.auth_url"
            readonly
            aria-label="Google OAuth 授权链接"
            style="width: 100%; font-family: monospace; font-size: 12px; margin-bottom: 6px"
            @focus="($event.target as HTMLInputElement).select()"
          />
          <p v-if="copyNotice" class="muted" role="status">{{ copyNotice }}</p>
        </template>
        <img
          v-else-if="login.challenge.image_path"
          class="qr"
          :src="boundResource(login.challenge.image_path)"
          :alt="config.qrAlt"
        />
        <p class="muted">本机确认时限 {{ date(Date.parse(login.challenge.deadline_at) / 1000) }}</p>
      </template>
      <p v-if="login.error" class="notice error" role="alert">{{ config.formatError(login.error) }}</p>
      <div class="row">
        <ElButton v-if="login.can_cancel" :disabled="busy" @click="action('cancel', login)">{{ config.cancelLabel }}</ElButton>
        <ElButton v-if="login.can_resume" :disabled="busy" @click="action('resume', login)">{{ config.resumeLabel }}</ElButton>
        <ElButton v-if="login.can_retry" :disabled="busy || !available" @click="action('start', login)">{{ config.retryLabel }}</ElButton>
      </div>
    </article>
  </section>
</template>
