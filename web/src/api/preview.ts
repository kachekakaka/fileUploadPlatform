import { ApiError, managedResponse } from './client'

const phases = ['scan', 'manifest', 'files', 'directories', 'finalize'] as const
export interface Progress {
  phase: typeof phases[number]
  done?: number
  found?: number
  total?: number
}

export interface PreviewOptions {
  signal: AbortSignal
  progress: (value: Progress) => void
}

export function advanced(previous: Progress | undefined, next: Progress) {
  if (!previous || previous.phase !== next.phase) {
    return !previous || phases.indexOf(next.phase) > phases.indexOf(previous.phase)
  }
  const done = (next.done ?? 0) - (previous.done ?? 0)
  const found = (next.found ?? 0) - (previous.found ?? 0)
  return done >= 0 && found >= 0 && (done > 0 || found > 0)
}

function interrupted() {
  return new ApiError(0, 'preview_interrupted', '预览连接中断，本次未提交上传。请重新预览。')
}

function validProgress(step: Progress) {
  if (!phases.includes(step.phase)) return false
  if (step.phase === 'manifest' || step.phase === 'finalize') return true
  if (step.done == null || !Number.isSafeInteger(step.done) || step.done < 0) return false
  if (step.phase === 'directories') return true
  const limit = step.phase === 'scan' ? step.found : step.total
  return limit != null && Number.isSafeInteger(limit) && step.done <= limit
}

export async function previewRequest<T>(
  path: string, body: object, deployment: string, { signal, progress }: PreviewOptions,
): Promise<T> {
  const response = await managedResponse(path + '?progress=1', body, 'POST', undefined, deployment, signal)
  const mime = response.headers.get('content-type')?.split(';')[0].trim()
  if (mime === 'application/json') return response.json().catch(() => { throw interrupted() })
  if (mime !== 'application/x-ndjson' || !response.body) throw interrupted()

  const reader = response.body.pipeThrough(new TextDecoderStream('utf-8', { fatal: true })).getReader()
  let remainder = ''
  let result: T | undefined
  let failure: ApiError | undefined
  try {
    while (true) {
      const { value, done } = await reader.read()
      if (done) break
      const lines = value.split('\n')
      lines[0] = remainder + lines[0]
      remainder = lines.pop()!
      for (const line of lines) {
        if (!line.trim()) continue
        if (result !== undefined || failure) throw interrupted()
        const event = JSON.parse(line)
        if (event.type === 'progress' && validProgress(event)) {
          progress(event)
        } else if (event.type === 'error' && event.error?.code && event.error.message) {
          failure = new ApiError(event.status, event.error.code, event.error.message)
        } else if (event.type === 'result' && event.data?.preview_id && event.data.config_version) {
          result = event.data
        } else {
          throw interrupted()
        }
      }
    }
  } catch (error) {
    void reader.cancel().catch(() => {})
    if (error instanceof ApiError || signal.aborted) throw error
    throw interrupted()
  } finally {
    reader.releaseLock()
  }
  if (remainder.trim()) throw interrupted()
  if (failure) throw failure
  if (!result) throw interrupted()
  return result
}
