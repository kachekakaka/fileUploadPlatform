<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import { boundResource, get, manage } from '../../api/client'
import type { Login, Page } from '../../api/types'
import { notify } from '../../embed/protocol'
import { date, message, shortId } from '../../shared/display'

const props = defineProps<{ accountId: string | null; available: boolean; open: boolean }>()
const emit = defineEmits<{ changed: [] }>()
const sessions = ref<Login[]>([])
const error = ref('')
const busy = ref(false)
let stopped = false
let pollTimer: ReturnType<typeof setTimeout>
const keys = new Map<string, string>()
const phases: Record<string, string> = {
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
}

function merge(value: Login) {
  if (value.platform && value.platform !== 'baidu') return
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
}

async function poll() {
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
    if (!stopped) pollTimer = setTimeout(poll, 2000)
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
        kind === 'start' ? { platform: 'baidu', account_id: account } : {},
        'POST',
        key,
      ),
    )
    keys.delete(operation)
  } catch (failure) {
    error.value = message(failure)
  } finally {
    busy.value = false
  }
}

onMounted(async () => {
  try {
    for (const value of (await get<Page<Login>>('/account-login-sessions?active=true')).items
      .filter(item => item.platform === 'baidu')
      .reverse()) {
      merge(value)
    }
  } catch (failure) {
    error.value = message(failure)
  } finally {
    if (!stopped) void poll()
  }
})
onUnmounted(() => {
  stopped = true
  clearTimeout(pollTimer)
})
</script>
<template>
  <section v-if="open || sessions.length || error" class="panel">
    <div class="row"><h2>百度网盘扫码登录</h2></div>
    <p class="muted">凭据仅保留在本机私有引擎目录，前端不会展示 Cookie。重新登录已有账号时会强制核对同一 UID。</p>
    <p v-if="error" class="notice error" role="alert">{{ error }}</p>
    <ElButton v-if="open" type="primary" :disabled="!available || busy" @click="action('start')">
      {{ accountId ? '为选中百度账号重新扫码' : '开始百度扫码' }}
    </ElButton>
    <article v-for="login in sessions" :key="login.session_id">
      <p>
        <strong>{{ phases[login.outcome ?? login.phase] ?? login.phase }}</strong>
        <span class="muted"> · {{ shortId(login.session_id) }}</span>
      </p>
      <template v-if="login.challenge">
        <img class="qr" :src="boundResource(login.challenge.image_path)" alt="百度网盘扫码登录二维码" />
        <p class="muted">本机确认时限 {{ date(Date.parse(login.challenge.deadline_at) / 1000) }}</p>
      </template>
      <p v-if="login.error" class="notice error" role="alert">
        {{ login.error.code === 'UID_MISMATCH' ? '扫码账号 UID 与原绑定账号不一致，已拒绝替换凭据。' : login.error.message }}
      </p>
      <div class="row">
        <ElButton v-if="login.can_cancel" :disabled="busy" @click="action('cancel', login)">取消扫码</ElButton>
        <ElButton v-if="login.can_resume" :disabled="busy" @click="action('resume', login)">恢复扫码</ElButton>
        <ElButton v-if="login.can_retry" :disabled="busy || !available" @click="action('start', login)">重新扫码</ElButton>
      </div>
    </article>
  </section>
</template>
