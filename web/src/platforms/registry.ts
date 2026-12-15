import { defineAsyncComponent, type Component } from 'vue'

interface PlatformModule {
  id: string
  name: string
  icon: string
  idLabel?: string
  login?: Component
  result?: Component
}

export const registry: Record<string, PlatformModule> = {
  bilibili: {
    id: 'bilibili', name: 'Bilibili', icon: 'B', idLabel: 'MID',
    login: defineAsyncComponent(() => import('./bilibili/Login.vue')),
    result: defineAsyncComponent(() => import('./bilibili/Result.vue')),
  },
  baidu: {
    id: 'baidu', name: '百度网盘', icon: '百', idLabel: 'UID',
    login: defineAsyncComponent(() => import('./baidu/Login.vue')),
    result: defineAsyncComponent(() => import('./baidu/Result.vue')),
  },
  fake: { id: 'fake', name: '模拟平台', icon: 'F', idLabel: 'ID' },
}

export const platformName = (id: string) => registry[id]?.name ?? id
export const platformIdLabel = (id: string) => registry[id]?.idLabel ?? 'ID'
export const platformReason = (code: string | null | undefined) => ({
  engine_not_configured: '尚未配置上传引擎',
  engine_unavailable: '引擎暂不可用，正在等待自动恢复',
  engine_incompatible: '引擎能力或版本不匹配',
  engine_interaction_incompatible: '该引擎不支持面板扫码',
  execution_not_implemented: '当前引擎不支持受监督执行',
  upload_not_open: '当前部署尚未开放普通投稿',
}[code ?? ''] ?? code ?? '')
