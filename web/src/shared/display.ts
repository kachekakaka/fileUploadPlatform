export const states: Record<string, string> = {
  WAITING_DEPENDENCY: '等待父目录', BLOCKED: '依赖阻塞',
  QUEUED: '等待执行', CLAIMED: '领取中', VALIDATING: '校验中', RUNNING: '执行中',
  RETRY_WAIT: '等待重试', RECOVERY_PENDING: '等待恢复', UNCERTAIN: '结果待核验',
  SUCCEEDED: '已成功', FAILED: '失败', CANCELLED: '已取消', EXPIRED: '已过期',
  NOT_SUBMITTED: '未提交', NEEDS_ATTENTION: '待核验', IN_PROGRESS: '进行中',
  COMPLETED: '派发完成', COMPLETED_WITH_ERRORS: '派发有错误', DISPATCHING: '派发中',
  PENDING: '待派发', SKIPPED: '已跳过', PARTIAL_SUCCESS: '部分成功',
  FINISHED_WITHOUT_SUCCESS: '已结束（未成功）',
}
export const state = (value: string) => states[value] ?? value
export const dirResultSource = (value?: string | null) => ({
  created: '本次新建',
  already_exists_dir: '已存在且可用',
  manual: '人工核验',
}[value ?? ''] ?? value ?? '—')
export const formatBytes = (value?: number | null) => {
  if (value == null || !Number.isFinite(value)) return '—'
  if (value < 1024) return `${value} B`
  const units = ['KB', 'MB', 'GB', 'TB']
  let size = value / 1024
  let idx = 0
  while (size >= 1024 && idx < units.length - 1) {
    size /= 1024
    idx += 1
  }
  return `${size.toFixed(size >= 100 ? 0 : 1)} ${units[idx]}`
}
const collectionStates: Record<string, string> = { awaiting_upload: '等待投稿', pending: '待归集',
  joined: '已加入', failed: '归集失败', uncertain: '归集待核对', needs_id: '待核对稿件编号' }
export const collectionState = (value: string) => collectionStates[value] ?? value
export const collectionCounts = (counts: Record<string, number>) =>
  Object.entries(counts).map(([key, count]) => collectionState(key) + ' ' + count).join('，')
export const date = (value?: number | null) => value == null ? '—' :
  new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'medium' })
    .format(new Date(value * 1000))
export const message = (error: unknown) => error instanceof Error ? error.message : String(error)
export const shortId = (value: string) => value.slice(0, 8)
