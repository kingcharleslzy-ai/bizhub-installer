<script setup lang="ts">
// 顶上那一排汇总数（对象主页、按月统计都用这一份）：一排，竖细线分开，大数字。
// 每格写法：<div class="ui-stat"><span>名称</span><b>数<small>单位</small></b><small>补充数</small></div>；
// 下面那行小字只许是一个短的补充数（“483 笔”“26 张没付清”），不写口径、用法（所有者 12-09，见设计规矩“数字下面只许放数”）。
// 要提醒的数给格子加 is-notice；能点开的数把 <b> 包在 <button> 里。
// 汇总条只给 2～6 个要放在一起比的数，一排排下（格子最窄 180，五个数在常见窗口里排一排）。只有一个数时（所有者 12-09 批）不该用它，
// 写进页头标题下那一行（UiPageHeader #summary）；个数会变的页万一只剩一格，这里自动缩成一行小字，不再一个大数占一整排。
defineProps<{ label?: string }>()
</script>

<template>
  <section class="ui-stats" :aria-label="label || '汇总'"><slot /></section>
</template>

<style>
.ui-stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 180px), 1fr)); gap: var(--ds-space-4) 0; min-width: 0; }
.ui-stat { display: grid; align-content: start; gap: 2px; min-width: 0; container-type: inline-size; padding: 2px var(--ds-space-4); border-left: 1px solid var(--ds-line); }
.ui-stat:first-child { padding-left: 0; border-left: 0; }
.ui-stat > span { overflow: hidden; color: var(--ds-muted); font-size: var(--ds-fs-caption); text-overflow: ellipsis; white-space: nowrap; }
.ui-stat b { font-size: clamp(16px, 11cqi, var(--ds-fs-stat)); font-weight: var(--ds-weight-strong); line-height: 1.25; letter-spacing: -0.02em; font-variant-numeric: tabular-nums; white-space: nowrap; }
.ui-stat small { color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.ui-stat b small { margin-left: 4px; font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-regular); letter-spacing: 0; }
.ui-stat > button { justify-self: start; padding: 0; border: 0; background: none; color: inherit; font: inherit; text-align: left; cursor: pointer; }
.ui-stat.is-notice b { color: var(--ds-warn); }
/* 只剩一格：缩成一行“名称 数 单位 · 补充数”，正文字号。 */
.ui-stats:has(> .ui-stat:only-child) { display: block; }
.ui-stats > .ui-stat:only-child { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0 var(--ds-space-2); padding: 0; border: 0; color: var(--ds-secondary); font-size: var(--ds-fs-body); }
.ui-stats > .ui-stat:only-child > span { overflow: visible; color: inherit; font-size: inherit; }
.ui-stats > .ui-stat:only-child b { color: var(--ds-text); font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); letter-spacing: 0; }
.ui-stats > .ui-stat:only-child b small { font-size: inherit; }
.ui-stats > .ui-stat:only-child > small { font-size: var(--ds-fs-caption); }

/* 主区两侧留白后摆不下四格时让两行对齐，避免第四格单独占一行。 */
@container main-content (392px <= width < 776px) {
  .ui-stats:has(> .ui-stat:nth-child(4):last-child) { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .ui-stats:has(> .ui-stat:nth-child(4):last-child) > .ui-stat:nth-child(3) { padding-left: 0; border-left: 0; }
}
/* 六格摆不下一排时排成 3+3，不折成 4+2（12-14 实拍：合格率页展开总管后 4+2 不好看）。 */
@container main-content (596px <= width < 1136px) {
  .ui-stats:has(> .ui-stat:nth-child(6):last-child) { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .ui-stats:has(> .ui-stat:nth-child(6):last-child) > .ui-stat:nth-child(4) { padding-left: 0; border-left: 0; }
}

@media (max-width: 900px) {
  .ui-stat { padding: 0 var(--ds-space-3); }
}
</style>
