import { computed, onBeforeUnmount, onMounted, ref, watch, type Ref } from 'vue'
import { get } from '../../api/client'
import type { Account, Page } from '../../api/types'
import { message } from '../../shared/display'

export function useBaiduAccounts(
  deployment: Ref<string>, accountId: Ref<string>, selectInitial: (account: Account) => void,
  bindingChanged: (failure: unknown) => boolean,
  engineWaiting: Ref<boolean>, refreshPlatform: (automatic?: boolean) => Promise<void>,
) {
  const accounts = ref<Account[]>([])
  const selected = computed(() => accounts.value.find(a => a.id === accountId.value))
  const loaded = ref(false)
  const error = ref('')
  const loading = ref(false)
  let timer: number | undefined
  let request: AbortController | undefined
  let delay = 2000
  let lastState = ''

  function recovering(account: Account) {
    return account.enabled && (account.block_reasons.includes('maintenance') ||
      (account.block_reasons.includes('credential_unverified') && !account.block_reasons.includes('credential_invalid')))
  }

  function schedule() {
    window.clearTimeout(timer)
    if (document.hidden || !deployment.value || loading.value) return
    const waiting = selected.value && recovering(selected.value) ? [selected.value]
      : accounts.value.some(a => a.availability === 'ready') ? [] : accounts.value.filter(recovering)
    if (!waiting.length && !engineWaiting.value) { lastState = ''; return }
    const state = JSON.stringify([engineWaiting.value, waiting.map(a => [a.id, a.block_reasons])])
    delay = state === lastState ? Math.min(delay * 2, 30000) : 2000
    lastState = state
    timer = window.setTimeout(() => {
      if (document.hidden || !deployment.value) return
      if (engineWaiting.value) void refreshPlatform(true)
      if (waiting.length) void refresh(true)
      else schedule()
    }, delay)
  }

  async function refresh(auto = false) {
    if (!deployment.value || (auto && (loading.value || document.hidden))) return
    window.clearTimeout(timer)
    if (!auto) {
      // 浏览或提交刚报告账号变更时，不能继续采用此前发出的摘要请求。
      request?.abort()
      lastState = ''
    }
    loading.value = true
    const current = new AbortController()
    request = current
    const timeout = window.setTimeout(() => current.abort(), 15000)
    try {
      const page = await get<Page<Account>>('/accounts?view=summary', current.signal, deployment.value)
      if (request !== current || !deployment.value) return
      accounts.value = page.items.filter(a => a.platform === 'baidu' || a.platform === 'gdrive')
      if (!loaded.value && !accountId.value) {
        const first = accounts.value.find(a => a.availability === 'ready') ?? accounts.value.find(a => a.enabled)
        if (first) selectInitial(first)
      }
      loaded.value = true
      error.value = ''
    } catch (failure) {
      if (request !== current || bindingChanged(failure)) return
      error.value = '账号读取失败。' + message(failure) + (loaded.value ? ' 上次账号状态可能已过期。' : '')
    } finally {
      window.clearTimeout(timeout)
      if (request === current) {
        request = undefined
        loading.value = false
        schedule()
      }
    }
  }

  function stop() {
    window.clearTimeout(timer)
    request?.abort()
    request = undefined
    loading.value = false
  }
  function visibility() {
    if (document.hidden) stop()
    else if (deployment.value) {
      if (engineWaiting.value) void refreshPlatform()
      void refresh()
    }
  }
  watch(accountId, () => { lastState = ''; schedule() })
  watch(engineWaiting, schedule)
  watch(deployment, id => { if (!id) stop() })
  onMounted(() => document.addEventListener('visibilitychange', visibility))
  onBeforeUnmount(() => {
    document.removeEventListener('visibilitychange', visibility)
    stop()
  })
  return { accounts, selected, loaded, loading, error, refresh }
}
