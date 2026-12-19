<script setup lang="ts">
import { computed, ref } from 'vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import MobilePager from './MobilePager.vue'
import { usePlatinumCategories } from '@/erpnext/platinumCategories'
import { useItemHotness, compareByRecentHotness } from '@/erpnext/itemHotness'
import { matrixStock } from '@/erpnext/inventoryProfile'
import { sayUom } from '@/utils/salesDisplay'
import MobileRow from './MobileRow.vue'
import MobileSection from './MobileSection.vue'
import { siteToday } from '@/erpnext/documents'
import { tagCategoryOfText } from '@bizhub-shared/businessIcons'
import { useBatchBalances, useBatchSize, useBatches, useGroupItems, useItemBalances, usePageWarehouses } from '@/erpnext/inventory'
import type { BatchPageConfig, InventoryPageConfig, MatrixPageConfig } from '@/erpnext/inventoryProfile'

const props = defineProps<{ page: InventoryPageConfig }>()
const unit = computed(() => props.page.pieceUnit || '件')
const asOf = ref(siteToday())
const category = props.page.form === 'category' ? usePlatinumCategories(props.page, asOf) : null
const warehouses = category?.warehouses || usePageWarehouses(props.page)
const heat = props.page.form === 'matrix' ? useItemHotness() : null
const expanded = ref('')
const fullName = computed(() => new Map((warehouses.data || []).map((row) => [row.warehouse_name, row.name])))
// 算进在库（可卖）合计的仓库：逐块、按类看 counted，规格×库位看列的 counted。
const countedNames = computed(() => {
  const page = props.page
  const names = page.form === 'matrix'
    ? page.columns.filter((column) => column.counted !== false).flatMap((column) => column.warehouses)
    : page.warehouses.filter((warehouse) => warehouse.counted !== false).map((warehouse) => warehouse.warehouse)
  return names.map((name) => fullName.value.get(name)).filter((name): name is string => Boolean(name))
})
const batches = props.page.form === 'batch' ? useBatchBalances(countedNames, asOf, 10, `mobile-${props.page.key}`) : null
const items = category?.items || useGroupItems(props.page.itemGroup, props.page.form === 'matrix')
// 逐块：按品类数（同电脑版逐批库存页页签），企业配了 sizedCategories 的品类再按每块大小分（大件、小件）。
const batchPage = props.page.form === 'batch' ? props.page as BatchPageConfig : null
const batchInfo = batchPage ? useBatches(computed(() => items.data), `mobile-${props.page.key}`, Boolean(batchPage.furnaceSizes?.length)) : null
const batchSize = batchPage ? useBatchSize(batchPage) : null
const itemCodes = computed(() => (items.data || []).map((item) => item.name))
const allNames = computed(() => (warehouses.data || []).map(w => w.name))
const balances = props.page.form === 'matrix' ? useItemBalances(allNames, itemCodes, asOf, props.page) : null
const stockReads = [...(category?.reads ?? [warehouses, items, batches, batchInfo, batchSize?.runs, balances])]
  .filter(read => read != null)
defineExpose({ stockReads })
const matrix = computed(() => props.page.form === 'matrix' && heat
  ? matrixStock(props.page, items.data || [], warehouses.data || [], balances?.data || []).rows
    .filter(row => row.cells.some(qty => qty !== 0)).sort((a, b) => compareByRecentHotness(a, b, heat.map.value)) : [])

const total = computed(() => {
  if (batches) return batches.data ? batches.data.length : null
  return balances?.data ? matrix.value.reduce((sum, row) => sum + row.counted, 0) : null
})
const stockTotal = computed(() => balances?.data ? matrix.value.reduce((sum, row) => sum + row.total, 0) : null)
const batchRows = computed(() => {
  if (batches && batchPage) {
    const infoOf = new Map((batchInfo?.data || []).map((batch) => [batch.name, batch]))
    const byLabel = new Map<string, number>()
    for (const row of batches.data || []) {
      const info = infoOf.get(row.batch_no)
      const category = info ? tagCategoryOfText(info.item_name) || info.item_name : '其他'
      const size = info && batchPage.sizedCategories?.includes(category) ? batchSize?.sizeOf(info) : ''
      const label = size ? `${size} ${category}` : category
      byLabel.set(label, (byLabel.get(label) || 0) + 1)
    }
    return [...byLabel].sort((a, b) => b[1] - a[1])
  }
  return []
})
const totalLabel = computed(() => (props.page.form === 'matrix' ? (props.page as MatrixPageConfig).countedLabel || '在库' : '在库'))
const num = (value: number) => value.toLocaleString('zh-CN', { maximumFractionDigits: 2 })
</script>

<template>
  <MobileSection :title="`${page.title}${total !== null ? `　${totalLabel} ${num(total)} ${unit}` : ''}`"
    :aside="stockTotal !== null ? `总库存 ${num(stockTotal)} ${unit}` : ''">
    <ReadBlock v-if="category" :reads="category.reads" :label="page.title">
      <MobilePager :items="category.categories.value" :page-size="8" v-slot="{ rows }">
        <template v-for="group in rows" :key="group.name">
          <MobileRow :title="group.name" :clickable="Boolean(group.subtypes.length)" :aria-expanded="group.subtypes.length ? expanded === group.name : undefined"
            :right="group.weightOnly ? num(category.stock(group).qty) + ' ' + sayUom(group.items[0]?.item.stock_uom || '') : num(category.stock(group).pieces) + ' ' + unit"
            @select="expanded = expanded === group.name ? '' : group.name" />
          <div v-if="expanded === group.name" class="mobile-subtypes">
            <MobileRow v-for="model in group.subtypes" :key="model.key" :title="model.label" :right="num(category.stock(model).pieces) + ' ' + unit" />
          </div>
        </template>
      </MobilePager>
    </ReadBlock>
    <ReadBlock v-else :reads="stockReads" :label="page.title">
      <template v-if="heat">
        <ReadBlock v-if="heat.reads.some(read => read.error)" :reads="heat.reads" label="近 90 天出货" />
        <MobilePager :items="matrix" :page-size="8" v-slot="{ rows }">
          <template v-for="row in rows" :key="row.code">
            <MobileRow :title="row.label" :right="`${totalLabel} ${num(row.counted)} ${unit}`"
              :right-sub="`总库存 ${num(row.total)} ${unit}`" clickable :aria-expanded="expanded === row.code"
              @select="expanded = expanded === row.code ? '' : row.code" />
            <div v-if="expanded === row.code" class="mobile-subtypes">
              <MobileRow v-for="part in row.columns.flat().filter(part => part.qty)" :key="part.name"
                :title="part.label" :right="num(part.qty) + ' ' + unit" />
            </div>
          </template>
        </MobilePager>
      </template>
      <MobilePager v-else :items="batchRows" :page-size="8" v-slot="{ rows }">
        <MobileRow v-for="[label, qty] in rows" :key="label" :title="label" :right="num(qty) + ' ' + unit" />
      </MobilePager>
    </ReadBlock>
  </MobileSection>
</template>

<style scoped>
.mobile-subtypes { padding-inline-start: var(--ds-space-4); }
</style>
