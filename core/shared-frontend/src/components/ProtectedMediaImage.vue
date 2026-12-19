<script setup lang="ts">
import { watch } from 'vue'
import { useProtectedMedia, type ProtectedMediaLoader } from '../composables/useProtectedMedia'

const props = defineProps<{
  source?: string | null
  loader: ProtectedMediaLoader
  alt?: string
}>()

const emit = defineEmits<{
  load: []
  error: [message: string]
}>()

const media = useProtectedMedia(props.loader)

watch(() => props.source, async (source) => {
  const loaded = await media.load(String(source || ''))
  if (loaded) emit('load')
  else if (media.error.value) emit('error', media.error.value)
}, { immediate: true })
</script>

<template>
  <img v-if="media.objectUrl.value" :src="media.objectUrl.value" :alt="alt || ''" />
  <span v-else class="protected-media-placeholder" :class="{ 'protected-media-placeholder--error': media.error.value }" role="status">
    {{ media.loading.value ? '正在加载预览…' : media.error.value ? '资料预览不可用' : '暂无预览' }}
  </span>
</template>

<style scoped>
.protected-media-placeholder{display:grid;width:100%;height:100%;min-height:72px;place-items:center;padding:8px;background:#edf1ee;color:#718078;font-size:11px;text-align:center}.protected-media-placeholder--error{background:#f8f1ed;color:#9a563e}
</style>
