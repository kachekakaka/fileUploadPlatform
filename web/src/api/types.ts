export interface Page<T> { items: T[]; next_cursor?: string | null }
export interface Platform {
  id: string
  implemented: boolean
  configured: boolean
  enabled: boolean
  reason: string | null
  available_accounts: number
  engine_build: string | null
  capabilities: {
    login: boolean
    login_reason?: string | null
    multipart: boolean
    remote_query: boolean
    file_set?: boolean
    empty_dir?: boolean
    zero_byte?: boolean
    conflict_fail?: boolean
    remote_directory_browse?: boolean
    auth_routes?: string[]
    verified_execution?: boolean
  }
}
export interface AccountPreferences {
  default_remote_directory?: string
  default_remote_directory_id?: string | null
  recent_remote_directories?: string[]
  vip_type?: number
}
export interface Account {
  id: string; platform: string; display_name: string; reference: string
  remote_user_id: string | null; enabled: boolean; availability: string; block_reasons: string[]
  preferences?: AccountPreferences | null
}
export interface LoginChallenge {
  kind?: 'qr' | 'oauth_url'
  image_path?: string | null
  auth_url?: string | null
  challenge_id: string
  deadline_at: string
}
export interface Login {
  session_id: string; platform?: 'bilibili' | 'baidu' | 'gdrive'; account_id: string | null; phase: string
  outcome: string | null; revision: number
  challenge: LoginChallenge | null
  can_cancel: boolean; can_resume: boolean; can_retry: boolean
  account_summary: Account | null; error: { code?: string; message: string } | null
}
export interface Target { platform: string; account: string; enabled: boolean; options: Record<string, unknown> }
export interface Manifest {
  version?: number
  work: { id: string; title?: string; ready: boolean; collection_name?: string }
  assets: Record<string, { id: string; path: string; metadata?: { title?: string } }[]>
  upload_units: {
    id: string
    mode: string
    videos?: string[]
    files?: { asset: string; relative_path: string }[]
    directories?: { id: string; relative_path: string }[]
    targets: Target[]
  }[]
}
export interface Work {
  collection_counts?: Record<string, number>
  id: string; manifest: Manifest; directory: string; manifest_path?: string
  config_version?: string; source?: { application: string; kind?: string }
  created_at: number; status: string; counts: Record<string, number>
}
export interface Preview {
  preview_id: string; work_id: string; config_version: string; expires_at: string
  manifest: Manifest; warnings: string[]
}
export interface WorkPreview extends Preview {
  has_enabled_targets: boolean
}
export interface Receipt {
  work_id: string
  task_ids: string[]
  status: 'accepted'
  config_version: string
  batch_id?: string
  directory_operation_ids?: string[]
  owned_task_ids?: string[]
  referenced_task_ids?: string[]
  owned_directory_operation_ids?: string[]
  referenced_directory_operation_ids?: string[]
}
export interface DirectoryOperation {
  id: string
  work_id: string
  unit_id: string
  target_id: string
  ledger_id: string
  account_id: string
  parent_operation_id?: string | null
  previous_operation_id?: string | null
  submission_round: number
  logical_id: string
  remote_path: string
  status: string
  result_source?: string | null
  remote_fs_id?: string | null
  blocked_reason?: string | null
  last_observation?: Record<string, unknown> | null
  version: number
  execution_type: string
  scheduled_at: number
  next_attempt_at: number
  attempt_count: number
  cancel_requested_at?: number | null
  created_at: number
  updated_at: number
  completed_at?: number | null
  available_actions?: Record<string, { allowed: boolean; reason: string | null }>
}
export interface BatchMember {
  id: string
  batch_id: string
  member_kind: 'task' | 'directory_operation'
  task_id?: string | null
  directory_operation_id?: string | null
  ownership: 'owned' | 'referenced_terminal'
  position: number
}
export interface BatchDetail {
  id: string
  work_id: string
  root_id: string
  config_version?: string | null
  kind: 'file_set' | 'mixed'
  execution_type: 'immediate' | 'scheduled'
  created_at: number
  status: string
  counts: Record<string, number>
  members: BatchMember[]
  tasks: Task[]
  directory_operations: DirectoryOperation[]
}
export interface BatchSummary {
  id: string
  work_id: string
  title?: string | null
  kind: string
  execution_type: string
  created_at: number
  status: string
  counts: Record<string, number>
  task_count: number
  directory_count: number
}

export type ProgressDirectory = Pick<DirectoryOperation,
  'id' | 'remote_path' | 'status' | 'result_source' | 'remote_fs_id' | 'blocked_reason' |
  'last_observation' | 'version' | 'cancel_requested_at'> & { ownership: BatchMember['ownership'] }
export type BatchProgress = Pick<BatchDetail, 'id' | 'work_id' | 'kind' | 'created_at' | 'status' | 'counts'> & {
  waiting_accounts?: (Pick<Account, 'id' | 'platform' | 'display_name' | 'enabled' | 'block_reasons'> & { count: number })[]
  tasks: Array<Pick<Task, 'id' | 'status' | 'created_at'> & {
    ownership: BatchMember['ownership']
    remote_path: string | null
    title: string | null
    blocked_reason: string | null
  }>
  directory_operations: ProgressDirectory[]
}
export interface RemoteDirectoryItem {
  fs_id: number | string
  path: string
  server_filename: string
  size: number
  isdir: number
  category?: number
  md5?: string | null
  server_ctime?: number
  server_mtime?: number
  writable?: boolean | null
}
export interface RemoteDirectoryListing {
  dir: string
  parent_id?: string | null
  items: RemoteDirectoryItem[]
  next_page_token?: string | null
}
export interface DraftFileItem {
  asset_id: string
  relative_path: string
  remote_path: string
  size: number
  is_zero_byte: boolean
}
export interface DraftDirectoryItem {
  directory_id: string
  relative_path: string
  remote_path: string
  is_empty: boolean
}
export interface DraftSummary {
  file_count: number
  directory_count: number
  empty_directory_count: number
  zero_byte_count: number
  total_bytes: number
}
export interface DraftPreviewResponse {
  draft_id: string
  work_id: string
  preview_id: string
  config_version: string
  expires_at: string
  asset_root: string
  remote_directory: string
  remote_directory_id?: string | null
  account_id: string
  summary: DraftSummary
  files: DraftFileItem[]
  directories: DraftDirectoryItem[]
  warnings: string[]
}
export interface Snapshot {
  target: Target; metadata?: { title?: string; description?: string }
  parts?: { video_id: string; title: string }[]; assets: { relative_path: string; role: string }[]
  directory: string; remote_path?: string; blocked_reason?: string; item_key?: string
  manifest?: Manifest; config_version?: string; manifest_path?: string
}
interface BilibiliProgress {
  phase: string; details?: { code?: number } | null
}
export interface Task {
  collection?: { name: string; state: string; notice?: string; error?: string; season_id?: number; bvid?: string; aid?: number } | null
  id: string; status: string; work_id: string; account_id: string; snapshot: Snapshot
  parent_directory_operation_id?: string | null
  version: number; submission_round: number; attempt_count: number; created_at: number
  scheduled_at: number; next_attempt_at: number; execution_type: string
  available_actions?: Record<string, { allowed: boolean; reason: string | null; confirmation_sequence?: number }>
  receipt?: Record<string, unknown> | null
  evidence_ref?: string
  attempt?: {
    result?: { history?: BilibiliProgress[] } | null
    execution?: { observed_events?: Record<string, BilibiliProgress> }
  } | null
}
export interface TaskEvent {
  id: string; sequence: number; type: string; created_at: number; payload: Record<string, unknown>
}
export interface TaskEventPage {
  items: TaskEvent[]; next_sequence: number; earliest_sequence?: number | null; has_more: boolean
}
export interface Overview {
  version: string; api: string; database: string; data_directory: string
  workers: { id: string; pid: number; heartbeat_at: number; active: boolean }[]
  worker_active: boolean; accounts: number; terminal_tasks: number
  task_counts: Record<string, number>; recent_tasks: Task[]; incidents: Task[]
  platforms: Platform[]
}
export interface ScheduleConfig {
  parent_directory: string; kind: 'daily' | 'weekly'; timezone: string; local_time: string
  weekday: number | null; enabled: boolean
}
export interface RunSummary {
  discovered: number; created_tasks: number; reused_tasks: number; skipped: number
  failed: number; error: string | null
}
export interface Schedule {
  id: string; config: ScheduleConfig; version: number; enabled: boolean; next_fire_at: number | null
  recent_run: (RunSummary & { id: string; planned_at: number; status: string }) | null
}
