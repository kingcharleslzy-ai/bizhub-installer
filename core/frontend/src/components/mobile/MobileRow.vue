<script setup lang="ts">
// 手机上的一行：一行一件事，最多两层字加一个标签；能点的右边带箭头，按下整行变浅灰。行高至少 56，手指好点。
import { ChevronRight } from '@lucide/vue'

defineProps<{
  title: string
  sub?: string
  right?: string
  rightSub?: string
  /** 右边那个数的含义色（只给要留意、出错的） */
  rightTone?: 'notice' | 'error' | ''
  /** 标题和副标题各最多两行（默认一行，多出省略） */
  wrap?: boolean
  clickable?: boolean
}>()
const emit = defineEmits<{ (event: 'select'): void }>()
</script>

<template>
  <component :is="clickable ? 'button' : 'div'" :type="clickable ? 'button' : undefined" class="m-row" :data-scroll-key="title + sub" :class="{ 'm-row--click': clickable }" @click="clickable && emit('select')">
    <span class="m-row__main">
      <span class="m-row__title" :class="{ 'm-row__title--wrap': wrap }"><slot name="tag" /><span>{{ title }}</span></span>
      <span v-if="sub" class="m-row__sub" :class="{ 'm-row__sub--wrap': wrap }">{{ sub }}</span>
      <slot name="below" />
    </span>
    <span v-if="right || rightSub || $slots.right" class="m-row__right">
      <slot name="right"><span :class="rightTone ? `m-row__tone--${rightTone}` : ''">{{ right }}</span></slot>
      <small v-if="rightSub">{{ rightSub }}</small>
    </span>
    <ChevronRight v-if="clickable" class="m-row__chevron" :size="16" aria-hidden="true" />
  </component>
</template>

<style scoped>
.m-row { display: flex; align-items: center; gap: var(--ds-space-3); width: 100%; min-height: 56px; padding: 10px 0; border: 0; border-bottom: 1px solid var(--ds-line); background: none; color: var(--ds-text); font: inherit; text-align: left; transition: background var(--ds-motion-fast) var(--ds-ease-out); }
.m-row--click { cursor: pointer; -webkit-tap-highlight-color: transparent; }
.m-row--click:active { background: var(--ds-selected); }
.m-row__main { display: flex; flex: 1; flex-direction: column; gap: 2px; min-width: 0; }
.m-row__title { display: flex; align-items: center; gap: var(--ds-space-2); min-width: 0; font-size: var(--ds-fs-body); }
.m-row__title > span:last-child { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.m-row__title--wrap > span:last-child { display: -webkit-box; white-space: normal; -webkit-line-clamp: 2; -webkit-box-orient: vertical; }
.m-row__sub { overflow: hidden; color: var(--ds-muted); font-size: var(--ds-fs-caption); text-overflow: ellipsis; white-space: nowrap; }
.m-row__sub--wrap { display: -webkit-box; line-height: 1.45; white-space: normal; -webkit-line-clamp: 2; -webkit-box-orient: vertical; }
.m-row__right { display: flex; flex: none; max-width: 52%; text-align: right; overflow-wrap: anywhere; flex-direction: column; align-items: flex-end; gap: 2px; font-size: var(--ds-fs-body); font-variant-numeric: tabular-nums; }
.m-row__right small { color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.m-row__tone--notice { color: var(--ds-warn); }
.m-row__tone--error { color: var(--ds-danger); }
.m-row__chevron { flex: none; margin-left: -4px; color: var(--ds-muted); }
@media (max-width: 22rem) {
  .m-row { flex-wrap: wrap; gap: 6px; }
  .m-row__main { flex-basis: 100%; }
  .m-row__right { max-width: calc(100% - 24px); align-items: flex-start; }
  .m-row__chevron { margin-left: auto; }
}
</style>
