<script setup lang="ts">
import type { Manifest } from '../../api/types'
import { computed } from 'vue'
import { platformName } from '../../platforms/registry'
const props = defineProps<{ manifest: Manifest }>()
const videos = computed(() => new Map(props.manifest.assets.videos.map(video => {
  const filename = video.path.split(/[\\/]/).pop() || video.path
  const dot = filename.lastIndexOf('.')
  const stem = dot > 0 && dot < filename.length - 1 ? filename.slice(0, dot) : filename
  return [video.id, { path: video.path, title: video.metadata?.title ?? stem }]
})))
</script>
<template>
  <section>
    <h3>{{ manifest.work.title || manifest.work.id }}</h3>
    <p v-if="manifest.work.collection_name">合集：{{ manifest.work.collection_name }}</p>
    <ul>
      <li v-for="unit in manifest.upload_units" :key="unit.id">
        <strong>{{ unit.id }}</strong> · {{ unit.mode === 'multipart' ? '合并为多 P 稿件' : '按视频分别投稿' }}
        <ol><li v-for="video in unit.videos" :key="video">
          {{ videos.get(video)?.path ?? video }}
          <span v-if="unit.mode === 'multipart'"> · {{ videos.get(video)?.title }}</span>
        </li></ol>
        <p v-for="target in unit.targets" :key="`${target.platform}:${target.account}:${target.enabled}`">
          {{ platformName(target.platform) }} · {{ target.account }} · {{ target.enabled ? '启用' : '关闭' }}
        </p>
      </li>
    </ul>
    <details><summary>查看完整投稿配置</summary><pre>{{ JSON.stringify(manifest, null, 2) }}</pre></details>
  </section>
</template>
