<script setup lang="ts">
import type { Manifest } from '../../api/types'
import { computed } from 'vue'
import { platformName } from '../../platforms/registry'
const props = defineProps<{ manifest: Manifest }>()
const videos = computed(() => new Map((props.manifest.assets.videos ?? []).map(video => {
  const filename = video.path.split(/[\\/]/).pop() || video.path
  const dot = filename.lastIndexOf('.')
  const stem = dot > 0 && dot < filename.length - 1 ? filename.slice(0, dot) : filename
  return [video.id, { path: video.path, title: video.metadata?.title ?? stem }]
})))
const unitModeLabel = (mode: string) => ({
  multipart: '合并为多 P 稿件',
  independent: '按视频分别投稿',
  file_set: '通用文件与目录集（file_set）',
}[mode] ?? mode)
</script>
<template>
  <section>
    <h3>{{ manifest.work.title || manifest.work.id }}</h3>
    <p v-if="manifest.work.collection_name">合集：{{ manifest.work.collection_name }}</p>
    <ul>
      <li v-for="unit in manifest.upload_units" :key="unit.id">
        <strong>{{ unit.id }}</strong> · {{ unitModeLabel(unit.mode) }}
        <ol v-if="unit.videos?.length"><li v-for="video in unit.videos" :key="video">
          {{ videos.get(video)?.path ?? video }}
          <span v-if="unit.mode === 'multipart'"> · {{ videos.get(video)?.title }}</span>
        </li></ol>
        <p v-if="unit.mode === 'file_set'" class="muted">
          {{ unit.files?.length ?? 0 }} 个文件 · {{ unit.directories?.length ?? 0 }} 个显式目录
        </p>
        <p v-for="target in unit.targets" :key="`${target.platform}:${target.account}:${target.enabled}`">
          {{ platformName(target.platform) }} · {{ target.account }} · {{ target.enabled ? '启用' : '关闭' }}
        </p>
      </li>
    </ul>
    <details><summary>查看完整投稿配置</summary><pre>{{ JSON.stringify(manifest, null, 2) }}</pre></details>
  </section>
</template>
