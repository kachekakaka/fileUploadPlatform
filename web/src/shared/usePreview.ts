import { computed, onUnmounted, ref } from 'vue'
import { advanced, type PreviewOptions, type Progress } from '../api/preview'

export function usePreview(draft = false) {
  const previewBusy = ref(false)
  const visible = ref(false)
  const stalled = ref(false)
  const latest = ref<Progress>()
  let controller: AbortController | undefined
  let showTimer: number
  let idleTimer: number

  const progressText = computed(() => {
    if (!visible.value) return ''
    const step = latest.value
    let text = '正在等待预览'
    switch (step?.phase) {
      case 'scan': text = `正在扫描，已发现 ${step.found} 项，已初检 ${step.done} 项`; break
      case 'manifest': text = draft ? '正在生成预览清单' : '正在读取清单'; break
      case 'files': text = `正在检查文件，已完成 ${step.done} / ${step.total}`; break
      case 'directories': text = `正在核对目录，已检查 ${step.done} 项`; break
      case 'finalize': text = '正在整理预览结果'; break
    }
    if (!stalled.value) return text
    return step ? `已有 20 秒未收到新进度，仍在等待。上次显示“${text}”` : '已等待 20 秒，尚未收到预览进度。'
  })

  function reset() {
    window.clearTimeout(showTimer)
    window.clearTimeout(idleTimer)
    controller = undefined
    latest.value = undefined
    visible.value = stalled.value = previewBusy.value = false
  }

  function cancelPreview() {
    if (!controller) return
    controller.abort()
    reset()
  }
  onUnmounted(cancelPreview)

  function restartIdleTimer() {
    stalled.value = false
    window.clearTimeout(idleTimer)
    idleTimer = window.setTimeout(() => { stalled.value = true }, 20_000)
  }

  async function runPreview<T>(
    request: (options: PreviewOptions) => Promise<T>,
    success: (value: T) => void, failure: (reason: unknown) => void,
  ) {
    cancelPreview()
    controller = new AbortController()
    const { signal } = controller
    previewBusy.value = true
    showTimer = window.setTimeout(() => { visible.value = true }, 500)
    restartIdleTimer()
    try {
      const value = await request({
        signal,
        progress(step) {
          if (signal.aborted || !advanced(latest.value, step)) return
          latest.value = step
          restartIdleTimer()
        },
      })
      if (!signal.aborted) success(value)
    } catch (reason) {
      if (!signal.aborted) failure(reason)
    } finally {
      if (!signal.aborted) reset()
    }
  }
  return { previewBusy, progressText, stalled, runPreview, cancelPreview }
}
