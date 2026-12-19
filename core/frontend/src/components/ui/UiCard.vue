<script setup lang="ts">
// 卡片：白底、圆角 12、细线
withDefaults(defineProps<{ title?: string; subtitle?: string }>(), { title: '', subtitle: '' })
</script>

<template>
  <section class="ui-card">
    <header v-if="title || $slots.head" class="ui-card__head">
      <div class="ui-card__head-text">
        <div v-if="title" class="ui-card__title">{{ title }}</div>
        <span v-if="subtitle">{{ subtitle }}</span>
      </div>
      <div class="ui-card__head-side"><slot name="head" /></div>
    </header>
    <div class="ui-card__body">
      <slot />
    </div>
  </section>
</template>

<style scoped>
/* 卡片：只给“能点进去的一个东西”和“要你拿主意的一件事”。 */
.ui-card { display: grid; gap: 10px; min-width: 0; padding: 16px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius-card); background: var(--ds-card); }
.ui-card__head { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: 8px 12px; }
.ui-card__head-text { display: grid; gap: 2px; min-width: 0; }
.ui-card__title { color: var(--ds-text); font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); }
.ui-card__head span { color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.ui-card__head-side { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.ui-card__body { min-width: 0; }
</style>
