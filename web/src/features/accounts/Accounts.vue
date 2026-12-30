<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import { get, manage } from '../../api/client'
import type { Account, Login, Page, Platform } from '../../api/types'
import { notify } from '../../embed/protocol'
import { platformIdLabel, platformName, platformReason, registry } from '../../platforms/registry'
import { message } from '../../shared/display'
import { waitingReason } from './accountState'

const route = useRoute()
const items = ref<Account[]>([])
const platforms = ref<Platform[]>([])
const error = ref('')
const prefMessage = ref('')
const loading = ref(true)
const action = ref('')
const activePlatform = ref<'bilibili' | 'baidu' | 'gdrive'>('bilibili')
const loginOpen = ref(false)
const selected = ref<string | null>(null)
const editingPrefId = ref<string | null>(null)
const editingRemoteDir = ref('/')
const activeSessions = ref<Login[]>([])
const sessionError = ref('')

const highlighted = computed(() => selected.value || route.query.account)
const realPlatforms = computed(() => platforms.value.filter(item => item.id !== 'fake'))
const platformMap = computed(() => new Map(platforms.value.map(item => [item.id, item])))
const sessionsByPlatform = computed<Record<string, Login[]>>(() => {
  const grouped: Record<string, Login[]> = {}
  for (const item of activeSessions.value) {
    const plat = item.platform ?? 'bilibili'
    ;(grouped[plat] ??= []).push(item)
  }
  return grouped
})
const availability: Record<string, string> = { ready: '可用', disabled: '已停用', blocked: '受阻' }

async function loadActiveSessions() {
  sessionError.value = ''
  try {
    activeSessions.value = (await get<Page<Login>>('/account-login-sessions?active=true')).items
  } catch (failure) {
    sessionError.value = message(failure)
  }
}

async function load() {
  error.value = ''
  loading.value = true
  try {
    const [accounts, capabilities] = await Promise.all([
      get<Page<Account>>('/accounts?view=summary'),
      get<Page<Platform>>('/platforms'),
    ])
    items.value = accounts.items.filter(account => account.platform !== 'fake')
    platforms.value = capabilities.items
  } catch (failure) {
    error.value = message(failure)
  } finally {
    loading.value = false
  }
}

function openLogin(platformId: string, accountId: string | null) {
  if (platformId !== 'bilibili' && platformId !== 'baidu' && platformId !== 'gdrive') return
  activePlatform.value = platformId
  selected.value = accountId
  loginOpen.value = true
}

function canLogin(platformId: string) {
  return !!platformMap.value.get(platformId)?.capabilities.login
}

async function toggle(account: Account) {
  action.value = account.id
  error.value = ''
  try {
    await manage('/accounts/' + account.id, { enabled: !account.enabled }, 'PATCH')
    await load()
    const updated = items.value.find(item => item.id === account.id)
    if (updated) notify('account-updated', updated.id, updated.availability)
  } catch (failure) {
    error.value = message(failure)
  } finally {
    action.value = ''
  }
}

function startEditPref(account: Account) {
  editingPrefId.value = account.id
  editingRemoteDir.value = account.preferences?.default_remote_directory || '/'
  prefMessage.value = ''
}

async function savePref(account: Account) {
  action.value = 'pref:' + account.id
  error.value = ''
  prefMessage.value = ''
  try {
    const nextDir = editingRemoteDir.value.trim() || '/'
    const payload: Record<string, unknown> = { default_remote_directory: nextDir }
    if (account.platform === 'gdrive' && nextDir !== (account.preferences?.default_remote_directory || '/')) {
      payload.default_remote_directory_id = null
    }
    await manage(`/accounts/${account.id}/preferences`, payload, 'PATCH')
    editingPrefId.value = null
    prefMessage.value = '已更新默认网盘目录偏好。'
    await load()
  } catch (failure) {
    error.value = message(failure)
  } finally {
    action.value = ''
  }
}

onMounted(() => {
  void load()
  void loadActiveSessions()
})
</script>
<template>
  <header class="page-head">
    <div><h1>账号</h1><p>添加、查看和维护 Bilibili、百度网盘与 Google Drive 账号</p></div>
    <div class="row">
      <ElButton
        v-for="plat in realPlatforms"
        :key="plat.id"
        :type="plat.id === 'baidu' || plat.id === 'gdrive' ? 'primary' : 'default'"
        :disabled="!plat.capabilities.login"
        :title="!plat.capabilities.login ? platformReason(plat.capabilities.login_reason || plat.reason) : undefined"
        @click="openLogin(plat.id, null)"
      >
        添加 {{ platformName(plat.id) }} 账号
      </ElButton>
    </div>
  </header>
  <p v-if="error" class="notice error" role="alert">
    {{ error }} <ElButton size="small" @click="load">重试</ElButton>
  </p>
  <p v-if="prefMessage" class="notice" role="status">{{ prefMessage }}</p>
  <template v-for="plat in realPlatforms" :key="'notice-' + plat.id">
    <p v-if="!plat.capabilities.login" class="notice">
      {{ platformName(plat.id) }}{{ plat.id === 'gdrive' ? '授权' : '扫码' }}暂不可用：{{ platformReason(plat.capabilities.login_reason || plat.reason) }}
    </p>
  </template>
  <section class="panel">
    <p v-if="loading" class="muted" role="status">正在读取账号…</p>
    <div v-else-if="!items.length" class="empty">还没有已接入的平台账号，请点击上方按钮扫码添加</div>
    <div v-else class="table-scroll">
      <table>
        <thead>
          <tr><th>账号</th><th>平台</th><th>状态</th><th>目录偏好</th><th>操作</th></tr>
        </thead>
        <tbody>
          <tr v-for="account in items" :key="account.id" :aria-selected="highlighted === account.id">
            <td>
              <strong>{{ account.display_name }}</strong>
              <small class="cell-detail">{{ platformIdLabel(account.platform) }} {{ account.remote_user_id ?? '—' }}</small>
            </td>
            <td>{{ platformName(account.platform) }}</td>
            <td>
              {{ availability[account.availability] ?? account.availability }}
              <small v-if="account.block_reasons.length" class="cell-detail">
                {{ waitingReason(account) }}
              </small>
            </td>
            <td>
              <template v-if="account.platform === 'baidu' || account.platform === 'gdrive'">
                <form v-if="editingPrefId === account.id" class="row" @submit.prevent="savePref(account)">
                  <input v-model="editingRemoteDir" aria-label="默认网盘目录" placeholder="/备份" />
                  <ElButton native-type="submit" size="small" type="primary" :loading="action === 'pref:' + account.id">保存</ElButton>
                  <ElButton size="small" @click="editingPrefId = null">取消</ElButton>
                </form>
                <div v-else>
                  <div class="row">
                    <span>{{ account.preferences?.default_remote_directory || '/' }}</span>
                    <ElButton size="small" @click="startEditPref(account)">设置目录</ElButton>
                  </div>
                  <small v-if="account.preferences?.recent_remote_directories?.length" class="cell-detail">
                    最近：{{ account.preferences.recent_remote_directories.slice(0, 3).join('、') }}
                  </small>
                </div>
              </template>
              <span v-else class="muted">—</span>
            </td>
            <td class="row">
              <ElButton
                size="small"
                :disabled="!canLogin(account.platform)"
                @click="openLogin(account.platform, account.id)"
              >
                {{ account.platform === 'gdrive' ? '重新授权' : '重新扫码' }}
              </ElButton>
              <ElButton size="small" :disabled="!!action" @click="toggle(account)">
                {{ account.enabled ? '停用' : '启用' }}
              </ElButton>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>
  <template v-for="plat in realPlatforms" :key="'login-' + plat.id">
    <component
      :is="registry[plat.id]?.login"
      v-if="registry[plat.id]?.login"
      :account-id="activePlatform === plat.id ? selected : null"
      :available="canLogin(plat.id)"
      :open="loginOpen && activePlatform === plat.id"
      :initial-sessions="sessionsByPlatform[plat.id] ?? []"
      :initial-error="activePlatform === plat.id ? sessionError : ''"
      :allow-loopback-oauth="Boolean(plat.engine_build?.endsWith('-fixture'))"
      @changed="load"
    />
  </template>
</template>
<style scoped>
tr[aria-selected="true"] { background: #edf2ff; }
</style>
