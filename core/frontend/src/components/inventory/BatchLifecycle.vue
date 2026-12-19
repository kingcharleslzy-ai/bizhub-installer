<script setup lang="ts">
import ReadBlock from '@/erpnext/ReadBlock.vue'
import UiTag from '@/components/ui/UiTag.vue'
import { computed } from 'vue'
import MonthFoldList from '@/components/MonthFoldList.vue'
import { groupByMonth } from '@/composables/useMonthFold'
import type { BatchPageConfig } from '@/erpnext/inventoryProfile'
import { sayDay, thisYear } from '@/erpnext/documents'
import { fmtNumber, sayUom } from '@/utils/salesDisplay'
import { useErpTranslations, batchLabel, useLifecycleMoves, type BatchInfo, type GroupItem } from '@/erpnext/inventory'
import { sayLedgerMove } from '@/erpnext/sayings'
import { lifecycleOf, lifecycleEntryFields, type LifecycleEntry, useVoucherFields, type Lifecycle } from '@/erpnext/inventoryLifecycle'

const props = defineProps<{
  page: BatchPageConfig
  status?: Lifecycle
  warehouses: string[]
  items: GroupItem[]
  batches: BatchInfo[]
  date: string
  warehouseLabel: (warehouse: string) => string
}>()
const emit = defineEmits<{ select: [batch: string] }>()
const scope = [props.page.key, props.date, props.warehouses]
const moves = useLifecycleMoves(props.items.map((item) => item.name), props.warehouses, props.date)
const stockEntries = computed(() => [...new Set((moves.data || []).filter((row) => row.voucher_type === 'Stock Entry').map((row) => row.voucher_no))])
const deliveries = computed(() => [...new Set((moves.data || []).filter((row) => row.voucher_type === 'Delivery Note').map((row) => row.voucher_no))])
const invoices = computed(() => [...new Set((moves.data || []).filter((row) => row.voucher_type === 'Sales Invoice').map((row) => row.voucher_no))])
const entries = useVoucherFields<LifecycleEntry>('Stock Entry', lifecycleEntryFields, stockEntries, scope)
const delivery = useVoucherFields<{ name: string; customer_name: string; is_return: number }>('Delivery Note', ['customer_name', 'is_return'], deliveries, scope)
const invoice = useVoucherFields<{ name: string; customer_name: string; is_return: number }>('Sales Invoice', ['customer_name', 'is_return'], invoices, scope)
const reads = computed(() => [moves, ...(stockEntries.value.length ? [entries] : []), ...(deliveries.value.length ? [delivery] : []), ...(invoices.value.length ? [invoice] : [])])
const t = useErpTranslations(() => [
  ...(entries.data || []).map((entry) => entry.stock_entry_type),
  ...(moves.data || []).map((move) => move.voucher_type),
], JSON.stringify(scope))
const ready = computed(() => reads.value.every((read) => read.data != null))
const rows = computed(() => {
  if (!ready.value) return []
  const byBatch = new Map(props.batches.map((batch) => [batch.name, batch]))
  const byItem = new Map(props.items.map((item) => [item.name, item]))
  const entryOf = new Map((entries.data || []).map((entry) => [entry.name, entry]))
  const customers = new Map([...(delivery.data || []), ...(invoice.data || [])].map((doc) => [doc.name, doc]))
  const counted = new Set((moves.data || []).filter((row) => row.type_of_transaction === 'Inward').flatMap((row) =>
    (row.entries || []).map((entry) => JSON.stringify([row.voucher_no, row.warehouse, entry.batch_no])),
  ))
  return (moves.data || []).flatMap((move) => (move.entries || []).flatMap((entry) => {
    const batch = byBatch.get(entry.batch_no)
    if (!batch) return []
    const key = JSON.stringify([move.voucher_no, move.warehouse, entry.batch_no])
    const stockEntry = entryOf.get(move.voucher_no)
    const customer = customers.get(move.voucher_no)
    const status = lifecycleOf(move, entry.batch_no, stockEntry, props.page.lifecycle, counted.has(key), customer)
    const label = batchLabel(batch)
    if (props.status && (status?.value !== props.status || customer?.is_return)) return []
    const inward = move.type_of_transaction === 'Inward'
    const action = sayLedgerMove({
      voucherType: move.voucher_type,
      qty: inward ? 1 : -1,
      entry: stockEntry,
      party: customer,
    }, t)
    const what = customer?.is_return ? action.action : status?.label || action.groupAction
    return [{
      key: `${move.name}|${entry.name}`, batch, label, what,
      meaning: status?.meaning || (inward ? 'done' as const : 'info' as const),
      side: status?.side || `${inward ? '进' : '出'}${props.warehouseLabel(move.warehouse)}`,
      date: move.posting_datetime.slice(0, 10),
      qty: fmtNumber(Math.abs(entry.qty), 3), uom: sayUom(byItem.get(batch.item)?.stock_uom || ''),
    }]
  }))
})
const months = computed(() => groupByMonth(rows.value, (row) => row.date))
</script>

<template>
  <ReadBlock :reads="reads" label="批次状态流水">
    <MonthFoldList :groups="months" :reference-year="thisYear()" :reset-key="status || date" empty-text="这段时间没有符合条件的记录。">
      <template #summary="{ group }">{{ group.rows.length }} 次</template>
      <template #month="{ group }">
        <ul class="inv-rows">
          <li v-for="row in group.rows" :key="row.key">
            <button type="button" class="inv-row inventory-rough-row" @click="emit('select', row.batch.name)">
              <span class="inv-row__date">{{ sayDay(row.date) }}</span>
              <span>{{ row.label }} <UiTag :meaning="row.meaning">{{ row.what }}</UiTag></span>
              <span>{{ row.side }}</span>
              <span class="inv-num">{{ row.qty }} {{ row.uom }}</span>
            </button>
          </li>
        </ul>
      </template>
    </MonthFoldList>
  </ReadBlock>
</template>
