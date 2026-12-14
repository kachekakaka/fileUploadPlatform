<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ApiError, get, manage, receipt as fetchReceipt, replaySubmission } from '../../api/client'
import { previewRequest } from '../../api/preview'
import { usePreview } from '../../shared/usePreview'
import type {
  Account,
  BatchSummary,
  DraftPreviewResponse,
  Page,
  Platform,
  Receipt,
  RemoteDirectoryItem,
  RemoteDirectoryListing,
} from '../../api/types'
import { detailPath, pageLocation } from '../../app/paths'
import { date, formatBytes, message, shortId } from '../../shared/display'
import Status from '../../shared/Status.vue'
import {
  forgetSubmission,
  matchesReceipt,
  restoreSubmission,
  saveSubmission,
  type PendingSubmission,
} from '../works/pendingSubmission'

const BAIDU_PENDING_PREFIX = 'upload-platform.baidu-submission.v1.'
const router = useRouter()
const accounts = ref<Account[]>([])
const baiduPlatform = ref<Platform>()
const recentBatches = ref<BatchSummary[]>([])
const deploymentId = ref('')
const loading = ref(true)
const error = ref('')

// 输入表单状态
const selectedPaths = ref<string[]>([])
const manualPathInput = ref('')
const keepTopDirectory = ref(true)
const title = ref('')
const accountId = ref('')
const remoteDirectory = ref('/')

// 远端目录浏览状态
const browserOpen = ref(false)
const browserDir = ref('/')
const browserItems = ref<RemoteDirectoryItem[]>([])
const browserBusy = ref(false)
const browserError = ref('')

// 草稿、预览与持久化原请求状态（私有目录保存，不向原文件夹写入 upload.yaml）
const draftId = ref<string | null>(null)
const preview = ref<DraftPreviewResponse | null>(null)
const { previewBusy, progressText, stalled, runPreview, cancelPreview } = usePreview(true)
const pickerBusy = ref(false)
const submitBusy = ref(false)
const pending = ref<PendingSubmission>()
const submittedReceipt = ref<Receipt | null>(null)

const baiduAccounts = computed(() => accounts.value.filter(item => item.platform === 'baidu'))
const readyBaiduAccounts = computed(() =>
  baiduAccounts.value.filter(item => item.enabled && item.availability === 'ready'),
)
const activeAccount = computed(() => baiduAccounts.value.find(item => item.id === accountId.value))
const recentDirs = computed(() => activeAccount.value?.preferences?.recent_remote_directories ?? [])
const canToggleTopDir = computed(() => selectedPaths.value.length <= 1)

watch(accountId, nextId => {
  const acct = baiduAccounts.value.find(item => item.id === nextId)
  remoteDirectory.value = acct?.preferences?.default_remote_directory || '/'
  browserOpen.value = false
  browserItems.value = []
  browserError.value = ''
  invalidatePreview()
})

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
  submittedReceipt.value = null
  error.value = ''
}

async function pickFolder() {
  if (submitBusy.value) return
  pickerBusy.value = true
  error.value = ''
  try {
    const res = await manage<{ directory: string | null }>('/dashboard/pick-directory', {})
    if (res.directory) addPaths([res.directory])
  } catch (failure) {
    error.value = message(failure)
  } finally {
    pickerBusy.value = false
  }
}

async function pickFiles() {
  if (submitBusy.value) return
  pickerBusy.value = true
  error.value = ''
  try {
    const res = await manage<{ files: string[] }>('/dashboard/pick-files', {})
    if (res.files?.length) addPaths(res.files)
  } catch (failure) {
    error.value = message(failure)
  } finally {
    pickerBusy.value = false
  }
}

async function browseRemote(dir: string) {
  if (!accountId.value || submitBusy.value) return
  browserOpen.value = true
  browserBusy.value = true
  browserError.value = ''
  try {
    const res = await get<RemoteDirectoryListing>(
      `/accounts/${encodeURIComponent(accountId.value)}/remote-directories?dir=${encodeURIComponent(dir)}`,
    )
    browserDir.value = res.dir
    browserItems.value = res.items.filter(item => item.isdir === 1)
  } catch (failure) {
    browserError.value = message(failure)
  } finally {
    browserBusy.value = false
  }
}

function parentRemoteDir(dir: string) {
  if (dir === '/' || !dir.includes('/')) return '/'
  const idx = dir.lastIndexOf('/')
  return idx <= 0 ? '/' : dir.slice(0, idx)
}

function chooseRemoteDir(dir: string) {
  if (submitBusy.value) return
  remoteDirectory.value = dir
  browserOpen.value = false
  invalidatePreview()
}

function buildPreview() {
  if (previewBusy.value || submitBusy.value || !deploymentId.value) return
  invalidatePreview()
  error.value = ''
  if (!accountId.value) {
    error.value = '请先选择可用的百度网盘账号。'
    return
  }
  if (!selectedPaths.value.length) {
    error.value = '请先选择或输入至少一个本机文件或文件夹路径。'
    return
  }
  submittedReceipt.value = null
  const body = {
    draft_id: draftId.value,
    title: title.value.trim() || null,
    account_id: accountId.value,
    remote_directory: remoteDirectory.value.trim() || '/',
    paths: [...selectedPaths.value],
    keep_top_directory: canToggleTopDir.value ? keepTopDirectory.value : true,
  }
  void runPreview(
    options => previewRequest<DraftPreviewResponse>('/dashboard/baidu-drafts/preview', body, deploymentId.value, options),
    res => {
      draftId.value = res.draft_id
      preview.value = res
    },
    failure => {
      if (!(failure instanceof ApiError) || !failure.status) draftId.value = null
      error.value = message(failure)
    },
  )
}

function forgetPending(intent: PendingSubmission) {
  forgetSubmission(intent, BAIDU_PENDING_PREFIX)
  pending.value = restoreSubmission(intent.deployment, BAIDU_PENDING_PREFIX)
}

function savePending(data: DraftPreviewResponse) {
  try {
    const intent = saveSubmission(
      data, deploymentId.value, { application: 'dashboard_manual', kind: 'baidu_file_set' },
      BAIDU_PENDING_PREFIX,
    )
    pending.value = intent
    return intent
  } catch {
    error.value = '浏览器无法保存原请求，本次未发送。请启用此页面的本地存储后重试。'
  }
}

async function finishAccepted(
  accepted: Receipt,
  intent: PendingSubmission,
  snapAccountId?: string,
  snapRemoteDir?: string,
  snapRecents?: string[],
) {
  forgetPending(intent)
  submittedReceipt.value = accepted
  if (!snapAccountId && (previewBusy.value || draftId.value)) {
    // 查回或重放的是旧请求，保留用户后来生成的草稿。
    await loadRecentBatches()
    return
  }
  // 提交成功后清空 draftId，避免后续编辑误复用已提交草稿
  draftId.value = null
  preview.value = null
  // 仅追加到“最近使用目录”，绝不覆写用户在账号页设置的默认目录！
  if (snapAccountId && snapRemoteDir) {
    const merged = [
      snapRemoteDir,
      ...(snapRecents ?? []).filter(p => p.toLowerCase() !== snapRemoteDir.toLowerCase()),
    ].slice(0, 10)
    void manage(
      `/accounts/${encodeURIComponent(snapAccountId)}/preferences`,
      { recent_remote_directories: merged },
      'PATCH',
    ).catch(() => {})
  }
  await loadRecentBatches()
  if (accepted.batch_id) {
    await router.push(detailPath('batches', accepted.batch_id))
  }
}

async function confirmSubmit() {
  if (!preview.value || previewBusy.value || submitBusy.value || !deploymentId.value) return
  error.value = ''
  const snapPreview = preview.value
  const snapAccountId = accountId.value
  const snapRemoteDir = snapPreview.remote_directory
  const snapRecents = [...recentDirs.value]
  const intent = savePending(snapPreview)
  if (!intent) return
  submitBusy.value = true
  try {
    const accepted = await replaySubmission<Receipt>(intent.body, intent.key, intent.deployment)
    if (!matchesReceipt(accepted, intent)) {
      error.value = '返回回执与本次草稿原请求不一致，请保留原键核查。'
      return
    }
    await finishAccepted(accepted, intent, snapAccountId, snapRemoteDir, snapRecents)
  } catch (failure) {
    if (failure instanceof ApiError && failure.code !== 'binding' && failure.status >= 400 && failure.status < 500) {
      forgetPending(intent)
    }
    error.value = message(failure)
  } finally {
    if (pending.value?.key === intent.key) {
      // 尚未确定是否受理。保留原请求及它依赖的草稿，编辑区另起一份。
      draftId.value = null
      preview.value = null
    }
    submitBusy.value = false
  }
}

async function queryPendingReceipt() {
  const intent = pending.value
  if (!intent || submitBusy.value) return
  submitBusy.value = true
  error.value = ''
  try {
    const accepted = await fetchReceipt<Receipt>(intent.key, intent.deployment)
    if (!matchesReceipt(accepted, intent)) {
      error.value = '查回的回执与原请求不一致，请勿自动重提。'
      return
    }
    await finishAccepted(accepted, intent)
  } catch (failure) {
    error.value =
      failure instanceof ApiError && failure.status === 404
        ? '尚未查到该原请求的受理回执，可点击“按原请求重放”继续提交。'
        : message(failure)
  } finally {
    submitBusy.value = false
  }
}

async function replayPending() {
  const intent = pending.value
  if (!intent || submitBusy.value) return
  submitBusy.value = true
  error.value = ''
  try {
    const accepted = await replaySubmission<Receipt>(intent.body, intent.key, intent.deployment)
    if (!matchesReceipt(accepted, intent)) {
      error.value = '重放回执与原请求不一致。'
      return
    }
    await finishAccepted(accepted, intent)
  } catch (failure) {
    if (failure instanceof ApiError && failure.status >= 400 && failure.status < 500 && failure.status !== 409) {
      forgetPending(intent)
    }
    error.value = message(failure)
  } finally {
    submitBusy.value = false
  }
}

function discardPending() {
  if (pending.value) forgetPending(pending.value)
}

async function loadRecentBatches() {
  try {
    const res = await get<Page<BatchSummary>>('/batches?limit=15')
    recentBatches.value = res.items
  } catch {
    // 批次列表非阻塞展示
  }
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const [health, acctPage, platPage] = await Promise.all([
      get<{ deployment_id: string }>('/system/health'),
      get<Page<Account>>('/accounts?view=summary'),
      get<Page<Platform>>('/platforms'),
    ])
    deploymentId.value = health.deployment_id
    pending.value = restoreSubmission(health.deployment_id, BAIDU_PENDING_PREFIX)
    accounts.value = acctPage.items
    baiduPlatform.value = platPage.items.find(item => item.id === 'baidu')
    if (!accountId.value && readyBaiduAccounts.value.length) {
      accountId.value = readyBaiduAccounts.value[0].id
    }
    await loadRecentBatches()
  } catch (failure) {
    error.value = message(failure)
  } finally {
    loading.value = false
  }
}

onMounted(load)
</script>
<template>
  <header class="page-head">
    <div>
      <h1>百度网盘手动上传</h1>
      <p>直接选择本机文件或文件夹上传到百度网盘任意目录，不在原目录写入 upload.yaml，也不复制大文件副本</p>
    </div>
    <ElButton :disabled="submitBusy" @click="resetDraft">新建草稿</ElButton>
  </header>

  <section v-if="pending" class="panel" role="region" aria-label="待核查原提交">
    <h2>检测到上次未确认的提交请求</h2>
    <p>原请求键：<code>{{ pending.key }}</code> · 作品 <code>{{ shortId(pending.workId) }}</code></p>
    <p class="muted">请先按原键查回是否已被服务端受理，或使用原请求键安全重放，避免重复建单。</p>
    <div class="row">
      <ElButton type="primary" :loading="submitBusy" @click="queryPendingReceipt">按原键查回结果</ElButton>
      <ElButton :disabled="submitBusy" @click="replayPending">按原请求重放</ElButton>
      <ElButton :disabled="submitBusy" @click="discardPending">已知悉，清除提示</ElButton>
    </div>
  </section>

  <p v-if="error" class="notice error" role="alert">{{ error }}</p>
  <p v-if="submittedReceipt?.batch_id" class="notice" role="status">
    原请求已受理。
    <RouterLink :to="detailPath('batches', submittedReceipt.batch_id)">
      查看批次 {{ shortId(submittedReceipt.batch_id) }}
    </RouterLink>
  </p>
  <p v-if="baiduPlatform && !baiduPlatform.enabled" class="notice">
    百度网盘引擎尚未就绪（{{ baiduPlatform.reason || '未配置' }}），请先在设置页核对引擎配置。
  </p>
  <p v-if="!loading && !readyBaiduAccounts.length" class="notice">
    尚无可用的百度网盘账号。请先前往 <RouterLink :to="pageLocation('/accounts')">账号页</RouterLink> 扫码登录。
  </p>

  <section class="panel">
    <h2>1. 选择本机文件或文件夹</h2>
    <div class="row" style="margin-bottom: 12px">
      <ElButton :disabled="pickerBusy || submitBusy" @click="pickFolder">选择文件夹</ElButton>
      <ElButton :disabled="pickerBusy || submitBusy" @click="pickFiles">选择文件（可多选）</ElButton>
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
    <h2>2. 选择百度账号与网盘目标父目录</h2>
    <div class="filters">
      <label class="field">
        百度网盘账号
        <select v-model="accountId" :disabled="submitBusy">
          <option value="">请选择账号</option>
          <option
            v-for="acct in baiduAccounts"
            :key="acct.id"
            :value="acct.id"
            :disabled="!acct.enabled || acct.availability !== 'ready'"
          >
            {{ acct.display_name }}（UID {{ acct.remote_user_id }} · {{ acct.availability === 'ready' ? '可用' : '不可用' }}）
          </option>
        </select>
      </label>
      <label class="field">
        网盘目标父目录
        <input
          v-model="remoteDirectory"
          :disabled="submitBusy"
          placeholder="/备份"
          @input="invalidatePreview"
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
        :disabled="!accountId || browserBusy || submitBusy"
        @click="browseRemote(remoteDirectory.trim() || '/')"
      >
        浏览网盘目录
      </ElButton>
      <template v-if="recentDirs.length">
        <span class="muted">最近目录：</span>
        <ElButton
          v-for="dir in recentDirs"
          :key="dir"
          size="small"
          :disabled="submitBusy"
          @click="chooseRemoteDir(dir)"
        >
          {{ dir }}
        </ElButton>
      </template>
    </div>

    <div v-if="browserOpen" class="panel" style="margin-top: 12px; background: #f8fafc">
      <div class="row" style="justify-content: space-between; margin-bottom: 8px">
        <strong>远端目录：<code>{{ browserDir }}</code></strong>
        <div class="row">
          <ElButton size="small" :disabled="browserDir === '/' || browserBusy" @click="browseRemote(parentRemoteDir(browserDir))">上级目录</ElButton>
          <ElButton size="small" type="primary" @click="chooseRemoteDir(browserDir)">选中当前目录</ElButton>
          <ElButton size="small" @click="browserOpen = false">关闭</ElButton>
        </div>
      </div>
      <p v-if="browserError" class="notice error" role="alert">{{ browserError }}</p>
      <p v-else-if="browserBusy" class="muted" role="status">正在读取网盘目录…</p>
      <ul v-else-if="browserItems.length">
        <li v-for="entry in browserItems" :key="entry.path" style="margin-bottom: 4px">
          <ElButton size="small" @click="browseRemote(entry.path)">📁 {{ entry.server_filename || entry.path }}</ElButton>
        </li>
      </ul>
      <p v-else class="muted">该目录下暂无子文件夹</p>
    </div>

    <div class="row" style="margin-top: 14px">
      <ElButton
        type="primary"
        :loading="previewBusy"
        :disabled="!deploymentId || !accountId || !selectedPaths.length || submitBusy"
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
            <tr v-for="d in preview.directories" :key="d.directory_id">
              <td><code>{{ d.relative_path }}</code></td>
              <td><code>{{ d.remote_path }}</code></td>
              <td>{{ d.is_empty ? '空目录（保留）' : '目录' }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </details>

    <details v-if="preview.files.length" open style="margin-top: 10px">
      <summary>待上传文件（{{ preview.files.length }}）</summary>
      <div class="table-scroll">
        <table>
          <thead><tr><th>本地相对路径</th><th>目标网盘路径</th><th>大小</th></tr></thead>
          <tbody>
            <tr v-for="f in preview.files" :key="f.asset_id">
              <td><code>{{ f.relative_path }}</code></td>
              <td><code>{{ f.remote_path }}</code></td>
              <td>{{ f.is_zero_byte ? '0 B（空文件）' : formatBytes(f.size) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </details>

    <div class="row" style="margin-top: 16px">
      <ElButton type="primary" :loading="submitBusy" :disabled="!deploymentId" @click="confirmSubmit">
        确认冻结清单并提交上传
      </ElButton>
      <span class="muted">提交后将冻结为不可变受理批次，单账号并发 1 串行执行</span>
    </div>
  </section>

  <section class="panel">
    <h2>最近上传批次</h2>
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
