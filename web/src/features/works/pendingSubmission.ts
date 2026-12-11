import type { Preview, Receipt } from '../../api/types'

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

export function saveSubmission(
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

export function restoreSubmission(deployment: string, prefixOverride = prefix): PendingSubmission | undefined {
  if (!uuid.test(deployment)) return
  for (let index = 0; index < localStorage.length; index++) {
    const name = localStorage.key(index)
    if (!name?.startsWith(prefixOverride)) continue
    const key = name.slice(prefixOverride.length)
    if (!uuid.test(key)) continue
    try {
      const intent: PendingSubmission = JSON.parse(localStorage.getItem(name) ?? 'null')
      if (intent?.key === key && intent.deployment === deployment && uuid.test(intent.workId) &&
          revision.test(intent.configVersion) && typeof intent.body === 'string' &&
          uuid.test(JSON.parse(intent.body)?.preview_id)) return intent
    } catch { continue }
  }
}

export function forgetSubmission(intent: PendingSubmission, prefixOverride = prefix) {
  localStorage.removeItem(prefixOverride + intent.key)
}

export function matchesReceipt(value: Receipt, intent: PendingSubmission) {
  const hasTasks = Array.isArray(value?.task_ids) && value.task_ids.every(id => uuid.test(id))
  const hasDirs = Array.isArray(value?.directory_operation_ids) &&
    value.directory_operation_ids.every(id => uuid.test(id))
  const nonEmpty = (value?.task_ids?.length ?? 0) > 0 || (value?.directory_operation_ids?.length ?? 0) > 0
  return value?.status === 'accepted' && value.work_id === intent.workId &&
    value.config_version === intent.configVersion && hasTasks &&
    (value.directory_operation_ids == null || hasDirs) && nonEmpty
}
