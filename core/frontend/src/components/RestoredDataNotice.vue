<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { sharedReadCache } from '@bizhub-shared/readResourceCache'

// 页面正在显示本机留存的上次内容时给一行提示：联网时很快会换新，只在超过一会儿还没换完时才出现；
// 断网时一直显示（“不能提交”由应用壳的离线提示说）。
const SHOW_AFTER_MS = 1500
const oldest = ref<number | null>(null)
const online = ref(typeof navigator === 'undefined' ? true : navigator.onLine)
const waited = ref(false)
let timer: ReturnType<typeof setTimeout> | null = null

function sync() {
  const next = sharedReadCache.oldestRestoredInUse()
  if (next === null) {
    if (timer) clearTimeout(timer)
    timer = null
    waited.value = false
  } else if (!timer && !waited.value) {
    timer = setTimeout(() => { waited.value = true; timer = null }, SHOW_AFTER_MS)
  }
  oldest.value = next
}
const setOnline = () => { online.value = navigator.onLine }
let unsubscribe = () => {}

onMounted(() => {
  unsubscribe = sharedReadCache.subscribeAny(sync)
  window.addEventListener('online', setOnline)
  window.addEventListener('offline', setOnline)
  sync()
})
onBeforeUnmount(() => {
  unsubscribe()
  window.removeEventListener('online', setOnline)
  window.removeEventListener('offline', setOnline)
  if (timer) clearTimeout(timer)
})

const text = computed(() => {
  if (oldest.value === null || (online.value && !waited.value)) return ''
  const at = new Date(oldest.value)
  const clock = at.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
  const when = at.toDateString() === new Date().toDateString() ? clock : `${at.getMonth() + 1}月${at.getDate()}日 ${clock}`
  return online.value ? `显示的是 ${when} 的内容，正在更新…` : `显示的是 ${when} 的内容`
})
</script>

<template>
  <p v-if="text" class="restored-notice" role="status">{{ text }}</p>
</template>

<style scoped>
.restored-notice {
  position: fixed;
  top: 10px;
  left: 50%;
  z-index: 60;
  transform: translateX(-50%);
  margin: 0;
  padding: 4px 12px;
  border-radius: 999px;
  background: var(--ds-warn-bg);
  color: var(--ds-warn);
  font-size: var(--ds-fs-tag);
}
</style>
