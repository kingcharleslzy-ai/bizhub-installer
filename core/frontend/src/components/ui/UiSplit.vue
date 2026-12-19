<script setup lang="ts">
// 工作台形态的骨架：左边列表、右边一直开着的详情，中间一根细线，不套框（工作台、公司动态、消息、运行状态、微信推送共用这一份）。
// fill：撑满页面剩下的高度，左右各自滚动；不填就随内容撑高。
// toggle：窄屏时一次只显示一边，detailOpen 为真显示详情（页面自己放“返回列表”）；不填则窄屏上下叠。
// listClass / paneClass：页面给两格加自己的类名，页面里的样式照旧能选中格子里的内容。
// 右边换一条时原地淡换：页面给详情的根元素加 :key 即可。
withDefaults(defineProps<{
  listLabel?: string
  paneLabel?: string
  listClass?: string
  paneClass?: string
  fill?: boolean
  toggle?: boolean
  detailOpen?: boolean
}>(), { listLabel: '列表', paneLabel: '详情', listClass: '', paneClass: '', fill: false, toggle: false, detailOpen: false })
</script>

<template>
  <div class="ui-split" :class="{ 'ui-split--fill': fill, 'ui-split--toggle': toggle, 'is-detail-open': detailOpen }">
    <section class="ui-split__list" :class="listClass" :aria-label="listLabel" :data-scroll-owner="fill ? 'split-list' : undefined"><slot name="list" /></section>
    <section class="ui-split__pane" :class="paneClass" :aria-label="paneLabel" :data-scroll-owner="fill ? 'split-pane' : undefined"><slot /></section>
  </div>
</template>

<style>
.ui-split { display: grid; grid-template-columns: clamp(280px, 26%, 340px) minmax(0, 1fr); min-height: 430px; border-top: 1px solid var(--ds-line); }
.ui-split--fill { flex: 1; min-height: 0; }
.ui-split__list { min-width: 0; border-right: 1px solid var(--ds-line); }
.ui-split--fill > .ui-split__list, .ui-split--fill > .ui-split__pane { min-height: 0; overflow: auto; }
.ui-split--fill > .ui-split__list { display: flex; flex-direction: column; }
.ui-split__pane { display: grid; align-content: start; gap: var(--ds-space-3); min-width: 0; padding: 22px 0 var(--ds-space-6) 30px; }
.ui-split__pane > * { min-width: 0; animation: ui-split-swap var(--ds-motion-mid) var(--ds-ease-out) both; }
@keyframes ui-split-swap { from { opacity: 0; transform: translateY(4px); } }
@media (prefers-reduced-motion: reduce) { .ui-split__pane > * { animation: none; } }

@media (max-width: 820px) {
  .ui-split { grid-template-columns: minmax(0, 1fr); }
  .ui-split__list { border-right: 0; }
  .ui-split__pane { padding: 18px 0; border-top: 1px solid var(--ds-line); }
  .ui-split--toggle { display: flex; flex-direction: column; }
  .ui-split--toggle > .ui-split__list { flex: 1; }
  .ui-split--toggle > .ui-split__pane { display: none; border-top: 0; }
  .ui-split--toggle.is-detail-open > .ui-split__list { display: none; }
  .ui-split--toggle.is-detail-open > .ui-split__pane { display: grid; flex: 1; }
}
</style>
