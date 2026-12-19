<script setup lang="ts" generic="T">
import { computed, ref, watch } from 'vue'
import UiButton from '@/components/ui/UiButton.vue'

const props = withDefaults(defineProps<{ items: readonly T[]; pageSize?: number }>(), { pageSize: 10 })
const page = ref(1)
const pages = computed(() => Math.max(1, Math.ceil(props.items.length / props.pageSize)))
watch(pages, last => { page.value = Math.min(page.value, last) })
const rows = computed(() => props.items.slice((page.value - 1) * props.pageSize, page.value * props.pageSize))
</script>

<template>
  <slot :rows="rows" />
  <nav v-if="pages > 1" class="mobile-pager" aria-label="翻页">
    <UiButton :disabled="page === 1" @click="page--">上一页</UiButton>
    <span aria-live="polite">第 {{ page }} / {{ pages }} 页（共 {{ items.length }} 项）</span>
    <UiButton :disabled="page === pages" @click="page++">下一页</UiButton>
  </nav>
</template>

<style scoped>
.mobile-pager { display: flex; align-items: center; justify-content: center; gap: var(--ds-space-2); padding-block: var(--ds-space-3); color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.mobile-pager :deep(button) { min-height: 36px; border-radius: 999px; }
</style>
