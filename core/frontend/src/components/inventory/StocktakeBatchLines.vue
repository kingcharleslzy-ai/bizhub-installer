<script setup lang="ts">
import { computed } from 'vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { batchLabel } from '@/erpnext/inventory'
import { fmtNumber } from '@/utils/salesDisplay'
import { useVoucherFields } from '@/erpnext/inventoryLifecycle'
import type { StocktakeItem } from '@/erpnext/inventoryStocktakes'

const props = defineProps<{ record: string; rows: StocktakeItem[] }>()
const names = computed(() => [...new Set(props.rows.flatMap((row) =>
  [row.current_serial_and_batch_bundle, row.serial_and_batch_bundle].filter((name): name is string => Boolean(name))))])
const bundles = useVoucherFields<{ name: string; entries: { batch_no: string; qty: number }[] }>(
  'Serial and Batch Bundle', [{ entries: ['batch_no', 'qty'] }], names, ['stocktake-detail', props.record],
)
const byName = computed(() => new Map((bundles.data || []).map((bundle) => [bundle.name, bundle.entries || []])))
const batchRows = computed(() => props.rows.flatMap((row) => {
  if (!row.batch_no && !row.current_serial_and_batch_bundle && !row.serial_and_batch_bundle) return []
  const before = row.current_serial_and_batch_bundle || ''
  const counted = row.serial_and_batch_bundle || ''
  const pack = (entries: { batch_no: string; qty: number }[]) => entries.filter((entry) => entry.batch_no).map((entry) =>
    `${batchLabel({ name: entry.batch_no, description: null })} · ${fmtNumber(Math.abs(Number(entry.qty)), 3)} ${row.stock_uom}`)
  return [{
    key: row.name,
    label: row.item_name,
    warehouse: row.warehouse.replace(/ - [^-]+$/, ''),
    before: before ? pack(byName.value.get(before) || []) : row.batch_no && row.current_qty
      ? pack([{ batch_no: row.batch_no, qty: row.current_qty }]) : [],
    counted: counted ? pack(byName.value.get(counted) || []) : row.batch_no && row.qty
      ? pack([{ batch_no: row.batch_no, qty: row.qty }]) : [],
  }]
}))
</script>

<template>
  <ReadBlock :reads="names.length ? bundles : []" label="盘点批次编号">
    <section v-if="batchRows.length" class="inventory-detail-section">
      <h3>编号核对</h3>
      <details v-for="row in batchRows" :key="row.key">
        <summary>{{ row.label }} · {{ row.warehouse }}</summary>
        <p>系统{{ row.before.length ? ` · ${row.before.join('、')}` : '未列编号' }}</p>
        <p>实盘{{ row.counted.length ? ` · ${row.counted.join('、')}` : '未列编号' }}</p>
      </details>
    </section>
  </ReadBlock>
</template>
