<script setup lang="ts">
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { erpnextBoot } from '@/erpnext/session'
import { computed } from 'vue'
import DataView from '@/components/DataView.vue'
import UiTag from '@/components/ui/UiTag.vue'
import UiNumberOrigin from '@/components/ui/UiNumberOrigin.vue'
import type { PresentSpec } from '@/dataView'
import { fmtNumber, sayUom } from '@/utils/salesDisplay'
import type { CountLine } from '@/erpnext/consumables'
import type { StockBalance } from '@/erpnext/inventory'
import { siteToday, useViewList, useViewSource } from '@/erpnext/documents'
import type { OriginTarget } from '@/erpnext/numberOrigin'

const props = defineProps<{
  warehouse: string
  from: string
  to: string
  monthly?: boolean
  search: string
}>()
// 结存／期末那格点开看来源：交给页面打开“数字来源”卡（全站只一个抽屉外壳，在页面那一层）。
const emit = defineEmits<{ (event: 'origin', target: OriginTarget): void }>()
function openOrigin(row: StockBalance) {
  emit('origin', {
    label: `${row.item_name} · ${props.monthly ? '期末' : '结存'}`, unit: row.stock_uom,
    asOf: props.to === siteToday() ? undefined : { date: props.to },
    cells: [{ item: row.item_code, warehouse: props.warehouse }], expected: Number(row.bal_qty),
  })
}

// 页面取数合同（#4271）：结存、盘点差额按耗材页（inventory.misc）的登记读，总管照同一份取数。
const reportStart = props.monthly ? `${props.from.slice(0, 7)}-01` : props.from
const report = useViewSource<{ result: StockBalance[] }>('inventory.misc', 'balance',
  () => ({ warehouse: props.warehouse, from: reportStart, to: props.to, monthly: Number(Boolean(props.monthly)) }),
  { refetch: false, cacheKey: ['desktop-consumables-balance', erpnextBoot.value?.default_company, erpnextBoot.value?.user,
    props.warehouse, reportStart, props.to, Boolean(props.monthly)] })
const counts = useViewList<{ name: string; items?: CountLine[] }>('inventory.misc', 'counts',
  () => ({ from: props.from, to: props.to }), {
    immediate: Boolean(props.monthly),
    cacheKey: ['desktop-consumables-counts', erpnextBoot.value?.default_company || '', props.warehouse, props.from, props.to],
  })
const balances = computed(() => (report.data?.result || []).filter((row) => row.item_code && (props.monthly || Number(row.bal_qty)) && row.item_name.toLowerCase().includes(props.search.toLowerCase())))
const tableRows = computed(() => balances.value.map((row) => ({ ...row })))
const differences = computed(() => {
  const byItem = new Map<string, number[]>()
  // 盘点单整张读回，只看这个仓库的行。
  for (const { item_code, quantity_difference } of (counts.data || []).flatMap((doc) => (doc.items || []).filter((line) => line.warehouse === props.warehouse))) {
    const changes = byItem.get(item_code) || []
    changes.push(Number(quantity_difference ?? 0))
    byItem.set(item_code, changes)
  }
  return byItem
})
const spec: PresentSpec = {
  // 不写表名：上面的页签已经写着“车间余额／按月结存”，表名再写一遍还顶着边（12-14 实拍）。
  spec_version: 1, kind: 'table', title: '',
  columns: [
    { field: 'item_name', label: '物料' }, { field: 'stock_uom', label: '单位' },
    ...(props.monthly ? [
      { field: 'opening_qty', label: '期初', align: 'right' as const },
      { field: 'in_qty', label: '入库', align: 'right' as const },
      { field: 'out_qty', label: '出库', align: 'right' as const },
    ] : []),
    { field: 'bal_qty', label: props.monthly ? '期末' : '结存', align: 'right' },
    ...(props.monthly ? [{ field: 'difference', label: '盘点数量差', align: 'right' as const }] : []),
  ],
}
defineExpose({ refresh: () => Promise.allSettled([report.fetch(), ...(props.monthly ? [counts.fetch()] : [])]) })
</script>


<template>
  <ReadBlock :reads="monthly ? [report, counts] : report" :label="monthly ? '耗材月结' : '车间余额'">
    <div v-if="monthly" class="inventory-detail-section">
      <UiTag :meaning="differences.size ? 'done' : 'info'">{{ differences.size ? '已盘' : '未盘' }}</UiTag>
    </div>
    <DataView :spec="spec" :rows="tableRows" :row-key="(row) => String(row.item_code)" compact
      :empty-text="monthly ? '本月没有匹配的结存记录。' : '没有匹配的耗材结存。'">
      <template #cell-stock_uom="{ row }">{{ sayUom(row.stock_uom) }}</template>
      <template #cell-opening_qty="{ row }">{{ fmtNumber(row.opening_qty, 3) }}</template>
      <template #cell-in_qty="{ row }">{{ fmtNumber(row.in_qty, 3) }}</template>
      <template #cell-out_qty="{ row }">{{ fmtNumber(row.out_qty, 3) }}</template>
      <template #cell-bal_qty="{ row }"><strong><UiNumberOrigin :value="fmtNumber(row.bal_qty, 3)" :label="`${row.item_name} ${monthly ? '期末' : '结存'}`" @open="openOrigin(row)" /></strong></template>
      <template #cell-difference="{ row }">
        <template v-if="differences.has(row.item_code)">
          <UiTag v-for="(difference, index) in differences.get(row.item_code)" :key="index" :meaning="difference ? 'notice' : 'done'">{{ fmtNumber(difference, 3) }}</UiTag>
        </template>
        <span v-else>—</span>
      </template>
    </DataView>
  </ReadBlock>
</template>
