<script setup lang="ts">
// 弹层里的栏位表：左边灰字名，右边值，一行一项；值是一段长话（超过 16 个字）就另起一行、靠左写全。
defineProps<{ facts: [label: string, value: string][] }>()
</script>

<template>
  <dl v-if="facts.length" class="m-facts">
    <template v-for="[label, value] in facts" :key="label"><dt :class="{ 'm-facts--long': value.length > 16 }">{{ label }}</dt><dd :class="{ 'm-facts--long': value.length > 16 }">{{ value }}</dd></template>
  </dl>
</template>

<style scoped>
.m-facts { display: grid; grid-template-columns: auto 1fr; margin: 0; border-top: 1px solid var(--ds-line); }
.m-facts dt, .m-facts dd { margin: 0; padding: 10px 0; border-bottom: 1px solid var(--ds-line); }
.m-facts dt { display: flex; align-items: center; padding-right: var(--ds-space-6); color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.m-facts dd { font-size: var(--ds-fs-body); text-align: right; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.m-facts dt.m-facts--long { grid-column: 1 / -1; padding-bottom: 2px; border-bottom: 0; }
.m-facts dd.m-facts--long { grid-column: 1 / -1; padding-top: 0; color: var(--ds-secondary); text-align: left; }
</style>
