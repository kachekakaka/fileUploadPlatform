import { onBeforeUnmount, reactive, ref } from 'vue'
import { ApiError, receipt, replaySubmission } from '../../api/client'
import type { Preview, Receipt } from '../../api/types'
import { message } from '../../shared/display'

const prefix = 'upload-platform.submission.v1.'
const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/
const revision = /^[0-9a-f]{64}$/

export interface PendingSubmission {
  key: string
  deployment: string
  workId: string
  configVersion: string
  body: string
}

function saveSubmission(
  preview: Pick<Preview, 'preview_id' | 'work_id' | 'config_version'>,
  deployment: string,
  source: { application: string; kind: string } = { application: 'dashboard', kind: 'local_import' },
  prefixOverride = prefix,
): PendingSubmission {
  const intent = {
    key: crypto.randomUUID(),
    deployment,
    workId: preview.work_id,
    configVersion: preview.config_version,
    body: JSON.stringify({
      preview_id: preview.preview_id,
      execution: { type: 'immediate' },
      source,
    }),
  }
  localStorage.setItem(prefixOverride + intent.key, JSON.stringify(intent))
  return intent
}

function restoreSubmissions(deployment: string, prefixOverride: string) {
  const records: PendingSubmission[] = []
  if (!uuid.test(deployment)) return records
  for (let index = 0; index < localStorage.length; index++) {
    const name = localStorage.key(index)
    if (!name?.startsWith(prefixOverride)) continue
    const key = name.slice(prefixOverride.length)
    if (!uuid.test(key)) continue
    try {
      const intent: PendingSubmission = JSON.parse(localStorage.getItem(name) ?? 'null')
      if (intent?.key === key && intent.deployment === deployment && uuid.test(intent.workId) &&
          revision.test(intent.configVersion) && typeof intent.body === 'string' &&
          uuid.test(JSON.parse(intent.body)?.preview_id)) records.push(intent)
    } catch { continue }
  }
  return records
}

function matchesReceipt(value: Receipt, intent: PendingSubmission) {
  const hasTasks = Array.isArray(value?.task_ids) && value.task_ids.every(id => uuid.test(id))
  const hasDirs = Array.isArray(value?.directory_operation_ids) &&
    value.directory_operation_ids.every(id => uuid.test(id))
  const nonEmpty = (value?.task_ids?.length ?? 0) > 0 || (value?.directory_operation_ids?.length ?? 0) > 0
  return value?.status === 'accepted' && value.work_id === intent.workId &&
    value.config_version === intent.configVersion && hasTasks &&
    (value.directory_operation_ids == null || hasDirs) && nonEmpty
}

// 只用于首次发送。查回或重放时失败，不足以否定先前的请求已经受理。
const refusals = new Set([
  'preview_expired', 'version_conflict', 'invalid_account', 'account_disabled', 'no_targets',
  'invalid_path', 'invalid_manifest', 'invalid_request', 'duplicate_target', 'invalid_metadata',
  'engine_not_configured', 'engine_incompatible', 'batch_reuse_inflight_blocked', 'UNSUPPORTED_OPTION',
])

export interface SubmissionEntry {
  intent: PendingSubmission
  previewId: string
  busy: boolean
  error: string
  result?: Receipt
}

export function useSubmissions(storagePrefix = prefix) {
  const entries = ref<SubmissionEntry[]>([])
  let active = true
  onBeforeUnmount(() => { active = false })

  function add(intent: PendingSubmission) {
    const entry: SubmissionEntry = reactive({ intent, previewId: JSON.parse(intent.body).preview_id, busy: false, error: '' })
    entries.value.unshift(entry)
    return entry
  }

  function restore(deployment: string) {
    entries.value = entries.value.filter(row => row.intent.deployment === deployment)
    const keys = new Set(entries.value.map(row => row.intent.key))
    for (const intent of restoreSubmissions(deployment, storagePrefix)) {
      if (!keys.has(intent.key)) add(intent)
    }
  }

  function start(
    preview: Pick<Preview, 'preview_id' | 'work_id' | 'config_version'>,
    deployment: string, source?: { application: string; kind: string },
  ) {
    return add(saveSubmission(preview, deployment, source, storagePrefix))
  }

  function forget(entry: SubmissionEntry) {
    try {
      localStorage.removeItem(storagePrefix + entry.intent.key)
      return true
    } catch {
      entry.error = '浏览器无法移除本地记录，请保留原请求键。'
      return false
    }
  }

  function dismiss(entry: SubmissionEntry) {
    if (!entry.busy && forget(entry)) entries.value = entries.value.filter(row => row !== entry)
  }

  async function send(entry: SubmissionEntry, action: 'first' | 'lookup' | 'retry') {
    if (entry.busy || entry.result) return
    const intent = entry.intent
    entry.busy = true
    entry.error = ''
    try {
      const value = action === 'lookup' ? await receipt<Receipt>(intent.key, intent.deployment)
        : await replaySubmission<Receipt>(intent.body, intent.key, intent.deployment)
      if (!matchesReceipt(value, intent)) throw new Error('回执与原请求不一致，请按原键核对。')
      if (!active || !entries.value.includes(entry)) return
      entry.result = value
      forget(entry)
      return value
    } catch (failure) {
      if (failure instanceof ApiError && failure.code === 'binding') throw failure
      if (action === 'first' && failure instanceof ApiError && failure.deploymentConfirmed &&
          failure.status >= 400 && failure.status < 500 && refusals.has(failure.code)) {
        if (forget(entry)) entries.value = entries.value.filter(row => row !== entry)
        throw failure
      }
      entry.error = action === 'lookup' && failure instanceof ApiError && failure.deploymentConfirmed &&
        failure.code === 'submission_not_found'
        ? '尚未查到回执。请保留原请求，确认仍需提交时可按原键重试。' : message(failure)
    } finally {
      entry.busy = false
    }
  }

  return { entries, restore, start, send, dismiss }
}
