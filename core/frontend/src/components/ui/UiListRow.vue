<script setup lang="ts">
import type { Component } from 'vue'

// 列表行：一行一件事，行间细线不套框；时间 13px 灰定宽，右侧来源 13px 灰；
// 悬停浅灰底、选中极浅灰底
defineProps<{
  time?: string
  icon?: Component
  title: string
  source?: string
  selected?: boolean
}>()

const emit = defineEmits<{ (event: 'select'): void }>()
</script>

<template>
  <div
    class="ui-list-row"
    :class="{ 'ui-list-row--selected': selected }"
    role="button"
    tabindex="0"
    @click="emit('select')"
    @keydown.enter.prevent="emit('select')"
    @keydown.space.prevent="emit('select')"
  >
    <time v-if="time !== undefined" class="ui-list-row__time">{{ time }}</time>
    <span v-if="icon" class="ui-list-row__icon"><component :is="icon" :size="15" aria-hidden="true" /></span>
    <span class="ui-list-row__main">
      <span class="ui-list-row__title">{{ title }}</span>
      <span class="ui-list-row__tags"><slot name="tags" /></span>
    </span>
    <span class="ui-list-row__note"><slot name="note" /></span>
    <span v-if="source !== undefined" class="ui-list-row__source">{{ source }}</span>
  </div>
</template>

<style scoped>
.ui-list-row {
  display: flex;
  align-items: center;
  gap: var(--ds-space-3);
  min-width: 0;
  padding: 10px 4px;
  border-bottom: 1px solid var(--ds-line);
  border-radius: var(--ds-radius);
  color: var(--ds-text);
  font-size: var(--ds-fs-body);
  cursor: pointer;
  transition: background var(--ds-motion-fast) var(--ds-ease-out);
}

.ui-list-row:hover {
  background: var(--ds-hover);
}

.ui-list-row--selected {
  background: var(--ds-selected);
}

.ui-list-row__time {
  flex: 0 0 auto;
  width: 92px;
  color: var(--ds-muted);
  font-size: var(--ds-fs-caption);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.ui-list-row__icon {
  display: inline-flex;
  flex: 0 0 auto;
  color: var(--ds-muted);
}

.ui-list-row__main {
  display: inline-flex;
  align-items: center;
  gap: var(--ds-space-2);
  min-width: 0;
  flex: 1 1 auto;
}

.ui-list-row__title {
  overflow: hidden;
  min-width: 0;
  white-space: nowrap;
  text-overflow: ellipsis;
}

.ui-list-row__tags {
  display: inline-flex;
  flex: none;
  align-items: center;
  gap: var(--ds-space-1);
}

.ui-list-row__note {
  flex: 0 1 auto;
  overflow: hidden;
  color: var(--ds-muted);
  font-size: var(--ds-fs-caption);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ui-list-row__source {
  /* 来源（群名、发件人）最多占三成宽，长了省略，让标题先占地方 */
  flex: 0 1 auto;
  max-width: 30%;
  overflow: hidden;
  color: var(--ds-muted);
  font-size: var(--ds-fs-caption);
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
