<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
import NumberOriginDrawer from '@/components/ui/NumberOriginDrawer.vue'
import UiNumberOrigin from '@/components/ui/UiNumberOrigin.vue'
import { useFinancialNumberOrigin } from '@/erpnext/numberOrigin'

// 采购流水 / 付款（台账形态，照销售流水标准页）：合计一行和办事按钮 → 汇总条（采购才有，每格点开右侧抽屉）→ 筛选 → 按月折叠的流水 → 点一行出右侧抽屉。
// 多行的采购单一行写合计，点行首“›”逐块列（共用 erpnext/lineDetails）。
// 年度合计在 ERPNext 服务端数和求和；流水按年读，读不完有“读取更多”。
import { computed, ref, watch } from 'vue'
import UiSearchToggle from '@/components/ui/UiSearchToggle.vue'
import DataView from '@/components/DataView.vue'
import MonthFoldList from '@/components/MonthFoldList.vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiDetailPanel from '@/components/ui/UiDetailPanel.vue'
import UiTabs from '@/components/ui/UiTabs.vue'
import UiTag from '@/components/ui/UiTag.vue'
import UiStatRow from '@/components/ui/UiStatRow.vue'
import UiFilterBar, { type AppliedFilter } from '@/components/ui/UiFilterBar.vue'
import LineDetailTable from '@/components/LineDetailTable.vue'
import LineExpandButton from '@/components/LineExpandButton.vue'
import { lineSummary, useExpandedRows, type DocLine } from '@/erpnext/lineDetails'
import { groupByMonth } from '@/composables/useMonthFold'
import { useTableTransformFilter } from '@/composables/useDatasetColumns'
import type { PresentSpec } from '@/dataView'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import {
  LEDGER_CHANNEL_TABS,
  buildLedgerChannelIndex,
  humanRemarks,
  partitionNameFilter,
  siteToday,
  useScopedRead,
} from '@/erpnext/documents'
import {
  purchaseGoods,
  purchaseWords,
  supplierLink,
  supplierPaymentFilters,
  useCompanyCostCenter,
  useInputVatChannelLinks,
  useItemGroups,
  useProcurementStrip,
  useProcurementTotals,
  usePurchaseChannelLinks,
  usePurchases,
  useReceivedVat,
  useSupplierPayments,
  useSuppliers,
  type LedgerDocType,
  type PaymentRow,
  type PurchaseRow,
} from '@/erpnext/procurement'
import { useProcurementRoute } from '@/erpnext/procurementRoute'
import { purchaseOrderAmount } from '@/erpnext/sayings'
import { writeReady } from '@/erpnext/write/gate'
import PurchaseLineForm from '@/erpnext/write/PurchaseLineForm.vue'
import PaymentAllocationForm from '@/erpnext/write/PaymentAllocationForm.vue'
import { PROCUREMENT_CATEGORIES } from '@/utils/businessIcons'
import { formatDecimalMoney as money, sumAmount } from '@/utils/salesDisplay'
import ProcurementDetail from './ProcurementDetail.vue'

const props = defineProps<{ year: number; years: number[]; supplier: string; section: 'purchases' | 'payments'; month?: string }>()
const emit = defineEmits<{ refresh: [saved?: boolean] }>()
const paying = props.section === 'payments'
const { value, set, channel, setChannel, search, draft, applySearch } = useProcurementRoute()
const channelTitle = computed(() => LEDGER_CHANNEL_TABS.find((tab) => tab.key === channel.value)?.label || '全部')
const suppliers = useSuppliers()
const purchases = paying ? null : usePurchases(props.year, props.supplier, 'Purchase Invoice')
const orders = paying ? null : usePurchases(props.year, props.supplier, 'Purchase Order')
const payments = paying ? useSupplierPayments(props.year, props.supplier) : null
const taxes = paying ? null : useReceivedVat(props.supplier)
const groups = paying ? null : useItemGroups()
const companyCenter = paying ? null : useCompanyCostCenter()
const totals = useProcurementTotals(props.year, props.supplier, paying ? 'payments' : 'purchases')
const strip = paying ? null : useProcurementStrip(props.year, props.supplier)
const expanded = useExpandedRows()
const origin = useFinancialNumberOrigin()
watch(channel, () => {
  expanded.clear()
  origin.close()
})
const reads = payments ? [payments] : [purchases!, orders!]
watch(
  () => [
    channel.value,
    ...[purchases, orders, payments, taxes].flatMap((read) => read ? [read.isFinished, read.loading, read.error, read.hasNextPage] : []),
  ],
  () => {
    if (!channel.value) return
    for (const read of [purchases, orders, payments, taxes]) {
      if (read && read.isFinished && !read.loading && !read.error && read.hasNextPage) read.next()
    }
  },
  { immediate: true },
)
const purchaseChannelLinks = useScopedRead(
  () => !paying && channel.value ? `purchases|${props.supplier}` : '',
  () => !paying && channel.value ? usePurchaseChannelLinks(props.supplier) : undefined,
)
const paymentVatLinks = useScopedRead(
  () => paying && channel.value === 'vat' ? 'vat' : '',
  () => paying && channel.value === 'vat' ? useInputVatChannelLinks() : undefined,
)
const status = computed(() => value('missing') === '1' ? 'missing' : value('status'))
function selectStatus(next: string) {
  set({ status: next || undefined, missing: undefined, sel: undefined })
}
function showMissing() {
  set({ status: 'missing', missing: undefined, type: undefined, day: undefined, workshop: undefined, q: undefined, t: undefined, sel: undefined })
}
const caps = computed(() => reads.filter((read) => read.data && read.hasNextPage && !read.error))
const tabs = [{ key: 'all', label: '全部品类' }, ...PROCUREMENT_CATEGORIES]
const category = computed(() => value('type') || 'all')
const day = computed(() => value('day'))
const monthKey = computed(() => props.month || '')
const workshop = computed(() => value('workshop'))
const dateInput = computed({ get: () => day.value, set: (next) => set({ day: next || undefined, sel: undefined }) })
const active = computed(() => value('sel'))
// 收进“筛选 (N)”里的几项，选了就在筛选栏下面列成可删的小标签（看得到当前筛了什么）。
const appliedFilters = computed<AppliedFilter[]>(() => [
  ...(props.supplier ? [{ key: 'supplier', label: `供应商：${suppliers.data?.find(row => row.name === props.supplier)?.supplier_name || props.supplier}` }] : []),
  ...(monthKey.value ? [{ key: 'month', label: `月份：${monthKey.value}` }] : []),
  ...(paying ? [] : [
    ...(category.value !== 'all' ? [{ key: 'type', label: `类别：${tabs.find((tab) => tab.key === category.value)?.label || category.value}` }] : []),
    ...(status.value ? [{ key: 'status', label: `状态：${status.value === 'missing' ? '待收票' : status.value === 'unpaid' ? '未付' : status.value}` }] : []),
    ...(workshop.value ? [{ key: 'workshop', label: `车间：${workshop.value}` }] : []),
  ]),
])
function removeFilter(key: string) {
  if (key === 'status') selectStatus('')
  else set({ [key]: undefined, sel: undefined })
}
function clearFilters() {
  set({ channel: undefined, q: undefined, day: undefined, month: undefined, workshop: undefined, t: undefined, type: undefined, status: undefined, missing: undefined, supplier: undefined, sel: undefined })
}
const adding = ref(false)
const tableTransform = useTableTransformFilter(['procurement.workspace.entries', 'procurement.history.entries'])
const parents = computed(() => new Map((groups?.data || []).map((row) => [row.name, row.parent_item_group])))
const vatRead = computed(() => Boolean(taxes?.data && !taxes.error && !taxes.hasNextPage))
const channelReadsForBlocks = computed(() => {
  if (paying) return [payments!, ...(channel.value === 'vat' ? [paymentVatLinks.value || {}] : [])]
  const vatSource = props.supplier ? (purchaseChannelLinks.value?.allVats || {}) : (taxes || {})
  return [
    purchases!,
    orders!,
    vatSource,
    purchaseChannelLinks.value?.payments || {},
    purchaseChannelLinks.value?.journalEntries || {},
    purchaseChannelLinks.value?.unpaid || {},
  ]
})
const channelReady = computed(() => {
  if (!channel.value) return true
  if (paying) {
    return Boolean(
      payments?.data && !payments.hasNextPage && !payments.error
      && (channel.value !== 'vat' || paymentVatLinks.value?.data),
    )
  }
  const vatReady = props.supplier ? Boolean(purchaseChannelLinks.value?.allVats?.data) : vatRead.value
  return Boolean(
    purchases?.data && !purchases.hasNextPage && !purchases.error
    && orders?.data && !orders.hasNextPage && !orders.error
    && vatReady
    && purchaseChannelLinks.value?.payments.data
    && purchaseChannelLinks.value?.journalEntries.data
    && purchaseChannelLinks.value?.unpaid.data,
  )
})
const ledgerReady = computed(() => channel.value ? channelReady.value : reads.some((read) => read.data && !read.error))
const channelIndex = computed(() => {
  if (!channel.value || !channelReady.value) return null
  if (paying) {
    return buildLedgerChannelIndex({
      invoiceDoctype: 'Purchase Invoice',
      paymentDirection: 'Pay',
      payments: [],
      vats: channel.value === 'vat' ? (paymentVatLinks.value?.data || []) : [],
      journalSettledInvoiceNames: [],
    })
  }
  const links = purchaseChannelLinks.value
  if (!links) return null
  const vats = props.supplier ? (links.allVats?.data || []) : (taxes?.data || [])
  return buildLedgerChannelIndex({
    invoiceDoctype: 'Purchase Invoice',
    orderDoctype: 'Purchase Order',
    paymentDirection: 'Pay',
    payments: links.payments.data || [],
    vats,
    journalSettledInvoiceNames: (links.journalEntries.data || []).map((row) => row.against_voucher_no),
  })
})
const linkedVat = computed(() => {
  if (channel.value && channelIndex.value) return channelIndex.value.validVatInvoices
  return new Set((taxes?.data || []).filter((row) => row.invoice_status !== '已作废' && row.invoice_status !== '已红冲-全额')
    .flatMap((row) => (row.allocations || []).filter((a) => a.reference_doctype === 'Purchase Invoice' && Number(a.allocated_amount) > 0)
      .map((a) => a.reference_name)))
})

// 成本中心名带公司缩写后缀（“生长车间 - DZ”），页面只写车间名；落在公司默认成本中心的是没标车间。
function workshopLabel(center: string | null | undefined) {
  if (!center) return ''
  if (center === companyCenter?.data?.[0]?.cost_center) return '未标车间'
  return center.replace(/ - [^-]+$/, '').trim()
}
function categoryFor(group: string | undefined) {
  const seen = new Set<string>()
  while (group && !seen.has(group)) {
    const match = PROCUREMENT_CATEGORIES.find((item) => item.label === group)
    if (match) return match.key
    seen.add(group)
    group = parents.value.get(group)
  }
  return 'other'
}
function paymentState(row: PaymentRow) {
  if (!Number(row.unallocated_amount)) return '已挂完'
  return Number(row.unallocated_amount) >= Number(row.paid_amount) ? '没挂' : `还剩 ${money(row.unallocated_amount)} 没挂`
}

interface LedgerRow {
  key: string; name: string; type: LedgerDocType; date: string; supplier: string; supplierLabel: string; words: string
  amount: number | null; note: string; categories: string[]; missing: boolean; isReturn?: boolean; state?: string
  workshops: string[]; expectation?: string; pay?: string; mode?: string; lines: DocLine[]
  [field: string]: unknown
}
function purchaseRow(row: PurchaseRow, order: boolean): LedgerRow {
  const type = order ? 'Purchase Order' : 'Purchase Invoice'
  const date = row.transaction_date || row.posting_date
  const categories = [...new Set((row.items || []).map((item) => categoryFor(item.item_group)))]
  const lines = purchaseGoods(row)
  // 开不了票的采购保留原因，不计入待收票。
  const noInvoice = row.bizhub_invoice_expectation === 'not_available'
  const vatReady = channel.value ? channelReady.value : vatRead.value
  const missing = !order && !noInvoice && !row.is_return && Number(row.grand_total) > 0 && vatReady && !linkedVat.value.has(row.name)
  const expectation = !order && noInvoice ? ['开不了票', row.bizhub_invoice_expectation_reason].filter(Boolean).join('：')
    : ''
  return {
    key: `${type}:${row.name}`, name: row.name, type, date, supplier: row.supplier, supplierLabel: row.supplier_name || row.supplier,
    words: lines.length > 1 ? lineSummary(lines) : purchaseWords(row), lines, amount: order ? purchaseOrderAmount(row) : Number(row.grand_total), note: humanRemarks(row.remarks),
    categories: categories.length ? categories : ['other'], missing, isReturn: Boolean(row.is_return), expectation,
    workshops: [...new Set((row.items || []).map((item) => workshopLabel(item.cost_center)).filter(Boolean))],
    state: Number(row.per_received) >= 100 ? '已收货' : Number(row.per_received) > 0 ? '部分收货' : '',
    pay: order || row.is_return ? '' : Number(row.outstanding_amount) > 0 ? '未付' : '已付',
    effective_date: date, item_name: (row.items || []).map((item) => item.item_name).join('、'), supplier_label: row.supplier_name,
    total_amount: order ? purchaseOrderAmount(row) : row.grand_total, quantity: row.items?.length === 1 ? row.items[0]?.qty : null,
    category: categories[0] || 'other', notes: humanRemarks(row.remarks),
  }
}
const allYearPayments = computed(() => payments?.error ? [] : payments?.data || [])
const matchedYearPayments = computed(() => !channel.value
  ? allYearPayments.value
  : (channelIndex.value ? allYearPayments.value.filter((row) => channelIndex.value!.matchesPayment(row, channel.value)) : []))
const allYearPurchases = computed(() => purchases?.error ? [] : purchases?.data || [])
const matchedYearPurchases = computed(() => !channel.value
  ? allYearPurchases.value
  : (channelIndex.value ? allYearPurchases.value.filter((row) => channelIndex.value!.matchesInvoice(row, channel.value)) : []))
const allYearOrders = computed(() => orders?.error ? [] : orders?.data || [])
const matchedYearOrders = computed(() => !channel.value
  ? allYearOrders.value
  : (channelIndex.value ? allYearOrders.value.filter((row) => channelIndex.value!.matchesOrder(row, channel.value)) : []))

const rows = computed<LedgerRow[]>(() => paying ? matchedYearPayments.value.map((row) => ({
  key: `Payment Entry:${row.name}`, name: row.name, type: 'Payment Entry', date: row.posting_date,
  supplier: row.party, supplierLabel: row.party_name || row.party,
  words: (row.references || []).length ? `挂到 ${row.references.length} 张单` : '付款', mode: row.mode_of_payment || '',
  amount: Number(row.paid_amount), note: humanRemarks(row.remarks), categories: [], missing: false, state: paymentState(row), workshops: [], lines: [],
})) : [...matchedYearPurchases.value.map((row) => purchaseRow(row, false)), ...matchedYearOrders.value.map((row) => purchaseRow(row, true))]
  .sort((a, b) => b.date.localeCompare(a.date) || b.key.localeCompare(a.key)))
const unregistered = computed(() => rows.value.filter((row) => row.missing))
const workshops = computed(() => [...new Set(rows.value.flatMap((row) => row.workshops))].sort((a, b) => a.localeCompare(b, 'zh-CN')))
const visible = computed(() => tableTransform.apply(rows.value).filter((row) => {
  if (!paying && category.value !== 'all' && !row.categories.includes(category.value)) return false
  if (!paying && status.value === 'missing' && !row.missing) return false
  if (!paying && status.value === 'unpaid' && row.pay !== '未付') return false
  if (!paying && workshop.value && !row.workshops.includes(workshop.value)) return false
  if (monthKey.value && row.date.slice(0, 7) !== monthKey.value) return false
  if (day.value && row.date !== day.value) return false
  const q = search.value.toLowerCase()
  return !q || [row.words, row.supplierLabel, row.note].some((part) => part.toLowerCase().includes(q))
}))
const filtering = computed(() => Boolean(search.value || day.value || monthKey.value || workshop.value || (!paying && status.value) || category.value !== 'all' || tableTransform.active.value))
const months = computed(() => groupByMonth(visible.value, (row) => row.date))
const selected = computed(() => rows.value.find((row) => row.key === active.value))
const unallocatedVisible = computed(() => {
  const names = new Set(visible.value.map((row) => row.name))
  return sumAmount(matchedYearPayments.value.filter((row) => names.has(row.name)).map((row) => row.unallocated_amount))
})
const sum = (entries: LedgerRow[]) => sumAmount(entries.map((row) => row.amount || 0))
const yearTotal = computed(() => totals[0]?.data?.[0])
const paymentBaseFilters = computed(() => supplierPaymentFilters(props.year, props.supplier))
const channelPaymentTotal = computed(() => sumAmount(matchedYearPayments.value.map((row) => row.paid_amount)))
const channelPaymentUnallocated = computed(() => sumAmount(matchedYearPayments.value.map((row) => row.unallocated_amount)))
const channelPurchaseYearTotal = computed(() => sumAmount(matchedYearPurchases.value.map((row) => row.grand_total)))
const monthAllPurchases = computed(() => {
  if (!strip) return []
  const from = `${strip.end.slice(0, 7)}-01`
  return allYearPurchases.value.filter((row) => row.posting_date >= from && row.posting_date <= strip.end)
})
const monthMatchedPurchases = computed(() => !channel.value
  ? monthAllPurchases.value
  : (channelIndex.value ? monthAllPurchases.value.filter((row) => channelIndex.value!.matchesInvoice(row, channel.value)) : []))
const channelPurchaseMonthTotal = computed(() => sumAmount(monthMatchedPurchases.value.map((row) => row.grand_total)))
const unpaidAllPurchases = computed(() => purchaseChannelLinks.value?.unpaid.data || [])
const unpaidMatchedPurchases = computed(() => channelIndex.value
  ? unpaidAllPurchases.value.filter((row) => channelIndex.value!.matchesInvoice(row, channel.value))
  : [])
const channelPurchaseUnpaidTotal = computed(() => sumAmount(unpaidMatchedPurchases.value.map((row) => row.outstanding_amount)))

function openYearPaymentOrigin() {
  if (!channel.value) {
    void origin.open({
      kind: 'sum',
      doctype: 'Payment Entry',
      label: `${props.year} 年付款`,
      filters: paymentBaseFilters.value,
      expected: Number(yearTotal.value?.total || 0),
    })
    return
  }
  void origin.open({
    kind: 'sum',
    doctype: 'Payment Entry',
    label: `${props.year} 年付款 · ${channelTitle.value}`,
    filters: { ...paymentBaseFilters.value, ...partitionNameFilter(allYearPayments.value, matchedYearPayments.value) },
    expected: channelPaymentTotal.value,
  })
}
// 全年采购只算已开采购应付单；还没开应付单的订单数原来写在数字下面，12-09 所有者要数字下面只放数，挪到点开后的来源卡标题里。
const pendingOrderNote = computed(() => {
  const n = channel.value ? matchedYearOrders.value.length : Number(totals[1]?.data?.[0]?.n || 0)
  return n ? ` · 另有 ${n} 张订单待开应付单` : ''
})
function openYearPurchaseOrigin() {
  if (!strip) return
  if (!channel.value) {
    void origin.open({
      kind: 'sum',
      doctype: 'Purchase Invoice',
      label: `${props.year} 年采购${pendingOrderNote.value}`,
      filters: strip.yearFilters,
      expected: Number(yearTotal.value?.total || 0),
    })
    return
  }
  void origin.open({
    kind: 'sum',
    doctype: 'Purchase Invoice',
    label: `${props.year} 年采购 · ${channelTitle.value}${pendingOrderNote.value}`,
    filters: { ...strip.yearFilters, ...partitionNameFilter(allYearPurchases.value, matchedYearPurchases.value) },
    expected: channelPurchaseYearTotal.value,
  })
}
function openMonthPurchaseOrigin() {
  if (!strip) return
  const baseLabel = `${strip.end.slice(0, 7)} 采购（截至 ${strip.end}）`
  if (!channel.value) {
    void origin.open({
      kind: 'sum',
      doctype: 'Purchase Invoice',
      label: baseLabel,
      filters: strip.monthFilters,
      expected: Number(strip.month.data?.[0]?.total || 0),
    })
    return
  }
  void origin.open({
    kind: 'sum',
    doctype: 'Purchase Invoice',
    label: `${baseLabel} · ${channelTitle.value}`,
    filters: { ...strip.monthFilters, ...partitionNameFilter(monthAllPurchases.value, monthMatchedPurchases.value) },
    expected: channelPurchaseMonthTotal.value,
  })
}
function openUnpaidPurchaseOrigin() {
  if (!strip) return
  if (!channel.value) {
    void origin.open({
      kind: 'open',
      doctype: 'Purchase Invoice',
      label: '未付采购单 · 所有年份',
      filters: strip.unpaidFilters,
      expected: Number(strip.unpaid.data?.[0]?.total || 0),
    })
    return
  }
  void origin.open({
    kind: 'open',
    doctype: 'Purchase Invoice',
    label: `未付采购单 · 所有年份 · ${channelTitle.value}`,
    filters: { ...strip.unpaidFilters, ...partitionNameFilter(unpaidAllPurchases.value, unpaidMatchedPurchases.value) },
    expected: channelPurchaseUnpaidTotal.value,
  })
}

const spec: PresentSpec = { spec_version: 1, kind: 'table', title: '', columns: paying ? [
  { field: 'date', label: '日期', width: '92px' }, { field: 'supplierLabel', label: '供应商' }, { field: 'mode', label: '付款方式', width: '88px' },
  { field: 'words', label: '说明' }, { field: 'state', label: '挂接', width: '84px' }, { field: 'amount', label: '金额', format: 'decimal2', align: 'right', width: '120px' },
] : [
  { field: 'date', label: '日期', width: '92px' }, { field: 'supplierLabel', label: '供应商' }, { field: 'category', label: '类别', width: '88px' },
  { field: 'words', label: '品名 × 数量' }, { field: 'amount', label: '金额', format: 'decimal2', align: 'right', width: '120px' }, { field: 'pay', label: '付款', width: '84px' },
] }
const rowKey = (row: Record<string, unknown>) => String(row.key)
function open(row: Record<string, unknown>) {
  adding.value = false
  set({ sel: String(row.key) })
}
function close() {
  adding.value = false
  set({ sel: undefined })
}
function saved() {
  close()
  emit('refresh', true)
}
</script>

<template>
  <section class="purchase-ledger">
    <!-- 补记按钮放在页头标题行（页头在外层 ProcurementView，按钮的表单在这里，用传送放过去）。 -->
    <Teleport defer to="#procurement-actions">
      <UiButton :disabled="!writeReady" :title="writeReady ? undefined : '只读账号'" variant="primary" @click="adding = true">{{ paying ? '补记付款' : '补记采购' }}</UiButton>
    </Teleport>
    <UiStatRow v-if="paying" label="付款汇总" class="purchase-strip">
      <div class="ui-stat"><span>{{ year }} 年付款</span>
        <ReadBlock v-if="channel" :reads="channelReadsForBlocks" label="年度付款合计">
          <template v-if="channelReady">
            <b><UiNumberOrigin :value="money(channelPaymentTotal)" :label="year + ' 年付款'" @open="openYearPaymentOrigin" /></b>
            <small>{{ matchedYearPayments.length }} 笔</small>
          </template>
        </ReadBlock>
        <ReadBlock v-else :reads="totals" label="年度付款合计">
          <template v-if="yearTotal">
            <b><UiNumberOrigin :value="money(yearTotal.total || 0)" :label="year + ' 年付款'" @open="openYearPaymentOrigin" /></b>
            <small>{{ yearTotal.n }} 笔</small>
          </template>
        </ReadBlock></div>
      <div class="ui-stat" :class="{ 'is-notice': channel ? channelPaymentUnallocated > 0 : Number(yearTotal?.unallocated) > 0 }"><span>未分配</span>
        <ReadBlock v-if="channel" :reads="channelReadsForBlocks" label="年度未分配"><b v-if="channelReady">{{ money(channelPaymentUnallocated) }}</b></ReadBlock>
        <ReadBlock v-else :reads="totals" label="年度未分配"><b v-if="yearTotal">{{ money(yearTotal.unallocated) }}</b></ReadBlock></div>
    </UiStatRow>

    <UiStatRow v-if="strip" label="采购汇总" class="purchase-strip">
      <div class="ui-stat"><span>{{ year }} 年采购</span>
        <ReadBlock v-if="channel" :reads="channelReadsForBlocks" label="年度采购合计"><template v-if="channelReady">
          <b><UiNumberOrigin :value="money(channelPurchaseYearTotal)" :label="year + ' 年采购'" @open="openYearPurchaseOrigin" /></b>
          <small>{{ matchedYearPurchases.length }} 笔</small></template></ReadBlock>
        <ReadBlock v-else :reads="totals" label="年度采购合计"><template v-if="yearTotal">
          <b><UiNumberOrigin :value="money(yearTotal.total || 0)" :label="year + ' 年采购'" @open="openYearPurchaseOrigin" /></b>
          <small>{{ yearTotal.n }} 笔</small></template></ReadBlock></div>
      <div class="ui-stat"><span>{{ year === Number(siteToday().slice(0, 4)) ? '本月采购' : '12 月采购' }}</span>
        <ReadBlock v-if="channel" :reads="channelReadsForBlocks" label="本月采购合计"><template v-if="channelReady">
          <b><UiNumberOrigin :value="money(channelPurchaseMonthTotal)" :label="strip.end.slice(0, 7) + ' 采购（截至 ' + strip.end + '）'" @open="openMonthPurchaseOrigin" /></b>
          <small>{{ monthMatchedPurchases.length }} 张应付单</small></template></ReadBlock>
        <template v-else>
          <b><UiNumberOrigin :value="strip.month.data?.[0] ? money(strip.month.data[0].total || 0) : null" :label="strip.end.slice(0, 7) + ' 采购（截至 ' + strip.end + '）'"
            @open="openMonthPurchaseOrigin" /></b>
          <small>{{ strip.month.data?.[0] ? `${strip.month.data[0].n} 张应付单` : '' }}</small>
        </template></div>
      <div class="ui-stat" :class="{ 'is-notice': channel ? channelPurchaseUnpaidTotal > 0 : Number(strip.unpaid.data?.[0]?.total) > 0 }"><span>未付合计</span>
        <ReadBlock v-if="channel" :reads="channelReadsForBlocks" label="未付采购合计"><template v-if="channelReady">
          <b><UiNumberOrigin :value="money(channelPurchaseUnpaidTotal)" :label="'未付采购单 · 所有年份'" @open="openUnpaidPurchaseOrigin" /></b>
          <small>{{ unpaidMatchedPurchases.length }} 张没付清</small></template></ReadBlock>
        <template v-else>
          <b><UiNumberOrigin :value="strip.unpaid.data?.[0] ? money(strip.unpaid.data[0].total || 0) : null" :label="'未付采购单 · 所有年份'"
            @open="openUnpaidPurchaseOrigin" /></b>
          <small>{{ strip.unpaid.data?.[0] ? `${strip.unpaid.data[0].n} 张没付清` : '' }}</small>
        </template></div>
      <div class="ui-stat" v-if="taxes && purchases"><span>待收票</span>
        <ReadBlock v-if="channel" :reads="channelReadsForBlocks" label="待收票">
          <template v-if="channelReady">
            <b><UiNumberOrigin :value="money(sum(unregistered))" label="待收票" @open="showMissing" /></b>
            <small>{{ unregistered.length }} 笔待收进项票</small>
          </template>
        </ReadBlock>
        <ReadBlock v-else :reads="[taxes, purchases]" label="待收票">
          <template v-if="vatRead && purchases.data">
            <b><UiNumberOrigin :value="money(sum(unregistered))" label="待收票" @open="showMissing" /></b>
            <small>{{ purchases.hasNextPage ? '至少 ' : '' }}{{ unregistered.length }} 笔待收进项票</small>
          </template>
          <template v-else-if="taxes.hasNextPage"><small>进项票尚未读完</small>
            <UiButton :disabled="taxes.loading" @click="taxes.next()">继续读发票</UiButton></template>
        </ReadBlock></div>
    </UiStatRow>

    <!-- 筛选栏只占一行（所有者 12-09 批，共用 UiFilterBar）：左边三档切换和搜索；中间台账切换；
         供应商、品类、状态、车间收进“筛选 (N)”并在下面列成可删小标签；最右年份、某天和刷新小图标。 -->
    <UiFilterBar label="采购筛选" :applied="appliedFilters" :clearable="Boolean(filtering || channel || supplier)" :more-count="appliedFilters.length" refresh
      @remove="removeFilter" @clear="clearFilters" @refresh="emit('refresh')">
      <template #lead>
        <UiTabs :tabs="LEDGER_CHANNEL_TABS" :model-value="channel" aria-label="结算与发票范围" @update:model-value="setChannel" />
        <UiSearchToggle v-model="draft" label="搜索采购" :applied="search" @clear="draft = ''; applySearch()" :placeholder="paying ? '搜索供应商或付款备注' : '搜索品名、供应商或备注'" @submit="applySearch" />
      </template>
      <select :value="section" aria-label="采购台账" @change="set({ section: ($event.target as HTMLSelectElement).value === 'payments' ? 'payments' : undefined, sel: undefined })">
        <option value="purchases">采购流水</option><option value="payments">付款</option>
      </select>
      <template #more>
        <ReadBlock :reads="suppliers" label="供应商">
          <label>供应商
            <select :value="supplier" aria-label="供应商" @change="set({ supplier: ($event.target as HTMLSelectElement).value || undefined, sel: undefined })">
              <option value="">全部供应商</option>
              <option v-if="supplier && !suppliers.data?.some(row => row.name === supplier)" :value="supplier">{{ supplier }}</option>
              <option v-for="row in suppliers.data" :key="row.name" :value="row.name">{{ row.supplier_name }}</option>
            </select>
          </label>
        </ReadBlock>
        <label>月份
          <select :value="monthKey" @change="set({ month: ($event.target as HTMLSelectElement).value || undefined, sel: undefined })">
            <option value="">全部月份</option>
            <option v-for="m in 12" :key="m" :value="`${year}-${String(m).padStart(2, '0')}`">{{ m }} 月</option>
          </select>
        </label>
        <template v-if="!paying">
          <ReadBlock v-if="groups" :reads="groups" label="货品分组">
            <label>采购类别
              <select :value="category" @change="set({ type: ($event.target as HTMLSelectElement).value, sel: undefined })">
                <option v-for="tab in tabs" :key="tab.key" :value="tab.key">{{ tab.label }}</option>
              </select>
            </label>
          </ReadBlock>
          <label>状态
            <select :value="status" @change="selectStatus(($event.target as HTMLSelectElement).value)">
              <option value="">全部状态</option><option value="unpaid">未付</option><option value="missing">待收票</option>
            </select>
          </label>
          <label v-if="workshops.some((item) => item !== '未标车间')">车间
            <select :value="workshop" @change="set({ workshop: ($event.target as HTMLSelectElement).value || undefined, sel: undefined })">
              <option value="">全部车间</option>
              <option v-for="item in workshops" :key="item">{{ item }}</option>
            </select>
          </label>
        </template>
      </template>
      <template #end>
        <select :value="year" aria-label="年份" @change="set({ year: ($event.target as HTMLSelectElement).value, day: undefined, month: undefined, sel: undefined })">
          <option v-for="item in years" :key="item" :value="item">{{ item }} 年</option>
        </select>
        <UiDateField v-model="dateInput" aria-label="查看某天" :min="`${year}-01-01`" :max="`${year}-12-31`" compact />
      </template>
    </UiFilterBar>
    <p v-if="tableTransform.active.value" class="purchase-meta">{{ tableTransform.description.value }}</p>
    <section class="purchase-card" :aria-label="paying ? '付款按月流水' : '采购按月流水'">
      <ReadBlock v-if="channel" :reads="channelReadsForBlocks" label="结算与发票关联" />
      <ReadBlock v-if="purchases" :reads="purchases" label="采购应付单" />
      <ReadBlock v-if="orders" :reads="orders" label="采购订单" />
      <ReadBlock v-if="payments" :reads="payments" label="采购付款" />
      <template v-if="ledgerReady">
        <p v-if="filtering || channel || caps.length" class="purchase-meta">当前筛选 {{ visible.length }} 笔 · {{ money(sum(visible)) }}
          <template v-if="paying"> · 未分配 {{ money(unallocatedVisible) }}</template>
          <template v-if="caps.length || reads.some((read) => !read.data || read.error)"> · 只读了一部分</template>
        </p>
        <MonthFoldList :groups="months" :reference-year="year" :reset-key="`${category}:${channel}`" :expand-all="filtering"
          :aria-label="paying ? '付款按月流水' : '采购按月流水'" empty-text="当前筛选没有记录">
          <template #summary="{ group }">· {{ group.rows.length }} 笔 · {{ money(sum(group.rows)) }}</template>
          <template #month="{ group }">
            <DataView :spec="spec" :rows="group.rows" :row-key="rowKey" :row-clickable="() => true" compact
              :row-expanded="row => expanded.isOpen(String(row.key))"
              :selected-key="active || null" @row-activate="open">
              <template #cell-date="{ row }"><time :datetime="String(row.date)">{{ String(row.date).slice(5) }}</time></template>
              <template #cell-supplierLabel="{ row }">
                <RouterLink v-if="row.supplier" :to="supplierLink(String(row.supplier))" @click.stop @keydown.stop>{{ row.supplierLabel || '供应商未填' }}</RouterLink>
                <span v-else>供应商未填</span>
              </template>
              <template #cell-category="{ row }">
                <UiTag v-for="tab in tabs.filter((tab) => (row.categories as string[]).includes(tab.key))" :key="tab.key" :category="tab.label">{{ tab.label }}</UiTag>
              </template>
              <template #cell-mode="{ row }"><span class="purchase-muted">{{ row.mode || '—' }}</span></template>
              <template #cell-words="{ row }">
                <span class="purchase-words">
                  <LineExpandButton v-if="(row.lines as DocLine[]).length > 1" :open="expanded.isOpen(String(row.key))" @toggle="expanded.toggle(String(row.key))" />
                  <UiTag v-if="row.isReturn" meaning="error">退货</UiTag>
                  <span>{{ row.words }}</span>
                  <small v-if="paying && row.note" :title="String(row.note)">{{ row.note }}</small>
                  <template v-if="!paying">
                    <UiTag v-if="row.state" :meaning="row.state === '已收货' ? 'done' : 'notice'" quiet>{{ row.state }}</UiTag>
                    <UiTag v-if="row.missing" meaning="notice" quiet>待收票</UiTag>
                    <UiTag v-if="row.expectation" meaning="info" quiet :title="String(row.expectation)">开不了票</UiTag>
                  </template>
                </span>
              </template>
              <template #cell-amount="{ row }">
                <span v-if="row.amount == null" class="purchase-muted">金额未定</span>
                <span v-else :class="{ 'purchase-error': Number(row.amount) < 0 }">{{ money(Number(row.amount)) }}</span>
              </template>
              <template #cell-pay="{ row }"><UiTag v-if="row.pay" :meaning="row.pay === '已付' ? 'done' : 'notice'" quiet>{{ row.pay }}</UiTag></template>
              <template #cell-state="{ row }"><UiTag :meaning="row.state === '已挂完' ? 'done' : 'notice'" quiet>{{ row.state }}</UiTag></template>
              <template #row-detail="{ row }"><LineDetailTable :lines="row.lines as DocLine[]" /></template>
            </DataView>
          </template>
        </MonthFoldList>
        <UiButton v-if="caps.length" :disabled="caps.some((read) => read.loading)" @click="caps.forEach((read) => read.next())">读取更多</UiButton>
        <p v-if="active && !selected && reads.every((read) => read.data)" class="purchase-meta" role="status">在已读取的采购记录中没有找到这笔。</p>
      </template>
    </section>

    <NumberOriginDrawer :origin="origin" @close="origin.close()" />
    <UiDetailPanel :open="adding || Boolean(selected)" :title="adding ? paying ? '补记付款' : '补记采购' : selected?.supplierLabel || '采购详情'"
      :subtitle="adding ? undefined : selected?.date" @close="close">
      <template v-if="adding">
        <PaymentAllocationForm v-if="paying" :supplier="supplier" @close="close" @saved="saved" />
        <PurchaseLineForm v-else :supplier="supplier" @close="close" @saved="saved" />
      </template>
      <ProcurementDetail v-else-if="selected" :key="selected.key" :doctype="selected.type" :name="selected.name" @saved="saved" />
    </UiDetailPanel>
  </section>
</template>

<style src="./procurementLedger.css"></style>
