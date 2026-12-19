<script setup lang="ts">
// 页面里的一段：小标题（灰字或粗字）＋右边一句。段与段之间只靠留白，不套框。
defineProps<{ label?: string; title?: string; aside?: string }>()
</script>

<template>
  <section class="m-section">
    <header v-if="label || title || aside || $slots.aside" class="m-section__head">
      <b v-if="title">{{ title }}</b><span v-else-if="label">{{ label }}</span>
      <slot name="aside"><span v-if="aside" class="m-section__aside">{{ aside }}</span></slot>
    </header>
    <div class="m-section__card"><slot /></div>
  </section>
</template>

<style scoped>
.m-section { display: flex; flex-direction: column; }
.m-section__head { display: flex; align-items: baseline; justify-content: space-between; gap: var(--ds-space-3); padding: 0 4px 10px; }
.m-section__head > :first-child { font-size: 1.25rem; font-weight: 600; line-height: 1.4; color: var(--m-title); }
.m-section__aside { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.m-section__card { min-width: 0; padding: 4px 16px; border-radius: var(--ds-radius-card); background: var(--ds-card); box-shadow: var(--m-card-shadow); }
.m-section__card:has(> .m-stats) { background: none; padding: 0; box-shadow: none; }
.m-section__card > :deep(.m-row:last-child), .m-section__card > :deep(button:last-child) { border-bottom: 0; }
</style>
