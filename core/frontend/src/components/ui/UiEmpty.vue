<script setup lang="ts">
// 空状态
withDefaults(defineProps<{ text?: string }>(), { text: '暂无数据' })
</script>

<template>
  <div class="ui-empty">
    <p>{{ text }}</p>
    <slot />
  </div>
</template>

<style scoped>
.ui-empty {
  display: grid;
  justify-items: center;
  gap: var(--ds-space-2);
  padding: var(--ds-space-8) var(--ds-space-4);
  color: var(--ds-muted);
  font-size: var(--ds-fs-caption);
  text-align: center;
}

.ui-empty p {
  margin: 0;
}
</style>
