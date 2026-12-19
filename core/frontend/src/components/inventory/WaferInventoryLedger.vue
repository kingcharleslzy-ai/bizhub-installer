<script setup lang="ts">
import UiTabs from '@/components/ui/UiTabs.vue'
import { compareByInventory, compareByRecentHotness, useItemHotness } from '@/erpnext/itemHotness'
import { matrixStock } from '@/erpnext/inventoryProfile'
import UiButton from '@/components/ui/UiButton.vue'
import { computed, ref, toRef, watch } from 'vue'
import InventoryLedgerFrame from '@/components/InventoryLedgerFrame.vue'
import InventoryAsOfPicker from '@/components/InventoryAsOfPicker.vue'
import UiDetailPanel from '@/components/ui/UiDetailPanel.vue'
import UiNumberOrigin from '@/components/ui/UiNumberOrigin.vue'
import NumberOriginDrawer from '@/components/ui/NumberOriginDrawer.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { useGroupItems, useItemBalances, usePageWarehouses } from '@/erpnext/inventory'
import { useStockNumberOrigin } from '@/erpnext/numberOrigin'
import { useSalesReport, useStockShipments } from '@/erpnext/sales'
import { fmtMonthDay, fmtNumber, monthTitle } from '@/utils/salesDisplay'
import { monthEndText } from '@/utils/inventoryAsOf'
import { siteToday as today, useScopedRead } from '@/erpnext/documents'
import type { MatrixPageConfig } from '@/erpnext/inventoryProfile'
import { useInventoryRoute } from '@/erpnext/inventoryRoute'
import { STOCK_SPEC_FAMILY } from '@bizhub-desktop-profile/pageConfig'
import { formatSpecText, specMatcher } from '@/utils/spec'
import BatchFlow from './BatchFlow.vue'
import StocktakeComparison from './StocktakeComparison.vue'
import SubcontractingBatches from './SubcontractingBatches.vue'

const props = defineProps<{ page: MatrixPageConfig; date: string }>()
const cfg = props.page
const unit = cfg.pieceUnit || '片'
const countedLabel = cfg.countedLabel || '在库'
// 切出来之前那件原料叫什么，通用默认“原料”。
const cutSourceLabel = cfg.cutSourceLabel || '原料'
const { current, update, search, draft, searchOpen, pickDate } = useInventoryRoute()
const items = useGroupItems(cfg.itemGroup, true)
const warehouses = usePageWarehouses(cfg)
const warehouseNames = computed(() => (warehouses.data || []).map((row) => row.name))
const warehouseLabel = (name: string) => warehouses.data?.find((row) => row.name === name)?.warehouse_name || name
const subcontracting = computed(() => warehouseNames.value.filter((name) => cfg.subcontractingWarehouses?.includes(warehouseLabel(name))))
const itemCodes = computed(() => (items.data || []).map((row) => row.name))
const balances = useItemBalances(warehouseNames, itemCodes, toRef(props, 'date'), cfg)
const reads = [items, warehouses, balances]
const heat = useItemHotness()
const sort = ref('heat')
const matrix = computed(() => matrixStock(cfg, items.data || [], warehouses.data || [], balances.data || []))
const rows = computed(() => [...matrix.value.rows]
  .sort((a, b) => sort.value === 'heat' ? compareByRecentHotness(a, b, heat.map.value) : compareByInventory(a, b)))
const mainSpec = formatSpecText(STOCK_SPEC_FAMILY.primary)
const relatedSpec = formatSpecText(STOCK_SPEC_FAMILY.related)
const matchesPrimary = specMatcher(mainSpec)
function specText(label: string) {
  const spec = formatSpecText(label.replace(/\s+/g, '').replace(/片$/, ''))
  if (spec === STOCK_SPEC_FAMILY.primaryLabel) return mainSpec
  if (spec === STOCK_SPEC_FAMILY.relatedLabel) return relatedSpec
  return spec
}
const isMain = (text: string) => matchesPrimary(specText(text))
const shown = computed(() => {
  const needle = search.value.toLowerCase()
  return rows.value.filter((row) => needle
    ? row.label.toLowerCase().includes(needle) || formatSpecText(row.label).toLowerCase().includes(needle)
      || (needle === STOCK_SPEC_FAMILY.primaryLabel && isMain(row.label))
    : row.cells.some((qty) => qty !== 0))
})
const selected = computed(() => rows.value.find((row) => row.item.name === current('sel')
  || current('sel') === STOCK_SPEC_FAMILY.primaryLabel && isMain(row.label)))
const total = computed(() => rows.value.reduce((sum, row) => sum + row.counted, 0))
const stockTotal = computed(() => rows.value.reduce((sum, row) => sum + row.total, 0))
// 每格结存点开看来源：截止就是页面选的那天（今天＝截至现在，过去的日期＝那天收盘）；合计按算进合计的栏相加。
const origin = useStockNumberOrigin()
const originAsOf = computed(() => props.date === today() ? undefined : { date: props.date })
function openCellOrigin(row: (typeof rows.value)[number], index: number) {
  const parts = row.columns[index] || []
  void origin.open({
    label: `${row.label} · ${matrix.value.headers[index]?.label || ''}`, unit, asOf: originAsOf.value,
    cells: parts.map((part) => ({ item: row.item.name, warehouse: part.name, label: part.label })), expected: row.cells[index],
  })
}
function openTotalOrigin(row: (typeof rows.value)[number], all = false) {
  const parts = row.columns.flatMap((column, index) => !all && matrix.value.headers[index]?.counted === false ? [] : column)
  void origin.open({
    label: `${row.label} · ${all ? '总库存' : countedLabel + '合计'}`, unit, asOf: originAsOf.value,
    cells: parts.map((part) => ({ item: row.item.name, warehouse: part.name, label: part.label })), expected: all ? row.total : row.counted,
  })
}
const stats = computed(() => reads.every((read) => read.data != null && !read.error) ? [
  { label: countedLabel, value: `${fmtNumber(total.value, 2)} ${unit}` },
  { label: '总库存', value: `${fmtNumber(stockTotal.value, 2)} ${unit}` },
] : [])
const countGroups = computed(() => [{ label: cfg.title, warehouses: warehouseNames.value }])

// “可卖怎么算的”（老页做法）：主规格按栏逐项、其他规格按每个规格的可卖，逐项相加＝页头可卖；
// 不算可卖的栏（次品、废品）另列。每一项点开对应那一行。
const calcLines = computed(() => rows.value.flatMap((row) => isMain(row.label)
  ? cfg.columns.flatMap((col, index) => col.counted !== false && row.cells[index]
    ? [{ key: `${row.item.name}:${col.label}`, item: row.item.name, label: `${row.label} ${col.label}`, qty: row.cells[index] || 0 }] : [])
  : row.counted ? [{ key: row.item.name, item: row.item.name, label: `${row.label} ${countedLabel}`, qty: row.counted }] : []))
const asideLines = computed(() => rows.value.flatMap((row) => matrix.value.headers.flatMap((col, index) => col.counted === false && row.cells[index]
  ? [{ key: `${row.item.name}:${col.label}`, item: row.item.name, label: `${row.label} ${col.label}`, qty: row.cells[index] || 0 }] : [])))

const openMonth = ref('')
const readMonthEnds = ref(false)
const readProcessing = ref(false)
watch(() => selected.value?.item.name, (name) => {
  if (name) readMonthEnds.value = true
  openMonth.value = ''
}, { immediate: true })

const countedLabels = new Set(cfg.columns.filter((col) => col.counted !== false).flatMap((col) => col.warehouses))
const countedWarehouses = computed(() => readMonthEnds.value
  ? (warehouses.data || []).filter((row) => countedLabels.has(row.warehouse_name)).map((row) => row.name)
  : [])
const selectedIsMain = computed(() => Boolean(selected.value && isMain(selected.value.label)))
const relatedItem = computed(() => (items.data || []).find((item) => specText(item.item_name) === relatedSpec))

const siteDate = today()
const year = Number(siteDate.slice(0, 4))
const currentMonth = Number(siteDate.slice(5, 7))
const monthEnds = Array.from({ length: currentMonth - 1 }, (_, index) => {
  const end = monthEndText(new Date(year, currentMonth - index - 2, 1))
  const month = end.slice(0, 7)
  const read = useItemBalances(countedWarehouses, itemCodes, ref(end), `${cfg.key}:month-end`)
  return { month, end, read }
})
const monthRows = computed(() => monthEnds.map(({ month, read }) => {
  const ownCode = selected.value?.item.name
  const relatedCode = selectedIsMain.value ? relatedItem.value?.name : undefined
  let own = 0
  let related = 0
  for (const row of read.data || []) {
    if (row.item_code === ownCode) own += row.qty
    if (row.item_code === relatedCode) related += row.qty
  }
  return { month, read, own, related, total: own + related }
}))

interface ProcessingMonthSpec {
  month: string
  spec: string
  cut_quantity: number
}

interface ProcessingCutDay {
  business_date: string
  cut_quantity: number | null
}

interface ProcessingSourceRow {
  kind: string
  crystal: string | null
}

function toggleMonth(month: string) {
  readProcessing.value = true
  openMonth.value = openMonth.value === month ? '' : month
}

const processing = useScopedRead(() => readProcessing.value ? String(year) : '', () =>
  readProcessing.value ? useSalesReport<ProcessingMonthSpec>('Processing Monthly', { year, mode: 'specs' }) : undefined)
const monthDetail = useScopedRead(() => openMonth.value, () => {
  const range = monthEnds.find(({ month }) => month === openMonth.value)
  if (!range) return
  const dates: [string, string] = [`${range.month}-01`, range.end]
  return {
    deliveries: useStockShipments('Delivery Note', dates),
    invoices: useStockShipments('Sales Invoice', dates),
  }
})
const monthCutSpecs = computed(() => {
  if (!selected.value) return []
  const spec = specText(selected.value.label)
  // 老页从主规格的月底库存进去，可以看当月各规格的切割和销售。
  return (processing.value?.data?.result || []).filter((row) => row.month === openMonth.value
    && (selectedIsMain.value || specText(row.spec) === spec))
})
const monthCutDays = useScopedRead(
  () => JSON.stringify(monthCutSpecs.value.map(({ month, spec }) => [month, spec])),
  () => monthCutSpecs.value.map(({ month, spec }) => ({
    month, spec, read: useSalesReport<ProcessingCutDay>('Processing Monthly', { month, spec }),
  })),
)
const cutSourceFilters = computed(() => {
  const days = monthCutDays.value || []
  if (days.some(({ read }) => !read.data)) return []
  // 逐日报表标出有切割记录的日期，来源明细再按日期给实物编号。
  return days.flatMap(({ month, spec, read }) => (read.data?.result || [])
    .filter((row) => row.cut_quantity != null)
    .map(({ business_date }) => ({ month, spec, business_date })))
})
const monthCutSources = useScopedRead(
  () => JSON.stringify(cutSourceFilters.value),
  () => cutSourceFilters.value.map((filters) => ({
    spec: filters.spec, read: useSalesReport<ProcessingSourceRow>('Processing Monthly', filters),
  })),
)
const monthCutReads = computed(() => [
  ...(processing.value ? [processing.value] : []),
  ...(monthCutDays.value || []).map(({ read }) => read),
  ...(monthCutSources.value || []).map(({ read }) => read),
])
// 刷新小图标：结存和已展开的月底、切割、发货几份原地再读一次（不整页重载）。
const refreshing = computed(() => reads.some((read) => read.loading))
function refresh() {
  for (const read of reads) void read.reload()
  if (readMonthEnds.value) for (const { read } of monthEnds) void read.reload()
  for (const read of monthCutReads.value) void read.reload()
  void monthDetail.value?.deliveries.reload()
  void monthDetail.value?.invoices.reload()
}
const monthCuts = computed(() => {
  const crystalsBySpec = new Map<string, Set<string>>()
  for (const { spec, read } of monthCutSources.value || []) {
    for (const row of read.data?.result || []) {
      if (row.kind !== '切割') continue
      const crystals = crystalsBySpec.get(spec) || new Set<string>()
      const crystal = row.crystal?.trim()
      if (crystal) crystals.add(crystal)
      crystalsBySpec.set(spec, crystals)
    }
  }
  return monthCutSpecs.value.flatMap(({ spec, cut_quantity }) => {
    const crystals = crystalsBySpec.get(spec)
    return crystals ? [{ spec, quantity: cut_quantity, crystals: crystals.size }] : []
  })
    .sort((a, b) => b.quantity - a.quantity || b.crystals - a.crystals)
})

const monthSaleLines = computed(() => {
  const selection = selected.value
  const detail = monthDetail.value
  if (!selection || !detail?.deliveries.data || !detail.invoices.data) return []
  const waferItems = selectedIsMain.value ? items.data || [] : [selection.item]
  const specs = new Map(waferItems.map((item) => [item.name, specText(item.item_name)]))
  const shipments = [
    { type: 'Delivery Note', docs: detail.deliveries.data },
    { type: 'Sales Invoice', docs: detail.invoices.data },
  ]
  return shipments.flatMap(({ type, docs }) => docs.flatMap((doc) =>
    (doc.items || []).flatMap((item) => {
        // 已关联发货单的销售单明细随发货单统计。
      const spec = specs.get(item.item_code)
      const quantity = Number(item.stock_qty || 0)
      if (!spec || !quantity || item.delivery_note || item.dn_detail) return []
      return [{
        key: `${type}:${item.name}`, date: doc.posting_date, customer: doc.customer,
        label: doc.customer_name || '未标客户名称', spec, quantity,
      }]
    }))).sort((a, b) => b.date.localeCompare(a.date))
})
const monthSales = computed(() => {
  const totals = new Map<string, { customer: string; label: string; quantity: number }>()
  for (const { customer, label, quantity } of monthSaleLines.value) {
    const total = totals.get(customer) || { customer, label, quantity: 0 }
    total.quantity += quantity
    totals.set(customer, total)
  }
  return [...totals.values()].sort((a, b) => b.quantity - a.quantity || a.label.localeCompare(b.label, 'zh'))
})
</script>

<template>
  <InventoryLedgerFrame :title="cfg.title" :card-label="`${cfg.title}分规格库存`" :stats="stats" :stats-clickable="Boolean(stats.length)"
    search-label="搜索规格" search-placeholder="搜规格" :applied-query="search" v-model:query="draft" v-model:search-open="searchOpen"
    :calc-open="current('calc') === '1'" :calc-title="`${countedLabel}与总库存`" :calc-subtitle="date"
    @apply-search="update({ q: draft.trim(), sel: undefined })" @clear-search="update({ q: undefined, sel: undefined })"
    @open-calc="update({ calc: '1' })" @close-calc="update({ calc: undefined })" refresh :refreshing="refreshing" @refresh="refresh">
    <template #actions>
      <UiButton variant="secondary" to="/inventory/stocktake">盘点记录</UiButton>
    </template>
    <template #filters>
      <UiTabs v-model="sort" aria-label="规格排序" :tabs="[{ key: 'heat', label: '按常卖热度' }, { key: 'stock', label: '按库存数' }]" />
    </template>
    <template #filters-end>
      <InventoryAsOfPicker :model-value="date" @update:model-value="pickDate" />
    </template>
    <template #notices>
      <ReadBlock v-if="sort === 'heat' && heat.reads.some(read => read.error)" :reads="heat.reads" label="近 90 天出货" />
    </template>
    <ReadBlock :reads="reads" :label="`${cfg.title}结存`">
      <p v-if="!shown.length" class="inv-empty">没有符合条件的规格。</p>
      <div v-else class="inventory-table-scroll">
        <table class="inventory-table">
          <thead><tr><th>规格</th><th v-for="col in matrix.headers" :key="col.label" class="inv-num">{{ col.label }}</th><th class="inv-num">{{ countedLabel }}合计</th><th class="inv-num">总库存</th></tr></thead>
          <tbody>
            <tr v-for="row in shown" :key="row.item.name">
              <th scope="row"><button type="button" class="inv-text-button" @click="update({ sel: row.item.name })">{{ row.label }}</button></th>
              <td v-for="(cell, index) in row.cells" :key="index" class="inv-num">
                <UiNumberOrigin :value="fmtNumber(cell, 2)" :label="`${row.label} · ${matrix.headers[index]?.label || ''}`" @open="openCellOrigin(row, index)" />
              </td>
              <td class="inv-num"><strong><UiNumberOrigin :value="fmtNumber(row.counted, 2)" :label="`${row.label} · ${countedLabel}合计`" @open="openTotalOrigin(row)" /></strong></td>
              <td class="inv-num"><UiNumberOrigin :value="fmtNumber(row.total, 2)" :label="`${row.label} · 总库存`" @open="openTotalOrigin(row, true)" /></td>
            </tr>
          </tbody>
        </table>
      </div>
    </ReadBlock>
    <template #after>
      <NumberOriginDrawer :origin="origin" @close="origin.close()" />
      <section v-if="subcontracting.length && date === today()" class="inv-card inventory-detail-section">
        <SubcontractingBatches :key="subcontracting.join()" :warehouses="subcontracting" :date="date" title="在外镀膜与回收" summary />
      </section>
      <UiDetailPanel :open="Boolean(selected)" :title="selected?.label || ''" :subtitle="`截至 ${date}`" @close="update({ sel: undefined })">
        <template v-if="selected">
          <ReadBlock :reads="reads" label="规格库存构成">
            <section class="inventory-detail-section">
              <h3>库存构成 · {{ countedLabel }} {{ fmtNumber(selected.counted, 2) }} {{ unit }}</h3>
              <ul>
                <li v-for="(col, index) in matrix.headers" :key="col.label">
                  <div class="inventory-detail-line"><span>{{ col.label }}<small v-if="col.counted === false">（另计）</small></span><strong>{{ fmtNumber(selected.cells[index] || 0, 2) }} {{ unit }}</strong></div>
                  <p v-if="(selected.columns[index]?.length || 0) > 1">{{ selected.columns[index]?.map((row) => `${row.label} ${fmtNumber(row.qty, 2)}`).join(' · ') }}</p>
                </li>
              </ul>
            </section>
          </ReadBlock>
          <section class="inventory-detail-section">
            <h3>每月月底<template v-if="selectedIsMain">（含 {{ STOCK_SPEC_FAMILY.relatedLabel }}）</template></h3>
            <ReadBlock :reads="[items, warehouses]" label="月底库存">
              <dl v-if="monthRows.length" class="wafer-months">
                <div v-for="row in monthRows" :key="row.month" class="inventory-detail-line">
                  <dt>{{ monthTitle(row.month) }}</dt>
                  <dd>
                    <ReadBlock :reads="row.read" label="月底库存">
                      <button v-if="row.read.data" type="button" class="inv-num-button" :class="{ 'is-open': openMonth === row.month }"
                        :aria-label="`${monthTitle(row.month)}月底 ${fmtNumber(row.total, 2)} ${unit}，看当月切了什么、卖给谁`"
                        :aria-expanded="openMonth === row.month" @click="toggleMonth(row.month)">
                        {{ fmtNumber(row.total, 2) }} {{ unit }}
                      </button>
                      <small v-if="row.read.data && selectedIsMain">
                        {{ STOCK_SPEC_FAMILY.primaryLabel }} {{ fmtNumber(row.own, 2) }} · {{ STOCK_SPEC_FAMILY.relatedLabel }} {{ fmtNumber(row.related, 2) }}
                      </small>
                    </ReadBlock>
                  </dd>
                </div>
              </dl>
              <p v-else class="inventory-row-note">今年还没有过完的月份。</p>
            </ReadBlock>
            <section v-if="openMonth && monthDetail" class="wafer-month-detail" :aria-label="`${monthTitle(openMonth)}明细`">
              <h3>{{ monthTitle(openMonth) }}切了什么、卖给谁</h3>
              <ReadBlock :reads="monthCutReads" label="当月切割">
                <template v-if="processing?.data && monthCutReads.every((read) => read.data != null)">
                  <ul v-if="monthCuts.length" aria-label="当月切割">
                    <li v-for="row in monthCuts" :key="row.spec" class="inventory-detail-line">
                      <span>切 {{ formatSpecText(row.spec) }} · {{ fmtNumber(row.crystals) }} 块{{ cutSourceLabel }}</span>
                      <strong>{{ row.quantity ? `${fmtNumber(row.quantity, 2)} ${unit}` : '片数没报' }}</strong>
                    </li>
                  </ul>
                  <p v-else class="inventory-row-note">这个月没有切割记录</p>
                </template>
              </ReadBlock>
              <ReadBlock :reads="[monthDetail.deliveries, monthDetail.invoices]" label="当月销售">
                <ul v-if="monthSales.length" aria-label="当月销售按客户合计">
                  <li v-for="row in monthSales" :key="row.customer" class="inventory-detail-line">
                    <span>卖给 <RouterLink class="inv-text-button" :to="{ path: '/sales/customer', query: { customer: row.customer } }">{{ row.label }}</RouterLink></span>
                    <span>合计 {{ fmtNumber(row.quantity, 2) }} {{ unit }}</span>
                  </li>
                </ul>
                <ul v-if="monthSaleLines.length" aria-label="当月逐笔销售">
                  <li v-for="row in monthSaleLines" :key="row.key" class="inventory-detail-line">
                    <span>{{ fmtMonthDay(row.date) }} 卖给 <RouterLink class="inv-text-button" :to="{ path: '/sales/customer', query: { customer: row.customer } }">{{ row.label }}</RouterLink> · {{ row.spec }}</span>
                    <strong>{{ fmtNumber(row.quantity, 2) }} {{ unit }}</strong>
                  </li>
                </ul>
                <p v-else-if="monthDetail.deliveries.data && monthDetail.invoices.data" class="inventory-row-note">这个月没有{{ cfg.title }}销售</p>
              </ReadBlock>
              <p><UiButton :to="{ path: '/processing/finished', query: { month: openMonth } }">加工成品明细</UiButton></p>
            </section>
          </section>
          <section v-if="warehouseNames.length" class="inventory-detail-section">
            <h3>实盘对照</h3>
            <StocktakeComparison :key="selected.item.name" :groups="countGroups" :item="selected.item.name" :date="date" details />
          </section>
          <SubcontractingBatches v-if="subcontracting.length && date === today()" :key="`orders:${selected.item.name}`"
            :warehouses="subcontracting" :date="date" :item="selected.item.name" title="本规格外发镀膜批次" />
          <BatchFlow v-if="warehouseNames.length" :key="selected.item.name" :items="[selected.item]" :warehouses="warehouseNames"
            :as-of="date" :piece="unit" :count-pieces="false" :warehouse-label="warehouseLabel" compact />
        </template>
      </UiDetailPanel>
    </template>
    <template #calc>
      <section class="inventory-detail-section">
        <ul>
          <li v-for="(line, index) in calcLines" :key="line.key" class="inventory-detail-line">
            <button type="button" class="inv-text-button" @click="update({ sel: line.item, calc: undefined })">{{ index ? '+ ' : '' }}{{ line.label }}</button>
            <strong>{{ fmtNumber(line.qty, 2) }} {{ unit }}</strong>
          </li>
          <li class="inventory-detail-line"><span>= {{ countedLabel }}</span><strong>{{ fmtNumber(total, 2) }} {{ unit }}</strong></li>
        </ul>
        <template v-if="asideLines.length">
          <h3>另计（不算{{ countedLabel }}）</h3>
          <ul>
            <li v-for="line in asideLines" :key="line.key" class="inventory-detail-line">
              <button type="button" class="inv-text-button" @click="update({ sel: line.item, calc: undefined })">{{ line.label }}</button>
              <strong>{{ fmtNumber(line.qty, 2) }} {{ unit }}</strong>
            </li>
          </ul>
        </template>
        <div class="inventory-detail-line"><span>= 总库存</span><strong>{{ fmtNumber(stockTotal, 2) }} {{ unit }}</strong></div>
        <RouterLink class="inv-text-button" to="/processing/finished">加工成品明细</RouterLink>
      </section>
    </template>
  </InventoryLedgerFrame>
</template>

<style scoped>
.wafer-months {
  margin: 0;
  font-size: var(--ds-fs-caption);
}

.wafer-months > div {
  padding: var(--ds-space-2) 0;
}

.wafer-months > div + div {
  border-top: 1px solid var(--ds-line);
}

.wafer-months dt,
.wafer-months small {
  color: var(--ds-muted);
}

.wafer-months dd {
  margin: 0;
  text-align: right;
}

.wafer-months small {
  display: block;
  font-variant-numeric: tabular-nums;
}

.wafer-months .is-open {
  color: var(--ds-link);
  font-weight: var(--ds-weight-medium);
}

.wafer-months :deep(.read-block) {
  padding: 0;
  border: 0;
}

.wafer-month-detail {
  margin-top: var(--ds-space-3);
}
</style>
