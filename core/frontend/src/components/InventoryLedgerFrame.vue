<script setup lang="ts">
// 库存台账共用页头、汇总、筛选栏、列表卡片和构成详情。页面传入栏目和操作。
// 汇总（所有者 12-09 批）：只有一个数（如“结存 17 块”）就写在标题下面一行，不单独起一排大数字——
// 毛坯页以前一个结存占一整排、右上大片空白；两个以上才用汇总条。能点开时点数字看“怎么算的”。
// 筛选栏用共用 UiFilterBar：左边分段（#filters）和搜索图标，中间常用下拉（#filters-main），最右截至日期（#filters-end）。
// 页头只留标题和整页按钮（#actions）。刷新小图标（refresh）有筛选栏放筛选栏最右，没有就放标题行最右。
import { computed, useSlots } from 'vue'
import UiDetailPanel from './ui/UiDetailPanel.vue'
import UiSearchToggle from './ui/UiSearchToggle.vue'
import UiPageHeader from './ui/UiPageHeader.vue'
import UiStatRow from './ui/UiStatRow.vue'
import UiFilterBar from './ui/UiFilterBar.vue'
import UiNumberOrigin from './ui/UiNumberOrigin.vue'
import '@/styles/inventory.css'

const props = withDefaults(defineProps<{
  title: string
  stats?: { label: string; value: string; note?: string }[]
  statsClickable?: boolean
  searchLabel?: string
  searchPlaceholder?: string
  searchBusy?: boolean
  appliedQuery?: string
  cardLabel: string
  calcOpen?: boolean
  calcTitle?: string
  calcSubtitle?: string
  refresh?: boolean
  refreshing?: boolean
}>(), {
  stats: () => [],
  statsClickable: false,
  searchLabel: '',
  searchPlaceholder: '',
  searchBusy: false,
  appliedQuery: '',
  calcOpen: false,
  calcTitle: '',
  calcSubtitle: '',
  refresh: false,
  refreshing: false,
})

const emit = defineEmits<{
  openCalc: []
  closeCalc: []
  applySearch: []
  clearSearch: []
  refresh: []
}>()

const slots = useSlots()
const hasFilterBar = computed(() => Boolean(slots.filters || slots['filters-main'] || slots['filters-end'] || props.searchLabel))

// 一个数时标题下那一行：“结存 17 块 · 6,845.4 克”，整段一起点开看怎么算的。
const summaryText = computed(() => props.stats[0] ? [props.stats[0].value, props.stats[0].note].filter(Boolean).join(' · ') : '')

const query = defineModel<string>('query', { default: '' })
const searchOpen = defineModel<boolean>('searchOpen', { default: false })
</script>

<template>
  <div class="inv-page">
    <UiPageHeader :title="title" :refresh="refresh && !hasFilterBar" :refreshing="refreshing" @refresh="emit('refresh')">
      <template v-if="stats.length === 1" #summary>
        {{ stats[0]!.label }}
        <UiNumberOrigin v-if="statsClickable" :value="summaryText" :label="stats[0]!.label" @open="emit('openCalc')" />
        <template v-else>{{ summaryText }}</template>
      </template>
      <template #actions><slot name="actions" /></template>
    </UiPageHeader>

    <UiStatRow v-if="stats.length > 1" :label="`${title}汇总`" class="inv-strip">
      <div v-for="stat in stats" :key="stat.label" class="ui-stat"><span>{{ stat.label }}</span>
        <button v-if="statsClickable" type="button" :aria-label="`${stat.label} ${stat.value}，看怎么算的`" @click="emit('openCalc')"><b>{{ stat.value }}</b></button>
        <b v-else>{{ stat.value }}</b>
        <small v-if="stat.note">{{ stat.note }}</small></div>
    </UiStatRow>

    <UiFilterBar v-if="hasFilterBar" :label="`${title}筛选`" :refresh="refresh" :refreshing="refreshing" @refresh="emit('refresh')">
      <template #lead>
        <slot name="filters" />
        <UiSearchToggle v-if="searchLabel" v-model="query" v-model:open="searchOpen" :label="searchLabel" :placeholder="searchPlaceholder"
          :applied="appliedQuery" :busy="searchBusy" @submit="emit('applySearch')" @clear="emit('clearSearch')" />
      </template>
      <template v-if="$slots['filters-main']" #default><slot name="filters-main" /></template>
      <template v-if="$slots['filters-end']" #end><slot name="filters-end" /></template>
    </UiFilterBar>

    <slot name="notices" />

    <section class="inv-card" :aria-label="cardLabel">
      <slot />
    </section>
    <slot name="after" />

    <UiDetailPanel :open="calcOpen" :title="calcTitle" :subtitle="calcSubtitle" @close="emit('closeCalc')">
      <slot name="calc" />
    </UiDetailPanel>
  </div>
</template>
