<script setup lang="ts">
import ReadBlock from '@/erpnext/ReadBlock.vue'
import UiTag from '@/components/ui/UiTag.vue'
import { computed } from 'vue'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import { sayDay } from '@/erpnext/documents'
import { fmtNumber, sayUom } from '@/utils/salesDisplay'
import { useVoucherFields } from '@/erpnext/inventoryLifecycle'
import { stocktakeTitle, useStocktakes } from '@/erpnext/inventoryStocktakes'

const props = defineProps<{
  groups: { label: string; warehouses: string[] }[]
  date: string
  item?: string
  details?: boolean
  batchNames?: string[]
  piece?: string
}>()

const take = useStocktakes([...new Set(props.groups.flatMap((g) => g.warehouses))], props.date, props.item)
const selected = computed(() => props.batchNames && new Set(props.batchNames))
const bundleNames = computed(() => !selected.value ? [] : [...new Set((take.data || []).flatMap((doc) => (doc.items || [])
  .filter((row) => !row.batch_no && props.groups.some((group) => group.warehouses.includes(row.warehouse)) && (!props.item || row.item_code === props.item))
  .flatMap((row) => [row.serial_and_batch_bundle, row.current_serial_and_batch_bundle].filter((name): name is string => Boolean(name)))))])
const bundles = useVoucherFields<{ name: string; entries: { batch_no: string; qty: number }[] }>(
  'Serial and Batch Bundle', [{ entries: ['batch_no', 'qty'] }], bundleNames, [props.groups, props.date, props.item || ''],
)
const bundleByName = computed(() => new Map((bundles.data || []).map((bundle) => [bundle.name, bundle.entries || []])))
const bundleRows = (name: string | null) => (bundleByName.value.get(name || '') || []).filter((row) => selected.value?.has(row.batch_no))
const sum = (rows: { qty: number }[]) => rows.reduce((total, row) => total + Math.abs(Number(row.qty)), 0)
const records = computed(() => (take.data || []).map((doc) => ({
  ...doc,
  groups: props.groups.map((group) => {
    const rows = (doc.items || []).filter((row) => group.warehouses.includes(row.warehouse) && (!props.item || row.item_code === props.item))
      .flatMap((row) => {
        if (!selected.value) return [row]
        if (row.batch_no) return selected.value.has(row.batch_no) ? [row] : []
        const before = bundleRows(row.current_serial_and_batch_bundle)
        const counted = bundleRows(row.serial_and_batch_bundle)
        if (!before.length && !counted.length) return []
        return [{ ...row, current_qty: !row.current_serial_and_batch_bundle && row.current_qty ? null : sum(before), qty: sum(counted) }]
      })
    const units = new Map<string, { unit: string; before: number | null; counted: number }>()
    for (const row of rows) {
      const unit = row.stock_uom || ''
      const total = units.get(unit) || { unit, before: 0, counted: 0 }
      total.before = total.before == null || row.current_qty == null ? null : total.before + Number(row.current_qty)
      total.counted += Number(row.qty)
      units.set(unit, total)
    }
    const beforeBatches = new Set<string>()
    const countedBatches = new Set<string>()
    for (const row of rows) {
      for (const entry of bundleRows(row.current_serial_and_batch_bundle)) if (entry.qty) beforeBatches.add(entry.batch_no)
      for (const entry of bundleRows(row.serial_and_batch_bundle)) if (entry.qty) countedBatches.add(entry.batch_no)
      if (row.batch_no && row.current_qty) beforeBatches.add(row.batch_no)
      if (row.batch_no && row.qty) countedBatches.add(row.batch_no)
    }
    return { label: group.label, rows, units: [...units.values()], beforeBatches: beforeBatches.size, countedBatches: countedBatches.size }
  }).filter((group) => group.rows.length),
})).filter((record) => record.groups.length))
const difference = (record: (typeof records.value)[number]) => {
  const rows = record.groups.flatMap((group) => group.rows)
  const changed = rows.filter((row) => row.current_qty != null && Math.abs(row.qty - row.current_qty) >= 0.0005).length
  if (changed) return `${changed} 项有差异`
  return rows.some((row) => row.current_qty == null) ? '有项目只记了实盘数' : '账实一致'
}
</script>

<template>
  <ReadBlock :reads="bundleNames.length ? [take, bundles] : take" label="盘点对照">
  <p v-if="!records.length" class="stk-muted">这一范围没有已提交的盘点记录。</p>
  <div v-else class="stk-list">
    <details v-for="record in records" :key="record.name" open class="stk-record">
      <summary class="stk-toggle">{{ sayDay(record.posting_date) }} 实盘对照<span class="stk-diff">{{ difference(record) }}</span></summary>
      <section v-for="group in record.groups" :key="group.label" class="stk-group">
        <h4 v-if="groups.length > 1" class="stk-group-title">{{ group.label }}</h4>
        <p v-if="piece && (group.beforeBatches || group.countedBatches)" class="stk-line">
          按编号对照 · 系统 {{ group.beforeBatches }} {{ piece }} · 实盘 {{ group.countedBatches }} {{ piece }}
        </p>
        <p v-for="total in group.units" :key="total.unit" class="stk-total">
          <span v-if="total.before != null">系统 {{ fmtNumber(total.before, 2) }} {{ sayUom(total.unit) }}</span>
          <span>实盘 {{ fmtNumber(total.counted, 2) }} {{ sayUom(total.unit) }}</span>
          <UiTag :meaning="total.before == null ? 'info' : Math.abs(total.counted - total.before) < 0.0005 ? 'done' : 'notice'">
            {{ stocktakeTitle(total.before, total.counted, total.unit) }}
          </UiTag>
        </p>
        <ul v-if="details" class="stk-rows">
          <li v-for="row in group.rows" :key="row.name" class="stk-row">
            <span>{{ row.item_name }} · {{ row.warehouse }}</span>
            <span class="stk-num">{{ row.current_qty == null ? '未记录' : fmtNumber(row.current_qty, 2) }} → {{ fmtNumber(row.qty, 2) }} {{ sayUom(row.stock_uom) }} · {{ stocktakeTitle(row.current_qty, row.qty, row.stock_uom) }}</span>
          </li>
        </ul>
      </section>
      <NativeDocEditPanel view doctype="Stock Reconciliation" :name="record.name" label="打开盘点原单" @saved="take.reload()" />
    </details>
  </div>
  </ReadBlock>
</template>

<style scoped>
.stk-muted { color: var(--ds-muted); }
.stk-record { padding: var(--ds-space-2) 0; border-top: 1px solid var(--ds-line); }
.stk-toggle { cursor: pointer; font-weight: var(--ds-weight-medium); }
.stk-diff { margin-left: var(--ds-space-2); color: var(--ds-muted); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-regular); }
.stk-group { margin-top: var(--ds-space-2); }
.stk-group-title { margin: 0; font-weight: var(--ds-weight-medium); }
.stk-line { margin: 0; padding: 2px 0; color: var(--ds-muted); }
.stk-total { display: flex; flex-wrap: wrap; align-items: baseline; gap: var(--ds-space-1) var(--ds-space-3); margin: 0; padding: 2px 0; color: var(--ds-muted); font-variant-numeric: tabular-nums; }
.stk-rows { margin: 0; padding: 0; list-style: none; color: var(--ds-muted); }
.stk-row { display: flex; flex-wrap: wrap; justify-content: space-between; gap: var(--ds-space-3); padding: var(--ds-space-1) 0; border-top: 1px solid var(--ds-line); }
.stk-num { font-variant-numeric: tabular-nums; }
</style>
