<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import UiButton from '../components/ui/UiButton.vue'
import UiCard from '../components/ui/UiCard.vue'
import { safeLoginReturnPath } from '../loginRedirect'

import { clearLoadRecoveryAttempts, ERROR_PAGE_RETRY_SECONDS, failedPathForRetry } from '../loadRecovery'

const route = useRoute()
const router = useRouter()
const retryPath = computed(() => safeLoginReturnPath(route.query.retry))
const reference = computed(() => String(route.query.ref || 'frontend-runtime'))
const retrySeconds = ref(ERROR_PAGE_RETRY_SECONDS)
let retryTimer = 0

// An unattended screen cannot press the button: go back to the page that failed
// on its own, with a fresh backoff budget, until it loads.
function retryFailedPage() {
  clearLoadRecoveryAttempts()
  if (retryPath.value) {
    window.location.replace(router.resolve(retryPath.value).href)
    return
  }
  const target = failedPathForRetry()
  if (target && target !== `${window.location.pathname}${window.location.search}`) {
    window.location.assign(target)
    return
  }
  window.location.reload()
}

onMounted(() => {
  retryTimer = window.setInterval(() => {
    retrySeconds.value -= 1
    if (retrySeconds.value <= 0) {
      window.clearInterval(retryTimer)
      retryFailedPage()
    }
  }, 1000)
})

onBeforeUnmount(() => window.clearInterval(retryTimer))
</script>

<template>
  <section class="fallback-page" aria-labelledby="app-error-title">
    <UiCard class="fallback-card" role="alert">
      <span v-if="!retryPath" class="fallback-code">{{ reference }}</span>
      <h1 id="app-error-title">{{ retryPath ? '暂时无法核对账号' : '页面加载失败' }}</h1>
      <p>{{ retrySeconds }} 秒后自动重试</p>
      <div class="fallback-actions">
        <UiButton variant="primary" @click="retryFailedPage">立即重试</UiButton>
        <UiButton to="/">回首页</UiButton>
      </div>
    </UiCard>
  </section>
</template>

<style scoped>
.fallback-page { display: grid; min-height: 60vh; place-items: center; padding: var(--ds-space-6); }
.fallback-card { width: min(100%, 520px); padding: var(--ds-space-6); text-align: center; }
.fallback-code, p { margin: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); overflow-wrap: anywhere; }
h1 { margin: var(--ds-space-2) 0; color: var(--ds-text); font-size: var(--ds-fs-title); font-weight: var(--ds-weight-strong); }
.fallback-actions { display: flex; flex-wrap: wrap; gap: var(--ds-space-4); justify-content: center; margin-top: var(--ds-space-4); }
</style>
