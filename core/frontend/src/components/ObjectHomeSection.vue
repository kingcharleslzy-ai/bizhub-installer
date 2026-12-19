<script setup lang="ts">
defineProps<{ title: string }>()
</script>

<template>
  <section class="bc-step bc-step--open object-section">
    <header class="bc-step__toggle object-section__heading">
      <h2>{{ title }}</h2>
      <slot name="actions" />
    </header>
    <div class="bc-step__body"><slot /></div>
  </section>
</template>

<style scoped src="../../../shared-frontend/src/components/businessCardShell.css"></style>
<style scoped>
.object-section {
  --card-line: var(--ds-line);
  --card-hover: var(--ds-card);
  --card-radius: var(--ds-radius);
  margin-block: var(--ds-space-3);
  scroll-margin-top: var(--ds-space-4);
  border: 1px solid var(--ds-line);
  border-radius: var(--ds-radius);
  background: var(--ds-card);
}
.object-section__heading { display: flex; justify-content: space-between; flex-wrap: wrap; cursor: default; padding: var(--ds-space-3) var(--ds-space-4); }
.object-section .bc-step__body { padding: 0 var(--ds-space-4) var(--ds-space-4); }
.object-section__heading:hover { background: transparent; }
.object-section__heading h2 { margin: 0; font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); }
</style>
