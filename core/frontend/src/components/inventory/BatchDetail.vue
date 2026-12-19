<script setup lang="ts">
// 一个批次的详情：现在在哪、多少数量、哪天入库，下面是它的来龙去脉（ERPNext“序列号和批号”记录，一张单一行），
// 最后是起这个批次那张单及批次上的原图。
import ReadBlock from '@/erpnext/ReadBlock.vue'
import UiSourceTag from '@/components/ui/UiSourceTag.vue'
import UiTag from '@/components/ui/UiTag.vue'
import { useDocumentSourceOrigin } from '@/erpnext/sourceOrigin'
import { computed, watch } from 'vue'
import { useList } from 'frappe-ui'
import ErpnextOriginals from '@/components/ErpnextOriginals.vue'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import { humanRemarks, sayDay } from '@/erpnext/documents'
import { eventPlainText } from '@/erpnext/companyActivity'
import { useErpTranslations, useBatchMoves, type BatchInfo, type BatchMove } from '@/erpnext/inventory'
import { fmtNumber, sayUom } from '@/utils/salesDisplay'
import { sayLedgerMove } from '@/erpnext/sayings'
import { lifecycleOf, lifecycleEntryFields, type LifecycleEntry, useVoucherFields } from '@/erpnext/inventoryLifecycle'

import type { LifecycleConfig } from '@bizhub-shared/businessIcons'

const props = defineProps<{
  batch: BatchInfo
  uom: string
  /** 截至那天在哪几个仓库、各多少（页面已经读好的）。 */
  places?: { label: string; qty: number }[]
  asOfLabel?: string
  asOf?: string
  lifecycle?: LifecycleConfig
  furnaceLabel?: string
  /** ERPNext 仓库名 → 页面说法。 */
  warehouseLabel: (warehouse: string) => string
}>()

const moves = useBatchMoves(props.batch.name)
// v2 列表接口回来的是 { data: [...] }，也可能已经拆好；两种都认。
const moveRows = computed<BatchMove[]>(() => (Array.isArray(moves.data) ? moves.data : ((moves.data as unknown as { data?: BatchMove[] })?.data ?? [])))
const voucherNos = (type: string) => [...new Set(moveRows.value.filter((m) => m.voucher_type === type).map((m) => m.voucher_no))]
// 库存凭证的类型（批次入库、销售出库等）和发货单的客户，各一次列表读回来。
const entries = useVoucherFields<LifecycleEntry>('Stock Entry', [...lifecycleEntryFields, 'remarks'],
  computed(() => voucherNos('Stock Entry')), [props.batch.name])
const deliveries = useList<{ name: string; customer_name: string; is_return: 0 | 1 }>({
  doctype: 'Delivery Note',
  fields: ['name', 'customer_name', 'is_return'],
  filters: () => ({ name: ['in', voucherNos('Delivery Note')] }) as never,
  limit: 200,
  immediate: false,
  cacheKey: ['desktop-batch-delivery-vouchers', props.batch.name],
})
const reconciliationNames = computed(() => voucherNos('Stock Reconciliation'))
const reconciliationComments = useList<{ name: string; reference_name: string; content: string; creation: string }>({
  doctype: 'Comment',
  fields: ['name', 'reference_name', 'content', 'creation'],
  filters: () => ({
    reference_doctype: 'Stock Reconciliation',
    comment_type: 'Comment',
    reference_name: ['in', reconciliationNames.value],
  }) as never,
  orderBy: 'creation desc, name desc',
  limit: 500,
  immediate: false,
  cacheKey: ['desktop-batch-reconciliation-comments', props.batch.name],
})
watch(
  () => moves.data,
  () => {
    if (voucherNos('Delivery Note').length) deliveries.fetch()
    if (reconciliationNames.value.length) reconciliationComments.fetch()
  },
  { immediate: true },
)
const entryByName = computed(() => new Map((entries.data || []).map((entry) => [entry.name, entry])))
const invoiceNames = computed(() => voucherNos('Sales Invoice'))
const invoices = useVoucherFields<{ name: string; customer_name: string; is_return: number }>('Sales Invoice', ['customer_name', 'is_return'], invoiceNames, [props.batch.name])
const customerOf = computed(() => new Map([...(deliveries.data || []), ...(invoices.data || [])].map((d) => [d.name, d])))
const timelineReads = computed(() => [
  moves, ...(voucherNos('Stock Entry').length ? [entries] : []),
  ...(voucherNos('Delivery Note').length ? [deliveries] : []),
  ...(invoiceNames.value.length ? [invoices] : []),
  ...(reconciliationNames.value.length ? [reconciliationComments] : []),
])
function reconciliationCommentText(content: string): string {
  const doc = new DOMParser().parseFromString(content, 'text/html')
  const draft = doc.querySelector<HTMLElement>('[data-stocktake-draft]')
  if (draft) return humanRemarks(draft.querySelector('[data-stocktake-remarks]')?.textContent || '')
  const unescaped = content.replace(/\\([\\`*_])/g, '$1')
  const stripped = unescaped.replace(/（统一更正入口，[^）]*）\s*(?=<\/p>|<\/div>|$)/g, '')
  const text = eventPlainText(stripped.trim() ? stripped : unescaped)
  // 关异常时写回原单的“异常结案：规则。理由：…”是结案记录，不是这张盘点的原因：跳过，取更早那条盘点备注。
  return text.startsWith('异常结案：') ? '' : text
}
const reconciliationRemarkByName = computed(() => {
  const byName = new Map<string, string>()
  for (const row of reconciliationComments.data || []) {
    if (byName.has(row.reference_name)) continue
    const text = reconciliationCommentText(row.content || '')
    if (text) byName.set(row.reference_name, text)
  }
  return byName
})
const stockSource = computed(() => moveRows.value.find((move) => move.type_of_transaction === 'Inward' && move.voucher_type))
const batchSourceOrigin = useDocumentSourceOrigin(() => {
  if (moves.loading) return null
  const stock = stockSource.value
  if (stock?.voucher_type === 'Stock Entry') {
    if (entries.loading && !entries.data) return null
    const entry = entryByName.value.get(stock.voucher_no)
    if (entry) return { doc: entry as unknown as Record<string, unknown>, doctype: 'Stock Entry' }
  }
  if (historicalReceiptDay.value) {
    return { doc: { historical_inbound_date: historicalReceiptDay.value }, doctype: 'Batch' }
  }
  if (!moveRows.value.length && !props.batch.reference_name) return null
  return { doc: props.batch as unknown as Record<string, unknown>, doctype: 'Batch' }
})
const relatedOriginals = computed(() => {
  const { reference_doctype: doctype, reference_name: name } = props.batch
  const related = doctype && name ? [{ doctype, name }] : []
  const stock = stockSource.value
  if (stock?.voucher_no && !(stock.voucher_type === doctype && stock.voucher_no === name)) {
    related.push({ doctype: stock.voucher_type, name: stock.voucher_no })
  }
  return related
})
const historicalReceipts = useList<{ name: string; historical_inbound_date: string }>({
  doctype: 'Production Run',
  fields: ['name', 'historical_inbound_date'],
  filters: { crystal_batch: props.batch.name, docstatus: ['<', 2], historical_inbound_date: ['is', 'set'] } as never,
  limit: 1,
  immediate: Boolean(props.lifecycle),
  cacheKey: ['desktop-batch-historical-inbound', props.batch.name],
})
const historicalReceiptDay = computed(() => historicalReceipts.data?.[0]?.historical_inbound_date)
function inboundSource(move: BatchMove) {
  if (move.type_of_transaction !== 'Inward') return
  if (!move.voucher_type || !move.voucher_no) return 'unknown'
  if (move.voucher_type !== 'Stock Entry') return 'receipt'
  const entry = entryByName.value.get(move.voucher_no)
  if (entries.loading || entries.error || !entry) return 'unknown'
  return entry.bizhub_source?.startsWith('remigration:sales_orders:') ? 'remigration' : 'receipt'
}
const receiptDay = computed(() => {
  if (historicalReceiptDay.value) return historicalReceiptDay.value
  if (moves.loading || moves.error || (props.lifecycle && (!historicalReceipts.data || historicalReceipts.loading || historicalReceipts.error))) return
  for (const move of moveRows.value) {
    const source = inboundSource(move)
    if (source === 'unknown') return
    if (source === 'receipt') return move.posting_datetime.slice(0, 10)
  }
})
function batchQtyOf(move: BatchMove): number | null {
  const quantities = move.entries?.filter((entry) => entry.batch_no === props.batch.name)
  return quantities?.length
    ? quantities.reduce((sum, entry) => sum + Math.abs(Number(entry.qty)), 0)
    : null
}
function movementStatus(move: BatchMove) {
  const retained = move.voucher_type === 'Stock Reconciliation' && moveRows.value.some(other =>
    other.type_of_transaction === 'Inward' && other.voucher_no === move.voucher_no && other.warehouse === move.warehouse
    && (!other.entries?.length || other.entries.some(row => row.batch_no === props.batch.name)))
  return lifecycleOf(move, props.batch.name, entryByName.value.get(move.voucher_no), props.lifecycle, retained,
    customerOf.value.get(move.voucher_no))
}
const summary = computed(() => {
  if (!props.lifecycle || timelineReads.value.some((read) => read.error) || !moves.data || (voucherNos('Stock Entry').length && !entries.data)
      || (voucherNos('Delivery Note').length && !deliveries.data) || (invoiceNames.value.length && !invoices.data)) return null
  const visible = moveRows.value.filter((move) => !props.asOf || move.posting_datetime.slice(0, 10) <= props.asOf)
  const latest = visible[visible.length - 1]
  if (!latest) return null
  const outgoing = latest.type_of_transaction === 'Inward' && latest.voucher_type === 'Stock Entry'
    ? visible.find(row => row.type_of_transaction === 'Outward' && row.voucher_no === latest.voucher_no
      && row.voucher_detail_no && row.voucher_detail_no === latest.voucher_detail_no)
    : undefined
  const retainedInward = latest.type_of_transaction === 'Outward' && latest.voucher_type === 'Stock Reconciliation'
    ? visible.find(row => row.type_of_transaction === 'Inward' && row.voucher_no === latest.voucher_no
      && row.warehouse === latest.warehouse && (!row.entries?.length || row.entries.some(entry => entry.batch_no === props.batch.name)))
    : undefined
  const current = outgoing || retainedInward || latest
  const status = movementStatus(current)
  const what = status && [status.label, status.side].filter(Boolean).join(' · ')
  return {
    label: what || `${current.type_of_transaction === 'Inward' ? '进' : '出'}${props.warehouseLabel(current.warehouse)}`,
    meaning: status?.meaning || 'info',
    date: sayDay(current.posting_datetime.slice(0, 10)),
  } as const
})
// 单据类型和 ERPNext 自带的库存凭证类型（Repack 这类）用 ERPNext 的翻译说。
const t = useErpTranslations(() => [...moveRows.value.map((m) => m.voucher_type), ...(entries.data || []).map((e) => e.stock_entry_type)], props.batch.name)

const unit = computed(() => sayUom(props.uom))
function reloadTimeline() {
  moves.reload()
  if (voucherNos('Stock Entry').length) entries.reload()
  if (reconciliationNames.value.length) reconciliationComments.reload()
}
const lines = computed(() => {
  // ERPNext 盘点单对批次货品记成“旧数整批出、新数整批入”两笔，同单同仓同批次合并成一行展示。
  const reconciliationPairs = new Map<string, BatchMove[]>()
  for (const m of moveRows.value) {
    if (m.voucher_type !== 'Stock Reconciliation') continue
    const key = `${m.voucher_no}|${m.warehouse}`
    const group = reconciliationPairs.get(key)
    if (group) group.push(m)
    else reconciliationPairs.set(key, [m])
  }
  const mergedKeys = new Set<string>()
  const out = []
  for (const m of moveRows.value) {
    const pairKey = `${m.voucher_no}|${m.warehouse}`
    const group = m.voucher_type === 'Stock Reconciliation' ? reconciliationPairs.get(pairKey) : undefined
    const hasBothSides = Boolean(group && group.some(row => row.type_of_transaction === 'Inward')
      && group.some(row => row.type_of_transaction === 'Outward'))
    if (hasBothSides && group) {
      if (mergedKeys.has(pairKey)) continue
      mergedKeys.add(pairKey)
      const sumSide = (type: 'Inward' | 'Outward') =>
        group.filter(row => row.type_of_transaction === type)
          .reduce((sum, row) => sum + (batchQtyOf(row) ?? Math.abs(Number(row.total_qty || 0))), 0)
      const delta = Math.round((sumSide('Inward') - sumSide('Outward')) * 1e6) / 1e6
      const revaluation = Math.abs(delta) < 1e-6
      out.push({
        key: m.name,
        doctype: m.voucher_type,
        voucher: m.voucher_no,
        remarks: reconciliationRemarkByName.value.get(m.voucher_no) || '',
        date: sayDay(m.posting_datetime.slice(0, 10)),
        what: revaluation ? '重估单价（数量不变）' : '盘点调整',
        where: props.warehouseLabel(m.warehouse),
        qty: revaluation ? '' : `${delta > 0 ? '+' : '−'}${fmtNumber(Math.abs(delta), 3)} ${unit.value}`,
        inward: delta >= 0,
      })
      continue
    }
    const inward = m.type_of_transaction === 'Inward'
    const qty = batchQtyOf(m)
    const entry = m.voucher_type === 'Stock Entry' ? entryByName.value.get(m.voucher_no) : undefined
    const status = movementStatus(m)
    const what = inboundSource(m) === 'remigration'
      ? '销售重搬补记（非真实入库）'
      : status?.label || sayLedgerMove({
        voucherType: m.voucher_type,
        qty: inward ? 1 : -1,
        entry,
        party: customerOf.value.get(m.voucher_no),
      }, t).action
    out.push({
      key: m.name,
      doctype: m.voucher_type,
      voucher: m.voucher_no,
      remarks: m.voucher_type === 'Stock Reconciliation'
        ? reconciliationRemarkByName.value.get(m.voucher_no) || ''
        : entry ? humanRemarks(entry.remarks) : '',
      date: sayDay(m.posting_datetime.slice(0, 10)),
      what,
      where: status?.side || `${inward ? '进' : '出'}${props.warehouseLabel(m.warehouse)}`,
      qty: qty == null ? '—' : `${inward ? '' : '−'}${fmtNumber(qty, 3)} ${unit.value}`,
      inward,
    })
  }
  return out
})
</script>

<template>
  <section class="inventory-detail-section">
    <p>{{ batch.item_name }}<template v-if="furnaceLabel"> · {{ furnaceLabel }}</template></p>
    <p v-if="summary || batchSourceOrigin" class="batch-detail-tags">
      <UiTag v-if="summary" :meaning="summary.meaning">{{ summary.label }}</UiTag>
      <span v-if="summary">{{ summary.date }}</span>
      <UiSourceTag v-if="batchSourceOrigin" :origin="batchSourceOrigin" />
    </p>
    <p v-if="places">{{ asOfLabel }} ·
      <template v-if="places.length">
        {{ places.map((place) => `${place.label} ${fmtNumber(place.qty, 3)} ${unit}`).join(' · ') }}
      </template>
      <template v-else>这些仓库没有结存</template>
    </p>
    <ReadBlock v-if="lifecycle" :reads="historicalReceipts" label="入库日期">
      <p v-if="receiptDay">入库日 {{ receiptDay }}<template v-if="historicalReceiptDay">（往期入库日）</template></p>
    </ReadBlock>
    <p v-else-if="receiptDay">入库日 {{ receiptDay }}</p>
    <div v-if="lifecycle" class="batch-detail-actions">
      <NativeDocEditPanel doctype="Batch" :name="batch.name" label="编辑批次资料" @saved="moves.reload()" />
      <NativeDocEditPanel v-if="stockSource" :doctype="stockSource.voucher_type" :name="stockSource.voucher_no" label="入库更正或作废" @saved="reloadTimeline" />
    </div>
  </section>
  <ReadBlock :reads="timelineReads" label="来龙去脉">
    <section class="inventory-detail-section">
      <h3>来龙去脉</h3>
      <p v-if="!lines.length">没有进出记录。</p>
      <ul v-else>
        <li v-for="line in lines" :key="line.key">
          <div class="inventory-detail-line"><span>{{ line.date }} · {{ line.what }} · {{ line.where }}</span><strong v-if="line.qty">{{ line.qty }}</strong></div>
          <p v-if="line.remarks">{{ line.remarks }}</p>
          <NativeDocEditPanel :doctype="line.doctype" :name="line.voucher" view @saved="reloadTimeline" />
        </li>
      </ul>
    </section>
  </ReadBlock>
  <ErpnextOriginals view="inventory" doctype="Batch" :name="batch.name" :related="relatedOriginals" />
</template>

<style scoped>
.batch-detail-tags { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-2); }
.batch-detail-actions { display: flex; flex-wrap: wrap; gap: var(--ds-space-2); margin-top: var(--ds-space-2); }
</style>
