<script setup lang="ts">
// 能点的数：页面上一个读数（系统数、结存、合计），看着还是那个数，只是底下一条浅浅的点线、右边一个小箭头；
// 点了打开“数字来源”侧边卡看它怎么来的。悬停变链接色。
import { ChevronRight } from '@lucide/vue'

defineProps<{
  /** 页面上显示的数（已经格式化好）；没有数（null、空串）就只写“—”，不成按钮。 */
  value: number | string | null | undefined
  label?: string
}>()
const emit = defineEmits<{ (event: 'open'): void }>()
</script>

<template>
  <span v-if="value == null || value === ''" class="ui-number-origin is-empty">—</span>
  <button v-else type="button" class="ui-number-origin" :aria-label="(label ? label + ' ' : '') + '看这个数怎么来的'" :title="(label ? label + ' ' : '') + '看这个数怎么来的'"
    @keydown.enter.stop @click.stop="emit('open')">
    <span class="ui-number-origin__value">{{ value }}</span>
    <ChevronRight class="ui-number-origin__mark" :size="12" aria-hidden="true" />
  </button>
</template>

<style scoped>
.ui-number-origin {
  display: inline-flex;
  align-items: baseline;
  gap: 2px;
  padding: 0;
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  cursor: pointer;
  transition: color var(--ds-motion-fast) var(--ds-ease-out);
}

.ui-number-origin__value {
  border-bottom: 1px dotted var(--ds-line-strong);
  transition: border-color var(--ds-motion-fast) var(--ds-ease-out);
}

.ui-number-origin__mark {
  align-self: center;
  color: var(--ds-muted);
  transition: color var(--ds-motion-fast) var(--ds-ease-out), transform var(--ds-motion-fast) var(--ds-ease-out);
}

.ui-number-origin:hover,
.ui-number-origin:focus-visible {
  color: var(--ds-link);
  outline: 0;
}
.ui-number-origin:hover .ui-number-origin__value,
.ui-number-origin:focus-visible .ui-number-origin__value { border-bottom-color: var(--ds-link); }
.ui-number-origin:hover .ui-number-origin__mark { color: var(--ds-link); transform: translateX(1px); }

.is-empty { font-variant-numeric: tabular-nums; white-space: nowrap; }
</style>
