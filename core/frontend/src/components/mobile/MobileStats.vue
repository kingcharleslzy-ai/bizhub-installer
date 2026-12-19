<script setup lang="ts">
// 一组大数：两列，数字 28 号、单位小字、下面一行说明。给了 to 就能点，点了去对应页签。
import type { RouteLocationRaw } from 'vue-router'
import { RouterLink } from 'vue-router'

export interface MobileStat {
  label: string
  value: string
  unit?: string
  note?: string
  to?: RouteLocationRaw
}
defineProps<{ stats: MobileStat[] }>()
</script>

<template>
  <div class="m-stats">
    <component :is="stat.to ? RouterLink : 'div'" v-for="stat in stats" :key="stat.label" :to="stat.to" class="m-stat" :class="{ 'm-stat--click': stat.to, 'm-stat--wide': stat.value.length > 8 }">
      <span>{{ stat.label }}</span>
      <b>{{ stat.value }}<small v-if="stat.unit">{{ stat.unit }}</small></b>
      <em v-if="stat.note">{{ stat.note }}</em>
    </component>
  </div>
</template>

<style scoped>
.m-stats { display: grid; grid-template-columns: repeat(auto-fit,minmax(min(100%,8.25rem),1fr)); gap: 10px; }
.m-stat { display: flex; flex-direction: column; gap: 6px; min-width: 0; padding: 16px; background: var(--ds-card); border-radius: 19px; box-shadow: var(--m-card-shadow); color: var(--ds-text); text-decoration: none; }
.m-stat:last-child:nth-child(odd), .m-stat--wide { grid-column: 1 / -1; }
.m-stat--click { -webkit-tap-highlight-color: transparent; }
.m-stat--click:active { background: var(--ds-selected); }
.m-stat span { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.m-stat b { overflow-wrap: anywhere; font-size: var(--ds-fs-stat); font-weight: var(--ds-weight-strong); line-height: 1.15; letter-spacing: -0.02em; font-variant-numeric: tabular-nums; }
.m-stat b small { margin-left: 3px; color: var(--ds-secondary); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-regular); letter-spacing: 0; }
.m-stat em { color: var(--ds-muted); font-size: var(--ds-fs-tag); font-style: normal; }
</style>
