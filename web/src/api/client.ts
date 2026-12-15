import { ref } from 'vue'
import { embeddedDeployment, embedPrefix, initialBindingError } from '../embed/context'
import type { BatchProgress } from './types'

const prefix = '/api/v1'
const deploymentHeader = 'X-Upload-Platform-Deployment'
const embedded = Boolean(embedPrefix)
export const bindingError = ref(initialBindingError)
let csrf: Promise<string> | undefined

export class ApiError extends Error {
  constructor(public status: number, public code: string, message: string, public deploymentConfirmed = false) {
    super(message)
  }
}

async function send(path: string, options: RequestInit = {}) {
  const headers = new Headers(options.headers)
  if (embedded) {
    if (!embeddedDeployment || bindingError.value) throw new ApiError(409, 'binding', bindingError.value)
    if (headers.has(deploymentHeader) && headers.get(deploymentHeader) !== embeddedDeployment) {
      throw new ApiError(409, 'binding', '原请求属于其他上传部署，请核对原单')
    }
    headers.set(deploymentHeader, embeddedDeployment)
  }
  let response: Response
  try {
    response = await fetch(prefix + path, { ...options, headers, cache: 'no-store', credentials: 'omit' })
  } catch {
    throw new ApiError(0, 'network_error', '连接上传平台失败。请检查服务是否还在运行。')
  }
  const expected = headers.get(deploymentHeader)
  const bound = response.headers.get(deploymentHeader)
  if (!response.ok) {
    const body = await response.json().catch(() => ({}))
    if (embedded && body.code === 'binding') bindingError.value = body.message
    throw new ApiError(response.status, body.code ?? 'http_error',
      body.message ?? `请求失败（${response.status}）`, !!expected && bound === expected)
  }
  if (expected && bound !== expected) {
    if (embedded) {
      bindingError.value = '上传平台未确认此 MuMu 工作区的部署编号'
      throw new ApiError(409, 'binding', bindingError.value)
    }
    throw new ApiError(409, 'binding', '上传平台未确认原部署，请核对原单')
  }
  return response
}

async function request<T>(path: string, options?: RequestInit): Promise<T> {
  return (await send(path, options)).json()
}

export async function batchProgress(id: string, signal: AbortSignal, deployment?: string) {
  const response = await send('/dashboard/batches/' + encodeURIComponent(id), {
    signal, headers: deployment ? { [deploymentHeader]: deployment } : {},
  })
  const bound = response.headers.get(deploymentHeader)
  if (!bound) throw new ApiError(409, 'binding', '上传平台未确认原部署，请核对原单')
  const data: BatchProgress = await response.json()
  return { data, deployment: bound }
}

export function get<T>(path: string, signal?: AbortSignal, deployment?: string) {
  return request<T>(path, { signal, headers: deployment ? { [deploymentHeader]: deployment } : {} })
}

function session() {
  csrf ??= get<{ csrf_token: string }>('/dashboard/session')
    .then(value => value.csrf_token)
    .catch(error => { csrf = undefined; throw error })
  return csrf
}

export async function managedResponse(
  path: string, body: object, method = 'POST', key: string = crypto.randomUUID(), deployment?: string,
  signal?: AbortSignal,
) {
  const payload = JSON.stringify(body)
  for (let attempt = 0; ; attempt++) {
    const token = await session()
    signal?.throwIfAborted()
    try {
      return await send(path, {
        method,
        signal,
        body: payload,
        headers: {
          'Content-Type': 'application/json',
          'Idempotency-Key': key,
          'X-Upload-Platform-CSRF': token,
          ...(deployment ? { [deploymentHeader]: deployment } : {}),
        },
      })
    } catch (error) {
      if (signal?.aborted || attempt || !(error instanceof ApiError) || error.status !== 403) throw error
      csrf = undefined
    }
  }
}

export async function manage<T>(
  path: string, body: object, method = 'POST', key?: string, deployment?: string,
): Promise<T> {
  return (await managedResponse(path, body, method, key, deployment)).json()
}

export function replaySubmission<T>(body: string, key: string, deployment: string) {
  const headers = new Headers({ 'Content-Type': 'application/json' })
  headers.set(deploymentHeader, deployment)
  headers.set('Idempotency-Key', key)
  return request<T>('/submissions', { method: 'POST', headers, body })
}

export function receipt<T>(key: string, deployment: string) {
  return request<T>('/submissions/result', {
    headers: { 'Idempotency-Key': key, [deploymentHeader]: deployment },
  })
}

export function eventStream(task: string, after: number) {
  return new EventSource(boundResource(`${prefix}/tasks/${task}/events/stream?after_sequence=${after}`))
}

export function boundResource(path: string) {
  if (!embedded) return path
  if (!embeddedDeployment || bindingError.value) throw new ApiError(409, 'binding', bindingError.value)
  const url = new URL(path, location.origin)
  url.searchParams.set('deployment', embeddedDeployment)
  return url.pathname + url.search
}
