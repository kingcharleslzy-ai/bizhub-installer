<script setup lang="ts">
import { PRODUCTION_PAGE_CONFIG, OBJECT_PROFILE_LABELS } from '@bizhub-desktop-profile/pageConfig'
import { computed, toRef } from 'vue'
import { tagCategoryOfText } from '@bizhub-shared/businessIcons'
import UiButton from '@/components/ui/UiButton.vue'
import InventoryLedgerFrame from '@/components/InventoryLedgerFrame.vue'
import InventoryAsOfPicker from '@/components/InventoryAsOfPicker.vue'
import MonthFoldList from '@/components/MonthFoldList.vue'
import UiDetailPanel from '@/components/ui/UiDetailPanel.vue'
import UiNumberOrigin from '@/components/ui/UiNumberOrigin.vue'
import NumberOriginDrawer from '@/components/ui/NumberOriginDrawer.vue'
import UiTabs from '@/components/ui/UiTabs.vue'
import { useStockNumberOrigin } from '@/erpnext/numberOrigin'
import UiTag from '@/components/ui/UiTag.vue'
import { groupByMonth } from '@/composables/useMonthFold'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { batchLabel, batchNote, useBatchBalances, useBatchSize, useBatches, useGroupItems, useItemBalances, usePageWarehouses } from '@/erpnext/inventory'
import { fmtNumber } from '@/utils/salesDisplay'
import { siteToday as today, thisYear } from '@/erpnext/documents'
import type { BatchPageConfig } from '@/erpnext/inventoryProfile'
import { lifecycleOptions } from '@/erpnext/inventoryLifecycle'
import { useInventoryRoute } from '@/erpnext/inventoryRoute'
import CrystalProfileContent from '../CrystalProfileContent.vue'
import BatchLifecycle from './BatchLifecycle.vue'
import StocktakeComparison from './StocktakeComparison.vue'

const props = defineProps<{ page: BatchPageConfig; date: string }>()
const cfg = props.page
const piece = cfg.pieceUnit || '块'
// 批次号页面上叫什么，通用默认“批次号”。
const batchIdLabel = cfg.batchIdLabel || '批次号'
const { current, update, search, draft, searchOpen, pickDate } = useInventoryRoute()
const items = useGroupItems(cfg.itemGroup)
const warehouses = usePageWarehouses(cfg)
const batches = useBatches(computed(() => items.data), cfg.key, Boolean(cfg.furnaceSizes?.length))
const itemList = computed(() => items.data || [])
const byItem = computed(() => new Map(itemList.value.map((item) => [item.name, item])))
const warehouseNames = computed(() => (warehouses.data || []).map((row) => row.name))
const placeOf = computed(() => new Map((warehouses.data || []).flatMap((row) => {
  const place = cfg.warehouses.find((entry) => entry.warehouse === row.warehouse_name)
  return place ? [[row.name, place] as const] : []
})))
const warehouseLabel = (name: string) => placeOf.value.get(name)?.label || name
const balances = useBatchBalances(warehouseNames, toRef(props, 'date'), cfg.warehouses.length, cfg.key)
const bulkCodes = computed(() => itemList.value.filter((item) => !item.has_batch_no).map((item) => item.name))
const bulk = useItemBalances(warehouseNames, bulkCodes, toRef(props, 'date'), cfg.key)
const { runs, sizeOf } = useBatchSize(cfg)
// 刷新小图标：这页直读的几份原地再读一次（不整页重载）。
const pageReads = [items, warehouses, batches, balances, bulk, ...(runs ? [runs] : [])]
const refreshing = computed(() => pageReads.some((read) => read.loading))
function refresh() { for (const read of pageReads) void read.reload() }

const batchList = computed(() => (batches.data || []).filter((batch) => byItem.value.has(batch.item)))
const batchBalances = computed(() => {
  const result = new Map<string, { warehouse: string; label: string; qty: number }[]>()
  for (const row of balances.data || []) {
    const places = result.get(row.batch_no) || []
    places.push({ warehouse: row.warehouse, label: warehouseLabel(row.warehouse), qty: Number(row.qty) })
    result.set(row.batch_no, places)
  }
  return result
})
// 一个品类一个页签（照货品名认品类，同老页）：同一品类在 ERPNext 里可能有几个货品（搬迁带来的同名货品），合在一个页签里。
const categoryOf = (item: { name: string; item_name: string }) => tagCategoryOfText(item.item_name) || item.item_name
const segments = computed(() => [
  ...[...new Set(itemList.value.filter((item) => item.has_batch_no).map(categoryOf))].map((label) => ({ key: label, label })),
  ...cfg.warehouses.filter((row) => row.counted === false).map((row) => ({ key: `wh:${row.warehouse}`, label: row.label })),
])
const segmentItems = computed(() => new Set(itemList.value.filter((item) => categoryOf(item) === segment.value).map((item) => item.name)))
const segment = computed(() => {
  const legacy = current('section')
  const key = current('tab') || current('kind') || legacy.replace(/-rough$/, '')
  return segments.value.find((tab) => tab.key === key || tab.label.toUpperCase() === key.toUpperCase()
    || (key === 'scrap' && tab.key.startsWith('wh:')))?.key || segments.value[0]?.key || ''
})
const selectedPlace = computed(() => cfg.warehouses.find((row) => `wh:${row.warehouse}` === segment.value))
const viewOptions = [
  { key: 'stock', label: '在库' }, { key: 'flow', label: '流水' },
  ...(cfg.lifecycle ? lifecycleOptions.map((option) => ({ key: option.value, label: option.label })) : []),
]
const view = computed(() => viewOptions.find((option) => option.key === current('view'))?.key || 'stock')
const status = computed(() => lifecycleOptions.find((option) => option.value === view.value)?.value)
const size = computed(() => {
  const raw = current('size')
  if (raw === 'large') return '大'
  if (raw === 'small') return '小'
  return raw
})
const counted = (name: string) => placeOf.value.get(name)?.counted !== false
const activeWarehouses = computed(() => warehouseNames.value.filter((name) => selectedPlace.value
  ? placeOf.value.get(name)?.warehouse === selectedPlace.value.warehouse : counted(name)))
const scopedItems = computed(() => selectedPlace.value ? itemList.value : itemList.value.filter((item) => segmentItems.value.has(item.name)))
const scopedBulk = computed(() => (bulk.data || []).filter((row) => activeWarehouses.value.includes(row.warehouse) && scopedItems.value.some((item) => item.name === row.item_code)))
// 散装（不分批次）那几行结存点开看来源：截止页面选的那天（今天＝截至现在）。
const origin = useStockNumberOrigin()
function openBulkOrigin(row: { item_code: string; warehouse: string; qty: number }) {
  const item = byItem.value.get(row.item_code)
  void origin.open({
    label: `${item?.item_name || row.item_code} · ${warehouseLabel(row.warehouse)}`, unit: item?.stock_uom || '',
    asOf: props.date === today() ? undefined : { date: props.date },
    cells: [{ item: row.item_code, warehouse: row.warehouse, label: warehouseLabel(row.warehouse) }], expected: Number(row.qty),
  })
}
const rows = computed(() => {
  const needle = search.value.toUpperCase()
  return batchList.value.flatMap((batch) => {
    const places = batchBalances.value.get(batch.name) || []
    const label = batchLabel(batch)
    if (needle && !label.toUpperCase().includes(needle)) return []
    if (!needle && !selectedPlace.value && !segmentItems.value.has(batch.item)) return []
    if (!needle && size.value && sizeOf(batch) !== size.value) return []
    const matching = needle ? places : places.filter((place) => activeWarehouses.value.includes(place.warehouse))
    if (!needle && (!matching.length || (batch.manufacturing_date && batch.manufacturing_date > props.date))) return []
    return [{ batch, label, places: matching, note: batchNote(batch), date: batch.manufacturing_date || '', size: cfg.furnaceSizes?.find((entry) => entry.value === sizeOf(batch))?.label || '', unit: byItem.value.get(batch.item)?.stock_uom || '' }]
  }).sort((a, b) => b.date.localeCompare(a.date) || a.label.localeCompare(b.label, 'zh', { numeric: true }))
})
const groups = computed(() => groupByMonth(rows.value, (row) => row.date))
const selected = computed(() => batchList.value.find((batch) => batch.name === current('sel') || batchLabel(batch) === current('sel')))
const hasUniqueLabel = (batch: NonNullable<typeof selected.value>) => batchList.value.filter(
  row => batchLabel(row).toUpperCase() === batchLabel(batch).toUpperCase(),
).length === 1
const reads = computed(() => [
  items, batches,
  ...(search.value ? [] : [warehouses]),
  ...(!search.value && view.value === 'stock' ? [balances] : []),
])
const groupsForCount = computed(() => activeWarehouses.value.length ? [{
  label: selectedPlace.value?.label || '在库',
  warehouses: activeWarehouses.value,
}] : [])
function quantityText(list: { unit: string; places: { qty: number }[] }[]) {
  const units = new Map<string, number>()
  for (const row of list) for (const place of row.places) units.set(row.unit, (units.get(row.unit) || 0) + place.qty)
  return [...units].map(([unit, qty]) => `${fmtNumber(qty, 3)} ${unit}`).join(' · ')
}
const total = computed(() => rows.value.length ? `${rows.value.length} ${piece} · ${quantityText(rows.value)}` : '')
const stats = computed(() => rows.value.length ? [{ label: '结存', value: `${rows.value.length} ${piece}`, note: quantityText(rows.value) }] : [])
const calcOpen = computed(() => current('calc') === '1')
const showCount = computed(() => current('count') === '1')
</script>

<template>
  <InventoryLedgerFrame :title="cfg.title" :card-label="`${cfg.title}台账`" :stats="stats" :stats-clickable="Boolean(stats.length && !search && view === 'stock')"
    :search-label="`搜索${batchIdLabel}`" :search-placeholder="`搜${batchIdLabel}（含已出库）`" :applied-query="search" v-model:query="draft" v-model:search-open="searchOpen"
    :calc-open="calcOpen" :calc-title="`${cfg.title}结存构成`" :calc-subtitle="date"
    @apply-search="update({ q: draft.trim(), sel: undefined })" @clear-search="update({ q: undefined, sel: undefined })"
    @open-calc="update({ calc: '1' })" @close-calc="update({ calc: undefined })" refresh :refreshing="refreshing" @refresh="refresh">
    <template #actions>
      <UiButton variant="secondary" to="/inventory/stocktake">盘点记录</UiButton>
    </template>
    <template #filters>
      <template v-if="!search">
        <UiTabs v-if="segments.length" :tabs="segments" :model-value="segment" :aria-label="`${cfg.title}类别`" @update:model-value="update({ tab: $event, kind: undefined, section: undefined, sel: undefined })" />
        <UiTabs :tabs="viewOptions" :model-value="view" :aria-label="`${cfg.title}查法`" @update:model-value="update({ view: $event, sel: undefined })" />
      </template>
    </template>
    <template v-if="!search && view === 'stock' && cfg.furnaceSizes?.length" #filters-main>
      <select :aria-label="PRODUCTION_PAGE_CONFIG.stationType" :value="size" @change="update({ size: ($event.target as HTMLSelectElement).value })">
        <option value="">全部{{ PRODUCTION_PAGE_CONFIG.stationType }}</option>
        <option v-for="entry in cfg.furnaceSizes" :key="entry.value" :value="entry.value">{{ entry.label }}</option>
      </select>
      <ReadBlock v-if="runs && size" :reads="runs" :label="PRODUCTION_PAGE_CONFIG.stationType" />
    </template>
    <template #filters-end>
      <InventoryAsOfPicker :model-value="date" @update:model-value="pickDate" />
    </template>
    <ReadBlock :reads="reads" :label="`${cfg.title}台账`">
      <BatchLifecycle v-if="!search && view !== 'stock' && activeWarehouses.length && scopedItems.length && batches.data"
        :key="`${segment}:${view}:${date}`" :page="cfg" :status="status" :batches="batchList" :warehouses="selectedPlace ? activeWarehouses : warehouseNames"
        :items="scopedItems" :date="date" :warehouse-label="warehouseLabel" @select="update({ sel: $event })" />
      <p v-else-if="!search && view !== 'stock'" class="inv-empty">没有可查的{{ cfg.title }}流水范围。</p>
      <template v-else>
        <div class="inv-head inventory-rough-row"><span>入库日</span><span>{{ batchIdLabel }}</span><span>库位</span><span class="inv-num">重量</span></div>
        <MonthFoldList :groups="groups" :reference-year="thisYear()" :reset-key="`${segment}:${date}:${size}`" :expand-all="Boolean(search)" :empty-text="`没有符合条件的${cfg.title}。`">
          <template #summary="{ group }">· {{ group.rows.length }} {{ piece }} <template v-if="quantityText(group.rows)">· {{ quantityText(group.rows) }}</template></template>
          <template #month="{ group }">
            <ul class="inv-rows">
              <li v-for="row in group.rows" :key="row.batch.name">
                <button type="button" class="inv-row inventory-rough-row" @click="update({ sel: row.batch.name })">
                  <span class="inv-row__date">{{ row.date || '未记录' }}</span>
                  <span><UiTag :category="tagCategoryOfText(row.batch.item_name)">{{ tagCategoryOfText(row.batch.item_name) || row.batch.item_name }}</UiTag> <strong>{{ row.label }}</strong> <UiTag v-if="row.size">{{ row.size }}</UiTag><small v-if="row.note" class="inventory-row-note">{{ row.note }}</small></span>
                  <span>{{ row.places.map((place) => place.label).join('、') || (balances.error || !warehouses.data || !balances.data ? '结存未读到' : '这些仓库无结存') }}</span>
                  <span class="inv-num">{{ quantityText([row]) || '—' }}</span>
                </button>
              </li>
            </ul>
          </template>
        </MonthFoldList>
      </template>
    </ReadBlock>
    <template #after>
      <NumberOriginDrawer :origin="origin" @close="origin.close()" />
      <ReadBlock v-if="selectedPlace && !search && view === 'stock'" :reads="bulk" :label="'散装' + PRODUCTION_PAGE_CONFIG.scrap + '结存'">
        <section v-if="scopedBulk.length" class="inv-card inventory-detail-section">
          <h3>散装{{ PRODUCTION_PAGE_CONFIG.scrap }}</h3>
          <p v-for="row in scopedBulk" :key="`${row.item_code}:${row.warehouse}`">{{ byItem.get(row.item_code)?.item_name }} · <UiNumberOrigin :value="fmtNumber(row.qty, 3)" :label="`${byItem.get(row.item_code)?.item_name || ''} ${warehouseLabel(row.warehouse)}`" @open="openBulkOrigin(row)" /> {{ byItem.get(row.item_code)?.stock_uom }}</p>
        </section>
      </ReadBlock>
      <ReadBlock v-if="search && (balances.error || warehouses.error)" :reads="[warehouses, balances]" label="搜索结果的结存" />
      <UiDetailPanel :open="Boolean(selected)" :title="`${OBJECT_PROFILE_LABELS.object}档案 · ${selected ? batchLabel(selected) : ''}`" @close="update({ sel: undefined })">
        <CrystalProfileContent v-if="selected" :key="JSON.stringify([selected.name, date])" :batch="selected" step="" :as-of="date"
          :unique-crystal="hasUniqueLabel(selected)"
          @batch-saved="batches.reload()" @movement-saved="balances.reload()" />
      </UiDetailPanel>
    </template>
    <template #calc>
      <section class="inventory-detail-section">
        <p>{{ total }}</p>
        <p>按批次结存和入库月展示。{{ PRODUCTION_PAGE_CONFIG.scrap }}库另列。</p>
        <ul v-if="!selectedPlace">
          <li v-for="choice in cfg.furnaceSizes" :key="choice.value" class="inventory-detail-line">
            <button type="button" class="inv-text-button" @click="update({ size: choice.value, calc: undefined })">{{ choice.label }}</button>
            <strong>{{ rows.filter((row) => sizeOf(row.batch) === choice.value).length }} {{ piece }}</strong>
          </li>
        </ul>
        <RouterLink class="inv-text-button" to="/processing">领料与出片台账</RouterLink>
        <span aria-hidden="true"> · </span>
        <button v-if="groupsForCount.length" class="inv-text-button" type="button" @click="update({ count: showCount ? undefined : '1' })">看最近盘点对照</button>
        <StocktakeComparison v-if="showCount && groupsForCount.length" :key="segment" :groups="groupsForCount" :date="date"
          :batch-names="rows.map((row) => row.batch.name)" :piece="piece" details />
      </section>
    </template>
  </InventoryLedgerFrame>
</template>
