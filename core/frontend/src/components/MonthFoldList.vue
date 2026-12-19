<script setup lang="ts" generic="G extends { key: string, title?: string }">
// 台账“按月折叠流水”的外壳（页面形态：台账）：月份标题行 + 展开收起 + 读取中 / 空 / 失败。
// 月份标题后面的合计、月内的行、月尾都由页面经插槽给；点行、行内再展开、修改按钮也归页面。
import { computed, toRef } from 'vue'
import { ChevronRight } from '@lucide/vue'
import { monthTitle, useMonthFold } from '../composables/useMonthFold'

const props = withDefaults(defineProps<{
  // 页面自己的月份组（后端分好的或 groupByMonth 分的），键是“年-月”或“未标日期”；
  // 合成组（如“往年入库还没动的”）自带 title，标题就用它。
  groups: readonly G[]
  referenceYear: number
  resetKey?: string
  defaultOpenCount?: number
  expandAll?: boolean
  lockWhenExpandAll?: boolean
  loading?: boolean
  loadingText?: string
  emptyText?: string
  error?: string
  ariaLabel?: string
  // 整张表还在读时先占住的高度（默认约 4 个月份标题行），读回来不把下面的内容推走（审计 P1-5）。
  loadingReserve?: string
}>(), {
  resetKey: '',
  defaultOpenCount: 1,
  expandAll: false,
  lockWhenExpandAll: false,
  loading: false,
  loadingText: '正在读取',
  emptyText: '没有记录',
  error: '',
  ariaLabel: '按月流水',
  loadingReserve: '176px',
})

defineSlots<{
  summary(props: { group: G, index: number, open: boolean }): any
  month(props: { group: G }): any
  footer?(props: { group: G }): any
}>()

const keys = computed(() => props.groups.map((group) => group.key))
const fold = useMonthFold({
  keys,
  resetKey: toRef(props, 'resetKey'),
  defaultOpenCount: props.defaultOpenCount,
  expandAll: toRef(props, 'expandAll'),
  lockWhenExpandAll: props.lockWhenExpandAll,
})
</script>

<template>
  <section class="month-fold" :aria-label="ariaLabel">
    <p v-if="error" class="month-fold__error" role="alert">{{ error }}</p>
    <div v-if="loading && !groups.length" class="month-fold__empty" role="status" :style="{ minHeight: loadingReserve }">{{ loadingText }}</div>
    <div v-else-if="!groups.length" class="month-fold__empty">{{ emptyText }}</div>
    <template v-else>
      <section v-for="(group, index) in groups" :key="group.key" class="month-fold__month" :class="{ 'is-open': fold.isOpen(group.key) }">
        <button
          class="month-fold__head"
          type="button"
          :aria-expanded="fold.isOpen(group.key)"
          :disabled="fold.locked.value"
          @click="fold.toggle(group.key)"
        >
          <ChevronRight class="month-fold__caret" :size="14" :stroke-width="1.75" aria-hidden="true" />
          <strong>{{ group.title ?? monthTitle(group.key, referenceYear) }}</strong>
          <span class="month-fold__summary"><slot name="summary" :group="group" :index="index" :open="fold.isOpen(group.key)" /></span>
        </button>
        <div v-if="fold.isOpen(group.key)" class="month-fold__body">
          <slot name="month" :group="group" />
          <slot name="footer" :group="group" />
        </div>
      </section>
    </template>
  </section>
</template>

<style scoped>
/* 按月折叠：箭头在前、月份、右边是这个月的合计；展开时箭头转过去，内容浮上来。 */
.month-fold__month { border-bottom: 1px solid var(--ds-line); }

.month-fold__head {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  min-height: 44px;
  padding: 0 4px;
  border: 0;
  background: transparent;
  color: var(--ds-muted);
  font: inherit;
  font-size: var(--ds-fs-caption);
  text-align: left;
  cursor: pointer;
  transition: background var(--ds-motion-fast) var(--ds-ease-out);
}

.month-fold__head:hover:not(:disabled) { background: var(--ds-hover); }
.month-fold__head:disabled { cursor: default; }
.month-fold__head strong { color: var(--ds-text); font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); }
.month-fold__summary { flex: 1 1 auto; min-width: 0; color: var(--ds-secondary); font-variant-numeric: tabular-nums; }
.month-fold__caret { flex: none; color: var(--ds-muted); transition: transform var(--ds-motion-mid) var(--ds-ease-out); }
.month-fold__month.is-open .month-fold__caret { transform: rotate(90deg); }
.month-fold__body { animation: month-fold-in 340ms var(--ds-ease-out) both; }
@keyframes month-fold-in { from { opacity: 0; transform: translateY(-4px); } }
.month-fold__empty { padding: var(--ds-space-8) var(--ds-space-4); color: var(--ds-muted); font-size: var(--ds-fs-caption); text-align: center; }
.month-fold__error { margin: 0; padding: var(--ds-space-2) var(--ds-space-4); color: var(--ds-danger); font-size: var(--ds-fs-caption); }

@media (prefers-reduced-motion: reduce) { .month-fold__body, .month-fold__caret { animation: none; transition: none; } }
</style>
