<script setup lang="ts">
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import { erpnextBoot } from '@/erpnext/session'
// 从 ERPNext 库存流水读取各单、货品和仓库的变动，按月折叠。
// 按类库存页先在同单同仓把各货品的克数和件数轧差。
// 按块库存页的重新包装用于换单位，仅在单件详情展示。
import ReadBlock from '@/erpnext/ReadBlock.vue'
import UiTag from '@/components/ui/UiTag.vue'
import { computed, ref, watch } from 'vue'
import MonthFoldList from '@/components/MonthFoldList.vue'
import { groupByMonth } from '@/composables/useMonthFold'
import type { TagMeaning } from '@/components/ui/tagMeaning'
import { fmtMonthDay, fmtNumber, sayUom } from '@/utils/salesDisplay'
import ErpnextOriginals from '@/components/ErpnextOriginals.vue'
import { useCall } from 'frappe-ui'
import { useErpTranslations } from '@/erpnext/inventory'
import { humanRemarks, thisYear } from '@/erpnext/documents'
import { sayLedgerMove } from '@/erpnext/sayings'
import { useVoucherFields } from '@/erpnext/inventoryLifecycle'
import { hasFlow, netWarehouseFlow, type FlowEntry, type FlowItem, type FlowRow, type WarehouseFlowRow } from '@/erpnext/inventoryWarehouseFlow'

const props = withDefaults(
  defineProps<{
  items: FlowItem[]
  warehouses: string[]
  asOf: string
  piece: string
  /** 逐块的货品才数“几块”（一行流水一块）；按数量记的（如按片计数）不数。 */
  countPieces?: boolean
  /** 放在右栏详情里：窄，三列（日期、事、数量）。 */
  compact?: boolean
  /** 按仓库显示库存流水，含重新包装的投入及产出。 */
  includeRepack?: boolean
  /** 年度流水按单、仓库合计克数与件数。 */
  warehouseNet?: boolean
  visibleItems?: string[]
  showLoss?: boolean
  warehouseLabel: (warehouse: string) => string
}>(),
  { countPieces: true, compact: false },
)

const scope = [erpnextBoot.value?.default_company || '', props.warehouses, props.asOf, props.items.map((item) => item.name), props.warehouseNet]
// 保留原生明细方向，投入和留料即便用了同一货品号也不会在取数时先相抵。
const flowGroup = ['voucher_type', 'voucher_no', 'posting_date', 'item_code', 'warehouse',
  ...(props.warehouseNet ? ['voucher_detail_no'] : [])]
const flow = useCall<FlowRow[], Record<string, unknown>>({
  url: '/api/v2/method/frappe.client.get_list',
  method: 'POST',
  params: () => ({
    doctype: 'Stock Ledger Entry',
    fields: [...flowGroup, { COUNT: 'name', as: 'n' }, { SUM: 'actual_qty', as: 'qty' }, { MAX: 'qty_after_transaction', as: 'after' }],
    filters: [
      // 配置外的仓库也参与判断凭证是否跨仓，展示仍按页面配置。
      props.warehouseNet ? ['company', '=', erpnextBoot.value?.default_company || ''] : ['warehouse', 'in', props.warehouses],
      ['item_code', 'in', props.items.map((item) => item.name)],
      ['is_cancelled', '=', 0],
      ['posting_date', 'between', [`${props.asOf.slice(0, 4)}-01-01`, props.asOf]],
    ],
    group_by: flowGroup.join(','),
    order_by: 'posting_date desc,voucher_no desc,item_code,warehouse',
    limit_page_length: 10000,
  }),
  immediate: false,
  refetch: false,
  cacheKey: ['desktop-inventory-stock-flow', JSON.stringify(scope)],
})
watch(
  () => [props.warehouses.join(), props.items.map((item) => item.name).join(), props.asOf],
  () => { if (props.warehouses.length && props.items.length) flow.fetch() },
  { immediate: true },
)
const itemOf = computed(() => new Map(props.items.map((i) => [i.name, i])))
const flowRows = computed(() => (flow.data || []).filter((row) => itemOf.value.has(row.item_code)))
const nos = (type: string) => computed(() => [...new Set(flowRows.value.filter((row) => row.voucher_type === type).map((row) => row.voucher_no))])
const entryNos = nos('Stock Entry')
const deliveryNos = nos('Delivery Note')
const salesNos = nos('Sales Invoice')
const recoNos = nos('Stock Reconciliation')
const entryFields = ['stock_entry_type', 'purpose', 'remarks']
if (props.warehouseNet) entryFields.push('bizhub_source_key', 'bizhub_source')
if (props.showLoss) entryFields.push('bizhub_reported_loss_g')
const entries = useVoucherFields<FlowEntry & { name: string; stock_entry_type: string; remarks?: string; bizhub_reported_loss_g?: number }>('Stock Entry', entryFields, entryNos, scope)
const deliveries = useVoucherFields<{ name: string; customer_name: string; is_return: number }>('Delivery Note', ['customer_name', 'is_return'], deliveryNos, scope)
const sales = useVoucherFields<{ name: string; customer_name: string; is_return: number }>('Sales Invoice', ['customer_name', 'is_return'], salesNos, scope)
const recos = useVoucherFields<{ name: string; purpose: string }>('Stock Reconciliation', ['purpose'], recoNos, scope)
const reads = computed(() => [flow, ...(entryNos.value.length ? [entries] : []),
  ...(deliveryNos.value.length ? [deliveries] : []), ...(salesNos.value.length ? [sales] : []),
  ...(recoNos.value.length ? [recos] : []),
])
const entryOf = computed(() => new Map((entries.data || []).map((e) => [e.name, e])))
const openingRecos = computed(() => new Set((recos.data || []).filter((r) => r.purpose === 'Opening Stock').map((r) => r.name)))
const deliveryOf = computed(() => new Map([...(deliveries.data || []), ...(sales.data || [])].map((d) => [d.name, d])))
const t = useErpTranslations(() => [...flowRows.value.map((r) => r.voucher_type), ...(entries.data || []).map((e) => e.stock_entry_type)], JSON.stringify(scope))

interface Line {
  key: string
  doctype: string
  voucher: string
  /** 库存凭证的依据（详情窄版才显示）。 */
  remarks: string
  date: string
  what: string
  meaning: TagMeaning
  loss: number
  item: string
  where: string
  count: string
  qty: number
  pieces: number
  /** 差额为零的盘点、期初写“结存 X”。 */
  balance: number | null
  uom: string
}
const visibleRows = computed<(FlowRow | WarehouseFlowRow)[]>(() => props.warehouseNet
  ? netWarehouseFlow(flowRows.value, itemOf.value, entryOf.value, props.warehouses, props.piece, props.visibleItems)
  : flowRows.value.filter((r) => (props.includeRepack || props.compact || entryOf.value.get(r.voucher_no)?.purpose !== 'Repack')
      && (r.voucher_type === 'Stock Reconciliation' || hasFlow(r.qty))))

const lines = computed<Line[]>(() =>
  visibleRows.value
    .map((r) => {
      const item = itemOf.value.get(r.item_code)
      const pieces = 'pieces' in r ? r.pieces : 0
      const inward = (r.qty || pieces) >= 0
      const { action: what } = sayLedgerMove({
        voucherType: r.voucher_type,
        qty: r.qty || pieces,
        entry: entryOf.value.get(r.voucher_no),
        party: deliveryOf.value.get(r.voucher_no),
        opening: openingRecos.value.has(r.voucher_no),
        repackLabel: props.includeRepack || props.warehouseNet ? '重新包装' : '换单位',
      }, t)
      // 盘点、期初：按批次记的有“差”（数量），照进出说；不分批次的差记 0，就说盘完的“结存 X”。
      const counted = r.voucher_type === 'Stock Reconciliation' && Math.abs(r.qty) < 0.0005 && !pieces
      const mixedDirections = r.qty * pieces < 0
      return {
        key: 'key' in r ? r.key : `${r.voucher_no}|${r.item_code}|${r.warehouse}`,
        doctype: r.voucher_type,
        voucher: r.voucher_no,
        remarks: r.voucher_type === 'Stock Entry' ? humanRemarks(entryOf.value.get(r.voucher_no)?.remarks) : '',
        date: r.posting_date,
        what,
        meaning: r.voucher_type === 'Stock Reconciliation' ? 'notice'
          : deliveryOf.value.has(r.voucher_no) ? 'done' : inward ? 'done' : 'info',
        item: 'itemCodes' in r ? r.itemCodes.map((code) => itemOf.value.get(code)?.item_name || code).join('、') : item?.item_name || r.item_code,
        loss: Number(entryOf.value.get(r.voucher_no)?.bizhub_reported_loss_g || 0),
        where: `${counted || mixedDirections ? '' : inward ? '进' : '出'}${props.warehouseLabel(r.warehouse)}`,
        // 盘点那一行的数量是盘出来的差，块数没意义，不写。
        count: r.voucher_type === 'Stock Reconciliation' || !props.countPieces ? '' : `${r.n} ${props.piece}`,
        qty: counted ? 0 : r.qty,
        pieces,
        balance: counted ? r.after : null,
        uom: props.warehouseNet && !counted ? '克' : sayUom(item?.stock_uom || ''),
      }
    }),
)
// 折克、轧差后只在显示前去掉浮点尾差，保留原数加总。
const flowQty = (qty: number) => fmtNumber(props.warehouseNet ? Number(qty.toPrecision(15)) : qty, 2)

const months = computed(() => groupByMonth(lines.value, (line) => line.date).map((group) => {
  const totals = new Map<string, { inward: number; outward: number }>()
  const losses = new Map<string, number>()
  const add = (unit: string, qty: number) => {
    if (!qty) return
    const quantity = totals.get(unit) || { inward: 0, outward: 0 }
    if (qty > 0) quantity.inward += qty
    if (qty < 0) quantity.outward -= qty
    totals.set(unit, quantity)
  }
  for (const line of group.rows) {
    add(line.uom, line.qty)
    add(props.piece, line.pieces)
    if (line.loss) losses.set(line.voucher, line.loss)
  }
  const summary = [...totals].map(([unit, qty]) => `进 ${flowQty(qty.inward)} ${unit} · 出 ${flowQty(qty.outward)} ${unit}`)
  if (losses.size) summary.push(`损耗 ${flowQty([...losses.values()].reduce((sum, loss) => sum + loss, 0))} 克`)
  return { ...group, summary: summary.join(' · ') }
}))
const expanded = ref(new Set<string>())
function rowToggled(key: string, event: Event) {
  if ((event.currentTarget as HTMLDetailsElement).open) expanded.value.add(key)
  else expanded.value.delete(key)
}
</script>

<template>
  <ReadBlock :reads="reads" label="库存流水">
    <MonthFoldList :groups="months" :reference-year="thisYear()" :reset-key="asOf" empty-text="这一年没有进出记录。">
      <template #summary="{ group }">{{ group.summary }}</template>
      <template #month="{ group }">
        <ul class="inv-rows">
          <li v-for="line in group.rows" :key="line.key" class="inventory-flow-line">
            <details @toggle="rowToggled(line.key, $event)">
              <summary class="inv-row inventory-flow-row">
                <span class="inv-row__date">{{ fmtMonthDay(line.date) }}</span>
                <span><UiTag :meaning="line.meaning">{{ line.what }}</UiTag> {{ line.where }}<br v-if="!compact"><small v-if="!compact">{{ line.item }}</small></span>
                <span class="inv-num">{{ line.count }}</span>
                <span class="inv-num">
                  <template v-if="line.balance !== null">结存 {{ fmtNumber(line.balance, 3) }} {{ line.uom }}</template>
                  <template v-else>
                    <span v-if="line.qty || !line.pieces">{{ flowQty(line.qty) }} {{ line.uom }}</span>
                    <span v-if="line.pieces"> {{ flowQty(line.pieces) }} {{ piece }}</span>
                  </template>
                </span>
              </summary>
              <section class="inventory-detail-section">
                <p v-if="line.remarks">{{ line.remarks }}</p>
                <p v-if="line.loss">凭证记录损耗 {{ flowQty(line.loss) }} 克</p>
                <NativeDocEditPanel view :doctype="line.doctype" :name="line.voucher" @saved="flow.reload(); entries.reload()" />
              </section>
              <ErpnextOriginals view="inventory" v-if="expanded.has(line.key)" :doctype="line.doctype" :name="line.voucher" />
            </details>
          </li>
        </ul>
      </template>
    </MonthFoldList>
  </ReadBlock>
</template>
