<script lang="ts">
// 仅同一标签页内的路由往返可恢复编辑内容。待查提交单独按原键持久化。
let editor: {
  deployment: string; paths: string[]; input: string; keepTop: boolean; title: string
  accountId: string; directory: string; directoryId: string | null; edited: boolean; draft: string | null
  preview: DraftPreviewResponse | null
} | undefined
</script>
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ApiError, get, manage } from '../../api/client'
import { embeddedDeployment, embedPrefix } from '../../embed/context'
import { previewRequest } from '../../api/preview'
import { usePreview } from '../../shared/usePreview'
import type { Account, BatchSummary, DraftPreviewResponse, Page, Platform, RemoteDirectoryItem, RemoteDirectoryListing } from '../../api/types'
import { detailPath, pageLocation } from '../../app/paths'
import { platformIdLabel, platformName } from '../../platforms/registry'
import { date, formatBytes, message, shortId } from '../../shared/display'
import Pager from '../../shared/Pager.vue'
import Status from '../../shared/Status.vue'
import { waitingReason } from '../accounts/accountState'
import { useSubmissions, type SubmissionEntry } from '../works/pendingSubmission'
import SubmissionRecords from '../works/SubmissionRecords.vue'
import { useBaiduAccounts } from './useBaiduAccounts'

const { entries, restore, send, start, dismiss } = useSubmissions('upload-platform.baidu-submission.v1.')
const router = useRouter()
const baiduPlatform = ref<Platform>()
const gdrivePlatform = ref<Platform>()
const recentBatches = ref<BatchSummary[]>([])
const deploymentId = ref('')
const loading = ref(false)
const bindingFailure = ref('')
const error = ref('')
const platformError = ref('')
const recentError = ref('')
let active = true
let recentRequest: AbortController | undefined
let platformRequest: AbortController | undefined
let browseRequest: AbortController | undefined
let directoryEdited = false

// 输入表单状态
const selectedPaths = ref<string[]>([])
const manualPathInput = ref('')
const keepTopDirectory = ref(true)
const title = ref('')
const accountId = ref('')
const remoteDirectory = ref('/')
const remoteDirectoryId = ref<string | null>(null)

// 远端目录浏览状态
const browserOpen = ref(false)
const browserDir = ref('/')
const browserParentId = ref<string | null>(null)
const browserNextPageToken = ref<string | null>(null)
const browserStack = ref<Array<{ dir: string; parentId: string | null }>>([])
const browserItems = ref<RemoteDirectoryItem[]>([])
const browserBusy = ref(false)
const browserError = ref('')

// 草稿、预览与持久化原请求状态（私有目录保存，不向原文件夹写入 upload.yaml）
const PREVIEW_PAGE_SIZE = 100
const draftId = ref<string | null>(null)
const preview = ref<DraftPreviewResponse | null>(null)
const previewDirPage = ref(1)
const previewFilePage = ref(1)
const pagedPreviewDirs = computed(() => {
  const list = preview.value?.directories ?? []
  const start = (previewDirPage.value - 1) * PREVIEW_PAGE_SIZE
  return list.slice(start, start + PREVIEW_PAGE_SIZE)
})
const pagedPreviewFiles = computed(() => {
  const list = preview.value?.files ?? []
  const start = (previewFilePage.value - 1) * PREVIEW_PAGE_SIZE
  return list.slice(start, start + PREVIEW_PAGE_SIZE)
})
const { previewBusy, progressText, stalled, runPreview, cancelPreview } = usePreview(true)
const pickerBusy = ref(false)
const submitBusy = ref(false)
const engineWaiting = ref(false)
const {
  accounts: baiduAccounts, selected: activeAccount, error: accountError,
  loaded: accountsLoaded, loading: accountsLoading, refresh: refreshAccounts,
} = useBaiduAccounts(deploymentId, accountId, selectInitial, bindingChanged, engineWaiting, loadPlatform)
const currentCloudPlatformId = computed<'baidu' | 'gdrive'>(() => {
  if (activeAccount.value?.platform === 'gdrive') return 'gdrive'
  if (activeAccount.value?.platform === 'baidu') return 'baidu'
  if (gdrivePlatform.value?.configured && !baiduPlatform.value?.configured) return 'gdrive'
  return 'baidu'
})
const currentPlatform = computed(() =>
  currentCloudPlatformId.value === 'gdrive' ? gdrivePlatform.value : baiduPlatform.value,
)
const currentCloudLabel = computed(() =>
  currentCloudPlatformId.value === 'gdrive' ? 'Google Drive' : '百度网盘',
)
const isGDrive = computed(() => currentCloudPlatformId.value === 'gdrive')
const canQueue = computed(() => !!deploymentId.value && activeAccount.value?.enabled && !!activeAccount.value.remote_user_id)
const canBrowse = computed(() => canQueue.value && activeAccount.value?.availability === 'ready'
  && !engineWaiting.value && currentPlatform.value?.enabled !== false
  && currentPlatform.value?.capabilities.remote_directory_browse !== false)
const recentDirs = computed(() => activeAccount.value?.preferences?.recent_remote_directories ?? [])
const canToggleTopDir = computed(() => selectedPaths.value.length <= 1)

function selectInitial(acct: Account) {
  accountId.value = acct.id
  if (!directoryEdited) {
    remoteDirectory.value = acct.preferences?.default_remote_directory || '/'
    remoteDirectoryId.value = acct.platform === 'gdrive' ? (acct.preferences?.default_remote_directory_id ?? null) : null
  }
}

function selectAccount(event: Event) {
  const previous = accountId.value
  accountId.value = (event.target as HTMLSelectElement).value
  if (previous || !directoryEdited) {
    remoteDirectory.value = activeAccount.value?.preferences?.default_remote_directory || '/'
    remoteDirectoryId.value =
      activeAccount.value?.platform === 'gdrive'
        ? (activeAccount.value?.preferences?.default_remote_directory_id ?? null)
        : null
    directoryEdited = false
  }
  engineWaiting.value = currentPlatform.value?.reason === 'engine_unavailable'
  closeBrowser()
  invalidatePreview()
}

function onRemoteDirectoryInput() {
  directoryEdited = true
  remoteDirectoryId.value = null
  invalidatePreview()
}

function closeBrowser() {
  browseRequest?.abort()
  browseRequest = undefined
  browserBusy.value = false
  browserOpen.value = false
  browserParentId.value = null
  browserNextPageToken.value = null
  browserStack.value = []
  browserItems.value = []
  browserError.value = ''
}

watch(preview, () => {
  previewDirPage.value = 1
  previewFilePage.value = 1
})

watch(canBrowse, allowed => { if (!allowed) closeBrowser() })

watch(
  () => selectedPaths.value.length,
  count => {
    if (count > 1 && !keepTopDirectory.value) keepTopDirectory.value = true
  },
)

function invalidatePreview() {
  if (previewBusy.value) {
    // 已中止的请求可能还在保存旧清单。
    cancelPreview()
    draftId.value = null
  }
  preview.value = null
}

function addPaths(paths: string[]) {
  if (submitBusy.value) return
  const existing = new Set(selectedPaths.value.map(item => item.replace(/[\\/]+$/, '').toLowerCase()))
  let added = false
  for (const raw of paths) {
    const trimmed = raw.trim()
    if (!trimmed) continue
    const key = trimmed.replace(/[\\/]+$/, '').toLowerCase()
    if (!existing.has(key)) {
      selectedPaths.value.push(trimmed)
      existing.add(key)
      added = true
    }
  }
  if (added) invalidatePreview()
}

function addManualPath() {
  const lines = manualPathInput.value
    .split(/\r?\n/)
    .map(line => line.trim())
    .filter(Boolean)
  if (!lines.length) return
  addPaths(lines)
  manualPathInput.value = ''
}

function removePath(index: number) {
  if (submitBusy.value) return
  selectedPaths.value.splice(index, 1)
  invalidatePreview()
}

function resetDraft() {
  if (submitBusy.value) return
  invalidatePreview()
  draftId.value = null
  selectedPaths.value = []
  title.value = ''
  keepTopDirectory.value = true
  manualPathInput.value = ''
  editor = undefined
  error.value = ''
}

async function pickFolder() {
  if (submitBusy.value) return
  pickerBusy.value = true
  error.value = ''
  try {
    const res = await manage<{ directory: string | null }>('/dashboard/pick-directory', {}, 'POST', undefined, deploymentId.value)
    if (active && deploymentId.value && res.directory) addPaths([res.directory])
  } catch (failure) {
    if (!bindingChanged(failure)) error.value = message(failure)
  } finally {
    pickerBusy.value = false
  }
}

async function pickFiles() {
  if (submitBusy.value) return
  pickerBusy.value = true
  error.value = ''
  try {
    const res = await manage<{ files: string[] }>('/dashboard/pick-files', {}, 'POST', undefined, deploymentId.value)
    if (active && deploymentId.value && res.files?.length) addPaths(res.files)
  } catch (failure) {
    if (!bindingChanged(failure)) error.value = message(failure)
  } finally {
    pickerBusy.value = false
  }
}

async function browseRemote(
  dir: string,
  opts: {
    parentId?: string | null
    pageToken?: string | null
    nextStack?: Array<{ dir: string; parentId: string | null }>
  } = {},
) {
  if (!canBrowse.value || submitBusy.value || browserBusy.value) return
  const controller = new AbortController()
  browseRequest = controller
  browserOpen.value = true
  browserBusy.value = true
  browserError.value = ''
  try {
    let url = `/accounts/${encodeURIComponent(accountId.value)}/remote-directories?dir=${encodeURIComponent(dir)}`
    if (isGDrive.value) {
      if (opts.parentId) url += `&parent_id=${encodeURIComponent(opts.parentId)}`
      if (opts.pageToken) url += `&page_token=${encodeURIComponent(opts.pageToken)}`
    }
    const res = await get<RemoteDirectoryListing>(url, controller.signal, deploymentId.value)
    if (browseRequest !== controller) return
    if (opts.nextStack !== undefined) {
      browserStack.value = opts.nextStack
    }
    browserDir.value = res.dir
    browserParentId.value =
      res.parent_id ?? opts.parentId ?? (isGDrive.value && res.dir === '/' ? 'root' : null)
    browserNextPageToken.value = res.next_page_token ?? null
    const dirs = res.items.filter(item => item.isdir === 1)
    browserItems.value = opts.pageToken ? [...browserItems.value, ...dirs] : dirs
  } catch (failure) {
    if (browseRequest !== controller || bindingChanged(failure)) return
    browserError.value = message(failure)
    if (failure instanceof ApiError && failure.code === 'engine_unavailable') {
      engineWaiting.value = true
      void loadPlatform()
    }
    if (failure instanceof ApiError && ['credential_invalid', 'account_blocked', 'account_disabled'].includes(failure.code)) {
      void refreshAccounts()
    }
  } finally {
    if (browseRequest === controller) browserBusy.value = false
  }
}

function openRemoteBrowser() {
  const targetDir = remoteDirectory.value.trim() || '/'
  if (isGDrive.value) {
    // Google Drive 仅在已精确绑定 folder_id 时直接定位该子目录，手填或未绑定 ID 时统一从根目录 '/' 浏览防路径错配
    if (remoteDirectoryId.value && targetDir !== '/') {
      void browseRemote(targetDir, { parentId: remoteDirectoryId.value, nextStack: [] })
    } else {
      void browseRemote('/', { parentId: 'root', nextStack: [] })
    }
  } else {
    void browseRemote(targetDir, { nextStack: [] })
  }
}

function enterRemoteSubdir(entry: RemoteDirectoryItem) {
  if (entry.writable === false) return
  const committedStack = [
    ...browserStack.value,
    { dir: browserDir.value, parentId: browserParentId.value },
  ]
  void browseRemote(entry.path, {
    parentId: isGDrive.value ? String(entry.fs_id) : null,
    nextStack: committedStack,
  })
}

function goUpRemoteDir() {
  if (browserStack.value.length > 0) {
    const nextStack = [...browserStack.value]
    const prev = nextStack.pop()!
    void browseRemote(prev.dir, { parentId: prev.parentId, nextStack })
    return
  }
  if (isGDrive.value) {
    void browseRemote('/', { parentId: 'root', nextStack: [] })
    return
  }
  const upDir = parentRemoteDir(browserDir.value)
  void browseRemote(upDir, { nextStack: [] })
}

function loadMoreRemoteDirs() {
  if (!browserNextPageToken.value) return
  void browseRemote(browserDir.value, {
    parentId: browserParentId.value,
    pageToken: browserNextPageToken.value,
  })
}

function parentRemoteDir(dir: string) {
  if (dir === '/' || !dir.includes('/')) return '/'
  const idx = dir.lastIndexOf('/')
  return idx <= 0 ? '/' : dir.slice(0, idx)
}

function chooseRemoteDir(dir: string, folderId: string | null = null) {
  if (submitBusy.value) return
  remoteDirectory.value = dir
  remoteDirectoryId.value = isGDrive.value && folderId && folderId !== 'root' ? folderId : null
  directoryEdited = true
  closeBrowser()
  invalidatePreview()
}

function buildPreview() {
  if (previewBusy.value || submitBusy.value || !deploymentId.value) return
  invalidatePreview()
  error.value = ''
  if (!canQueue.value) {
    error.value = `请先选择可用的${currentCloudLabel.value}账号。`
    return
  }
  if (!selectedPaths.value.length) {
    error.value = '请先选择或输入至少一个本机文件或文件夹路径。'
    return
  }
  const body: Record<string, unknown> = {
    draft_id: draftId.value,
    title: title.value.trim() || null,
    account_id: accountId.value,
    remote_directory: remoteDirectory.value.trim() || '/',
    paths: [...selectedPaths.value],
    keep_top_directory: canToggleTopDir.value ? keepTopDirectory.value : true,
  }
  const previewEndpoint = isGDrive.value
    ? '/dashboard/cloud-drafts/preview'
    : '/dashboard/baidu-drafts/preview'
  if (isGDrive.value && remoteDirectoryId.value) {
    body.remote_directory_id = remoteDirectoryId.value
  }
  void runPreview(
    options => previewRequest<DraftPreviewResponse>(previewEndpoint, body, deploymentId.value, options),
    res => {
      draftId.value = res.draft_id
      preview.value = res
    },
    failure => {
      if (!(failure instanceof ApiError) || !failure.status) draftId.value = null
      if (!bindingChanged(failure)) error.value = message(failure)
    },
  )
}

function bindingChanged(failure: unknown) {
  if (!(failure instanceof ApiError) || failure.code !== 'binding') return false
  bindingFailure.value = message(failure)
  deploymentId.value = ''
  cancelPreview()
  closeBrowser()
  recentRequest?.abort()
  return true
}

async function confirmSubmit() {
  const data = preview.value
  if (!data || !canQueue.value || previewBusy.value || submitBusy.value) return
  error.value = ''
  let row: SubmissionEntry
  const sourceKind = isGDrive.value ? 'gdrive_file_set' : 'baidu_file_set'
  try {
    row = start(data, deploymentId.value, { application: 'dashboard_manual', kind: sourceKind })
  } catch {
    error.value = '浏览器无法保存原请求，本次未发送。请启用此页面的本地存储后重试。'
    return
  }
  submitBusy.value = true
  const recents = [...recentDirs.value]
  try {
    const accepted = await send(row, 'first')
    // 原请求可能仍需读取私有清单。下一次编辑始终另起草稿。
    draftId.value = null
    preview.value = null
    if (!accepted || !active || !deploymentId.value) return
    editor = undefined
    const dir = data.remote_directory
    const merged = [dir, ...recents.filter(p => p.toLowerCase() !== dir.toLowerCase())].slice(0, 10)
    void manage(
      `/accounts/${encodeURIComponent(data.account_id)}/preferences`,
      { recent_remote_directories: merged }, 'PATCH', undefined, row.intent.deployment,
    ).catch(failure => { if (active) bindingChanged(failure) })
    if (accepted.batch_id) await router.push(detailPath('batches', accepted.batch_id))
  } catch (failure) {
    if (bindingChanged(failure)) return
    error.value = message(failure)
    if (failure instanceof ApiError && ['invalid_account', 'account_disabled'].includes(failure.code)) {
      void refreshAccounts()
    }
    if (failure instanceof ApiError && ['preview_expired', 'version_conflict'].includes(failure.code)) {
      invalidatePreview()
    }
  } finally {
    submitBusy.value = false
  }
}

async function recover(row: SubmissionEntry, action: 'lookup' | 'retry') {
  try {
    if (await send(row, action) && deploymentId.value) void loadRecentBatches()
  } catch (failure) {
    if (!bindingChanged(failure)) row.error = message(failure)
  }
}

async function loadRecentBatches() {
  recentRequest?.abort()
  const current = new AbortController()
  recentRequest = current
  recentError.value = ''
  const timeout = window.setTimeout(() => current.abort(), 15000)
  try {
    const res = await get<Page<BatchSummary>>('/batches?limit=15', current.signal, deploymentId.value)
    if (!current.signal.aborted) recentBatches.value = res.items
  } catch (failure) {
    if (current !== recentRequest || !active || !deploymentId.value || bindingChanged(failure)) return
    recentError.value = current.signal.aborted ? '读取超时' : message(failure)
  } finally {
    window.clearTimeout(timeout)
    if (recentRequest === current) recentRequest = undefined
  }
}

async function loadPlatform(automatic = false) {
  const deployment = deploymentId.value
  if (!deployment || !active || (automatic && platformRequest)) return
  platformRequest?.abort()
  const current = new AbortController()
  platformRequest = current
  const timeout = window.setTimeout(() => current.abort(), 15000)
  try {
    const page = await get<Page<Platform>>('/platforms', current.signal, deployment)
    if (current !== platformRequest || !active || deploymentId.value !== deployment) return
    baiduPlatform.value = page.items.find(item => item.id === 'baidu')
    gdrivePlatform.value = page.items.find(item => item.id === 'gdrive')
    engineWaiting.value = currentPlatform.value?.reason === 'engine_unavailable'
    platformError.value = baiduPlatform.value || gdrivePlatform.value ? '' : '尚未配置网盘平台'
  } catch (failure) {
    if (current !== platformRequest || !active || deploymentId.value !== deployment) return
    if (!bindingChanged(failure)) platformError.value = message(failure)
  } finally {
    window.clearTimeout(timeout)
    if (platformRequest === current) platformRequest = undefined
  }
}

function restoreEditor(deployment: string) {
  const saved = editor
  editor = undefined
  if (saved?.deployment !== deployment) return
  selectedPaths.value = saved.paths
  manualPathInput.value = saved.input
  keepTopDirectory.value = saved.keepTop
  title.value = saved.title
  accountId.value = saved.accountId
  remoteDirectory.value = saved.directory
  remoteDirectoryId.value = saved.directoryId
  directoryEdited = saved.edited
  draftId.value = saved.draft
  if (saved.preview && Date.parse(saved.preview.expires_at) > Date.now()) preview.value = saved.preview
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const deployment = embedPrefix ? embeddedDeployment
      : (await get<{ deployment_id: string }>('/system/health', AbortSignal.timeout(15000))).deployment_id
    if (!active) return
    if (!deployment) throw new Error('上传平台没有返回可核对的部署编号')
    deploymentId.value = deployment
    restoreEditor(deployment)
    try { restore(deployment) } catch { error.value = '浏览器无法读取本地待查请求' }
    void refreshAccounts()
    void loadPlatform()
    void loadRecentBatches()
  } catch (failure) {
    error.value = message(failure)
  } finally {
    loading.value = false
  }
}

onMounted(load)
onBeforeUnmount(() => {
  active = false
  platformRequest?.abort()
  closeBrowser()
  recentRequest?.abort()
  if (!deploymentId.value || submitBusy.value) return
  editor = {
    deployment: deploymentId.value, paths: [...selectedPaths.value], input: manualPathInput.value,
    keepTop: keepTopDirectory.value, title: title.value, accountId: accountId.value,
    directory: remoteDirectory.value, directoryId: remoteDirectoryId.value, edited: directoryEdited,
    draft: previewBusy.value ? null : draftId.value, preview: preview.value,
  }
})
</script>
<template>
  <p v-if="bindingFailure" class="notice error" role="alert">{{ bindingFailure }}</p>
  <template v-else>
  <header class="page-head">
    <div>
      <h1>{{ isGDrive ? 'Google Drive 手动上传' : '百度网盘手动上传' }}</h1>
      <p>直接选择本机文件或文件夹上传到{{ currentCloudLabel }}任意目录，不在原目录写入 upload.yaml，也不复制大文件副本</p>
    </div>
    <ElButton :disabled="submitBusy" @click="resetDraft">新建草稿</ElButton>
  </header>

  <SubmissionRecords :entries="entries" baidu @recover="recover" @dismiss="dismiss" />

  <p v-if="error" class="notice error" role="alert">
    {{ error }}
    <ElButton v-if="!deploymentId" :loading="loading" @click="load">重试连接</ElButton>
  </p>
  <p v-if="platformError" class="notice error" role="alert">
    平台读取失败。{{ platformError }} <ElButton @click="loadPlatform()">重试读取平台</ElButton>
  </p>
  <p v-if="engineWaiting" class="notice">
    {{ currentCloudLabel }}引擎暂不可用，目录浏览已暂停。仍可手动填写目标目录并在本地排队，恢复后符合条件的任务会自动继续。
  </p>
  <p v-else-if="currentPlatform && !currentPlatform.enabled" class="notice">
    {{ currentCloudLabel }}引擎尚未就绪（{{ currentPlatform.reason || '未配置' }}），请先在设置页核对引擎配置。
  </p>

  <section class="panel">
    <h2>1. 选择本机文件或文件夹</h2>
    <div class="row" style="margin-bottom: 12px">
      <ElButton :disabled="!deploymentId || pickerBusy || submitBusy" @click="pickFolder">选择文件夹</ElButton>
      <ElButton :disabled="!deploymentId || pickerBusy || submitBusy" @click="pickFiles">选择文件（可多选）</ElButton>
      <label
        style="display: inline-flex; align-items: center; gap: 6px"
        :title="canToggleTopDir ? undefined : '仅当选择单个文件夹时可取消保留顶层文件夹名'"
      >
        <input
          v-model="keepTopDirectory"
          type="checkbox"
          :disabled="!canToggleTopDir || submitBusy"
          @change="invalidatePreview"
        />
        保留顶层文件夹名（如 <code>项目A</code> → <code>/备份/项目A/...</code>）
      </label>
    </div>
    <form class="row" style="margin-bottom: 12px" @submit.prevent="addManualPath">
      <textarea
        v-model="manualPathInput"
        rows="2"
        style="flex: 1"
        :disabled="submitBusy"
        aria-label="本机绝对路径"
        placeholder="或直接粘贴本机绝对路径（每行一个文件或文件夹，如 D:\资料\项目A）"
      />
      <ElButton native-type="submit" :disabled="submitBusy">加入清单</ElButton>
    </form>
    <ul v-if="selectedPaths.length">
      <li v-for="(item, idx) in selectedPaths" :key="item" class="row" style="margin-bottom: 6px">
        <code>{{ item }}</code>
        <ElButton size="small" :disabled="submitBusy" @click="removePath(idx)">移除</ElButton>
      </li>
    </ul>
    <p v-else class="muted">尚未选择本地文件或文件夹。系统会自动拦截符号链接、目录联接与重复/父子重叠路径。</p>
  </section>

  <section class="panel">
    <h2>2. 选择网盘账号与目标父目录</h2>
    <div class="row">
      <ElButton size="small" :loading="accountsLoading" :disabled="!deploymentId" @click="refreshAccounts()">刷新账号</ElButton>
      <span v-if="accountError" class="notice error" role="alert">{{ accountError }}</span>
      <template v-else-if="accountsLoaded && !baiduAccounts.length">
        尚未添加网盘账号。<RouterLink :to="pageLocation('/accounts')">添加账号</RouterLink>
      </template>
      <template v-else-if="activeAccount && activeAccount.availability !== 'ready'">
        <span role="status">{{ waitingReason(activeAccount) }}。{{ canQueue ? '可先排队，恢复后才能上传。请保留本机原件。' : '' }}</span>
        <RouterLink :to="pageLocation('/accounts', { account: activeAccount.id })">查看账号</RouterLink>
      </template>
      <template v-else-if="accountsLoaded && !activeAccount && baiduAccounts.length">
        {{ baiduAccounts.some(a => a.enabled) ? '请选择网盘账号。' : '网盘账号已手动停用，请先启用。' }}
        <RouterLink :to="pageLocation('/accounts')">查看账号</RouterLink>
      </template>
    </div>
    <div class="filters">
      <label class="field">
        网盘账号
        <select :value="accountId" :disabled="submitBusy" @change="selectAccount">
          <option value="">请选择账号</option>
          <option
            v-for="acct in baiduAccounts"
            :key="acct.id"
            :value="acct.id"
            :disabled="!acct.enabled || !acct.remote_user_id"
          >
            [{{ platformName(acct.platform) }}] {{ acct.display_name }}（{{ platformIdLabel(acct.platform) }} {{ acct.remote_user_id }} · {{ waitingReason(acct) || '可用' }}）
          </option>
        </select>
      </label>
      <label class="field">
        网盘目标父目录
        <input
          v-model="remoteDirectory"
          :disabled="submitBusy"
          placeholder="/备份"
          @input="onRemoteDirectoryInput"
        />
      </label>
      <label class="field">
        批次名称（可选）
        <input
          v-model="title"
          :disabled="submitBusy"
          placeholder="默认使用所选文件夹或文件名"
          @input="invalidatePreview"
        />
      </label>
    </div>
    <div class="row" style="margin-top: 10px">
      <ElButton
        :disabled="!canBrowse || browserBusy || submitBusy"
        @click="openRemoteBrowser"
      >
        浏览网盘目录
      </ElButton>
      <small v-if="isGDrive && remoteDirectoryId" class="muted">
        已绑定文件夹 ID：<code>{{ remoteDirectoryId }}</code>
      </small>
      <template v-if="recentDirs.length">
        <span class="muted">最近目录：</span>
        <ElButton
          v-for="dir in recentDirs"
          :key="dir"
          size="small"
          :disabled="submitBusy"
          @click="chooseRemoteDir(dir, null)"
        >
          {{ dir }}
        </ElButton>
      </template>
    </div>

    <div v-if="browserOpen" class="panel" style="margin-top: 12px; background: #f8fafc">
      <div class="row" style="justify-content: space-between; margin-bottom: 8px">
        <strong>远端目录：<code>{{ browserDir }}</code></strong>
        <div class="row">
          <ElButton size="small" :disabled="(browserDir === '/' && !browserStack.length) || browserBusy" @click="goUpRemoteDir">
            {{ isGDrive && !browserStack.length && browserDir !== '/' ? '返回根目录' : '上级目录' }}
          </ElButton>
          <ElButton size="small" type="primary" @click="chooseRemoteDir(browserDir, browserParentId)">选中当前目录</ElButton>
          <ElButton size="small" @click="closeBrowser">关闭</ElButton>
        </div>
      </div>
      <p v-if="browserError" class="notice error" role="alert">{{ browserError }}</p>
      <p v-else-if="browserBusy && !browserItems.length" class="muted" role="status">正在读取网盘目录…</p>
      <template v-else-if="browserItems.length">
        <ul>
          <li v-for="entry in browserItems" :key="String(entry.fs_id) + ':' + entry.path" style="margin-bottom: 4px">
            <ElButton
              size="small"
              :disabled="entry.writable === false || browserBusy"
              @click="enterRemoteSubdir(entry)"
            >
              📁 {{ entry.server_filename || entry.path }}{{ entry.writable === false ? '（只读）' : '' }}
            </ElButton>
          </li>
        </ul>
        <div v-if="browserNextPageToken" class="row" style="margin-top: 8px">
          <ElButton size="small" :loading="browserBusy" @click="loadMoreRemoteDirs">加载更多</ElButton>
        </div>
      </template>
      <p v-else class="muted">该目录下暂无子文件夹</p>
    </div>

    <div class="row" style="margin-top: 14px">
      <ElButton
        type="primary"
        :loading="previewBusy"
        :disabled="!canQueue || !selectedPaths.length || submitBusy"
        @click="buildPreview"
      >
        生成私有草稿并预览文件树
      </ElButton>
      <span v-if="progressText" role="status" class="muted">{{ progressText }}</span>
      <ElButton v-if="stalled" @click="invalidatePreview">停止等待</ElButton>
    </div>
  </section>

  <section v-if="preview" class="panel">
    <h2>3. 预览实际文件树并确认提交</h2>
    <dl class="kv">
      <dt>文件总数</dt><dd>{{ preview.summary.file_count }}（含 0 字节文件 {{ preview.summary.zero_byte_count }} 个）</dd>
      <dt>目录总数</dt><dd>{{ preview.summary.directory_count }}（含空目录 {{ preview.summary.empty_directory_count }} 个）</dd>
      <dt>总字节数</dt><dd>{{ formatBytes(preview.summary.total_bytes) }}</dd>
      <dt>冲突策略</dt><dd>同名文件固定失败（fail，不覆盖不改名）；同名目录复用并标注来源</dd>
      <dt>本地公共根</dt><dd><code>{{ preview.asset_root }}</code></dd>
      <dt>配置版本</dt><dd><code>{{ shortId(preview.config_version) }}</code></dd>
    </dl>
    <p v-for="warn in preview.warnings" :key="warn" class="notice">{{ warn }}</p>

    <details v-if="preview.directories.length" open style="margin-top: 10px">
      <summary>待准备远端目录（{{ preview.directories.length }}）</summary>
      <div class="table-scroll">
        <table>
          <thead><tr><th>本地相对路径</th><th>目标网盘路径</th><th>类型</th></tr></thead>
          <tbody>
            <tr v-for="d in pagedPreviewDirs" :key="d.directory_id">
              <td><code>{{ d.relative_path }}</code></td>
              <td><code>{{ d.remote_path }}</code></td>
              <td>{{ d.is_empty ? '空目录（保留）' : '目录' }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <Pager
        v-model:page="previewDirPage"
        :total="preview.directories.length"
        :page-size="PREVIEW_PAGE_SIZE"
        label="预览目录分页"
      />
    </details>

    <details v-if="preview.files.length" open style="margin-top: 10px">
      <summary>待上传文件（{{ preview.files.length }}）</summary>
      <div class="table-scroll">
        <table>
          <thead><tr><th>本地相对路径</th><th>目标网盘路径</th><th>大小</th></tr></thead>
          <tbody>
            <tr v-for="f in pagedPreviewFiles" :key="f.asset_id">
              <td><code>{{ f.relative_path }}</code></td>
              <td><code>{{ f.remote_path }}</code></td>
              <td>{{ f.is_zero_byte ? '0 B（空文件）' : formatBytes(f.size) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <Pager
        v-model:page="previewFilePage"
        :total="preview.files.length"
        :page-size="PREVIEW_PAGE_SIZE"
        label="预览文件分页"
      />
    </details>

    <div class="row" style="margin-top: 16px">
      <ElButton type="primary" :loading="submitBusy" :disabled="!canQueue" @click="confirmSubmit">
        确认冻结清单并提交上传
      </ElButton>
      <span class="muted">提交后将冻结为不可变受理批次，单账号并发 1 串行执行</span>
    </div>
  </section>

  <section class="panel">
    <h2>最近上传批次</h2>
    <p v-if="recentError" class="notice error" role="alert">
      最近批次读取失败。{{ recentError }} <ElButton @click="loadRecentBatches">重试读取批次</ElButton>
    </p>
    <div v-if="recentBatches.length" class="table-scroll">
      <table>
        <thead><tr><th>批次</th><th>类型</th><th>规模</th><th>状态</th><th>创建时间</th></tr></thead>
        <tbody>
          <tr v-for="batch in recentBatches" :key="batch.id">
            <td>
              <RouterLink :to="detailPath('batches', batch.id)">
                {{ batch.title || shortId(batch.id) }}
              </RouterLink>
              <small class="cell-detail">{{ shortId(batch.id) }}</small>
            </td>
            <td>{{ batch.kind === 'file_set' ? '文件集' : batch.kind }}</td>
            <td>{{ batch.task_count }} 文件 · {{ batch.directory_count }} 目录</td>
            <td><Status :value="batch.status" /></td>
            <td>{{ date(batch.created_at) }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-else class="empty">暂无上传批次记录</div>
  </section>
  </template>
</template>
