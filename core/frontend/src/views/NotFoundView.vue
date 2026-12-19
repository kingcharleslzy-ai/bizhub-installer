<script setup lang="ts">
import { useRoute } from 'vue-router'
import UiButton from '../components/ui/UiButton.vue'
import UiCard from '../components/ui/UiCard.vue'

defineProps<{ status: 403 | 404; landing: string | null; desk?: string }>()
const route = useRoute()
</script>

<template>
  <section class="fallback-page" aria-labelledby="status-title">
    <UiCard class="fallback-card">
      <span>{{ status }}</span>
      <h1 id="status-title">{{ status === 403 ? '当前账号没有此模块权限' : '页面不存在' }}</h1>
      <p v-if="status === 404">{{ route.path }}</p>
      <UiButton v-if="desk" variant="primary" :href="desk">前往底层工作台</UiButton>
      <UiButton v-if="landing" :variant="desk ? 'secondary' : 'primary'" :to="landing">{{ status === 403 ? '返回可用模块' : '回首页' }}</UiButton>
      <UiButton v-else variant="primary" to="/login">切换账号</UiButton>
    </UiCard>
  </section>
</template>

<style scoped>
.fallback-page { display: grid; min-height: 60vh; place-items: center; padding: var(--ds-space-6); }
.fallback-card { width: min(100%, 520px); padding: var(--ds-space-6); text-align: center; }
span, p { margin: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); overflow-wrap: anywhere; }
h1 { margin: var(--ds-space-2) 0; color: var(--ds-text); font-size: var(--ds-fs-title); font-weight: var(--ds-weight-strong); }
.fallback-card .ui-button { margin-top: var(--ds-space-4); }
</style>
