<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
import { computed, effectScope, onScopeDispose, ref, shallowRef, watch, type EffectScope } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import UiSearchToggle from '@/components/ui/UiSearchToggle.vue'
import { salesBatches, type SalesBatch } from '@/erpnext/salesBatches'
import DataView from '../components/DataView.vue'
import MonthFoldList from '../components/MonthFoldList.vue'
import UiButton from '../components/ui/UiButton.vue'
import UiDetailPanel from '../components/ui/UiDetailPanel.vue'
import LineExpandButton from '../components/LineExpandButton.vue'
import UiStatRow from '../components/ui/UiStatRow.vue'
import LineDetailTable from '../components/LineDetailTable.vue'
import { lineSummary, useExpandedRows } from '../erpnext/lineDetails'
import UiPageHeader from '../components/ui/UiPageHeader.vue'
import UiFilterBar, { type AppliedFilter } from '../components/ui/UiFilterBar.vue'
import UiTabs from '../components/ui/UiTabs.vue'
import UiTag from '../components/ui/UiTag.vue'
import type { PresentSpec } from '../dataView'
import ReadBlock from '../erpnext/ReadBlock.vue'
import NumberOriginStatement from '@/components/ui/NumberOriginStatement.vue'
import UiNumberOrigin from '@/components/ui/UiNumberOrigin.vue'
import { useFinancialNumberOrigin } from '@/erpnext/numberOrigin'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import SalesCustomerWrite from '@/components/sales/SalesCustomerWrite.vue'
import SalesDocumentDetail from '../erpnext/SalesDocumentDetail.vue'
import {
  LEDGER_CHANNEL_TABS,
  buildLedgerChannelIndex,
  ledgerYears,
  normalizeLedgerChannel,
  partitionNameFilter,
  siteToday as today,
  useEarliestYear,
  useScopedRead,
  type LedgerChannel,
} from '@/erpnext/documents'
import { includesSearch, itemLabel, salesCategories, salesDocLabel, useItemsInGroup, useOrders, isPlanOrder, isOrderDue, useSalesItemAnalytics, useSalesActivityTotals, useSalesAging, useCustomers, customerTarget, useSalesDocuments, useSalesMonthHeads, useSalesMonthInvoices, useSalesYearAllInvoices, useSalesChannelLinks, monthRange, yearRange, type SalesDocType, type SalesDocument } from '../erpnext/sales'
import { formatDecimalMoney as money, fmtNumber, sumAmount } from '@/utils/salesDisplay'
import { erpnextBoot } from '../erpnext/session'
import '../erpnext/sales-ledger.css'

const route = useRoute()
const router = useRouter()
const siteYear = computed(() => Number(today().slice(0, 4)))
// 年份只列有数据的：从最早一张销售单那年起（和采购、发票页同一个口）。
const earliestYear = useEarliestYear('Sales Invoice')
const rawMonthParam = computed(() => String((Array.isArray(route.query.month) ? route.query.month[0] : route.query.month) ?? '').trim())
const parsedMonth = computed(() => {
  const raw = rawMonthParam.value
  const full = /^(\d{4})-(0?[1-9]|1[0-2])$/.exec(raw)
  if (full) return { year: Number(full[1]), key: `${full[1]}-${full[2]!.padStart(2, '0')}` }
  const short = /^(0?[1-9]|1[0-2])$/.exec(raw)
  if (short) {
    const baseYear = /^\d{4}$/.test(String(route.query.year || '')) ? Number(route.query.year) : siteYear.value
    return { year: baseYear, key: `${baseYear}-${short[1]!.padStart(2, '0')}` }
  }
  return null
})
/** 全年那格的小字：几张，有红字退货再带红字的张数和金额。 */
const year = computed(() => parsedMonth.value?.year ?? (/^\d{4}$/.test(String(route.query.year || '')) ? Number(route.query.year) : siteYear.value))
const monthKey = computed(() => parsedMonth.value?.key || '')
const statusFilter = computed<'unpaid' | 'overdue' | ''>(() => {
  const raw = String((Array.isArray(route.query.status) ? route.query.status[0] : route.query.status) ?? '').trim().toLowerCase()
  return raw === 'unpaid' || raw === 'overdue' ? raw : ''
})
const years = computed(() => ledgerYears(siteYear.value, earliestYear.value, year.value))
const category = computed(() => salesCategories().find((row) => row.label === route.query.cat))
const channel = computed<LedgerChannel>(() => normalizeLedgerChannel(route.query.channel))
const channelTitle = computed(() => LEDGER_CHANNEL_TABS.find((tab) => tab.key === channel.value)?.label || '全部')
const tabs = computed(() => [{ key: '', label: '全部品类' }, ...salesCategories().map((row) => ({ key: row.label, label: row.label }))])
const query = ref(String(route.query.q || ''))
watch(() => route.query.q, (value) => { query.value = String(value || '') })

// 按月读：默认「全部」档由服务端分组求和、哪个月展开才读那个月的单；切到「银行流水」或「发票」时按需有界分页读齐当年销售单与全期收款、销项票、记账凭证冲抵集。
const scopeFilter = computed(() => ({ customer: String(route.query.customer || '') || undefined, day: String(route.query.day || '') || undefined }))
const scopeKey = computed(() => [year.value, scopeFilter.value.customer || '', scopeFilter.value.day || ''].join('|'))
const heads = useScopedRead(() => channel.value ? '' : scopeKey.value, () => channel.value ? undefined : useSalesMonthHeads(year.value, scopeFilter.value))
const yearInvoices = useScopedRead(() => channel.value ? String(year.value) : '', () => channel.value ? useSalesYearAllInvoices(year.value) : undefined)
const channelLinks = useScopedRead(() => channel.value ? 'active' : '', () => channel.value ? useSalesChannelLinks() : undefined)
const channelBaseReads = computed(() => [
  yearInvoices.value || {},
  channelLinks.value?.payments || {},
  channelLinks.value?.vats || {},
  channelLinks.value?.journalEntries || {},
])
const channelReady = computed(() => !channel.value || Boolean(
  yearInvoices.value?.data
  && channelLinks.value?.payments.data
  && channelLinks.value?.vats.data
  && channelLinks.value?.journalEntries.data,
))
const channelIndex = computed(() => {
  if (!channel.value || !channelReady.value || !channelLinks.value) return null
  return buildLedgerChannelIndex({
    invoiceDoctype: 'Sales Invoice',
    paymentDirection: 'Receive',
    payments: channelLinks.value.payments.data || [],
    vats: channelLinks.value.vats.data || [],
    journalSettledInvoiceNames: (channelLinks.value.journalEntries.data || []).map((row) => row.against_voucher_no),
  })
})
const salesInvoicesByDelivery = computed(() => {
  const map = new Map<string, SalesDocument[]>()
  for (const doc of yearInvoices.value?.data || []) {
    for (const line of doc.items || []) {
      if (!line.delivery_note) continue
      const list = map.get(line.delivery_note)
      if (list) {
        if (!list.includes(doc)) list.push(doc)
      } else {
        map.set(line.delivery_note, [doc])
      }
    }
  }
  return map
})
function matchesChannelDoc(type: SalesDocType, row: SalesDocument): boolean {
  if (!channel.value) return true
  const idx = channelIndex.value
  if (!idx) return false
  if (type === 'Sales Invoice') return idx.matchesInvoice(row, channel.value)
  if (type === 'Payment Entry') return idx.matchesPayment(row, channel.value)
  if (type === 'Delivery Note') {
    const linked = salesInvoicesByDelivery.value.get(row.name)
    if (linked?.length) return linked.some((si) => idx.matchesInvoice(si, channel.value))
    return true
  }
  return true
}

type MonthRead = ReturnType<typeof useSalesMonthInvoices>
const monthReads = shallowRef(new Map<string, MonthRead>())
let monthScope: EffectScope | undefined
watch(scopeKey, () => { monthScope?.stop(); monthScope = effectScope(); monthReads.value = new Map() }, { immediate: true })
onScopeDispose(() => monthScope?.stop())
// 这个月要读的销售单数已知（月份合计带张数）：读着时先按前几行占住高度，读回来不把下面几个月推走（审计 P1-5）。
const monthReserve = (n?: number | string | null) => (Number(n) > 0 ? `${(Math.min(Number(n), 4) + 1) * 34}px` : undefined)
function loadMonth(key: string) {
  if (channel.value || monthReads.value.has(key) || !monthScope) return
  const read = monthScope.run(() => useSalesMonthInvoices(key, scopeFilter.value))
  if (read) monthReads.value = new Map(monthReads.value).set(key, read)
}
// 发票号只在搜索时才读（已开分档关联时直接复用全期销项票）。
const vat = useScopedRead(() => !channel.value && route.query.q ? 'search' : '', () => !channel.value && route.query.q ? useSalesDocuments('VAT Invoice', undefined, 2000) : undefined)
const items = useScopedRead(() => category.value?.itemGroup || '', () => category.value ? useItemsInGroup(category.value.itemGroup) : undefined)
const orders = useScopedRead(() => '', useOrders)
const late = computed(() => (orders.value?.data || []).filter((order) => isPlanOrder(order) && isOrderDue(order)))
const analytics = useScopedRead(() => !channel.value && category.value ? String(year.value) : '', () => !channel.value && category.value ? {
  value: useSalesItemAnalytics(year.value, 'Value'), quantity: useSalesItemAnalytics(year.value, 'Quantity'),
} : undefined)
const activityDates = computed<[string, string]>(() => {
  const end = year.value === siteYear.value ? today() : yearRange(year.value)[1]
  const from = new Date(`${end}T00:00:00Z`)
  const days = Math.min(366, Math.max(1, Number(route.query.days) || 60))
  from.setUTCDate(from.getUTCDate() - days + 1)
  const start = from.toISOString().slice(0, 10)
  const yearStart = yearRange(year.value)[0]
  return [start > yearStart ? start : yearStart, end]
})
// 原生 details 折起只隐藏内容。让明细读取和表格一起随开关创建、释放，全年汇总仍独立读取。
const activityOpen = ref(false)
const activity = useScopedRead(() => activityOpen.value ? activityDates.value.join(',') : '', () => activityOpen.value ? {
  sales: useSalesDocuments('Sales Invoice', activityDates.value),
  payment: useSalesDocuments('Payment Entry', activityDates.value),
  delivery: useSalesDocuments('Delivery Note', activityDates.value),
} : undefined)
const stats = useScopedRead(() => String(year.value), () => useSalesActivityTotals(year.value))
const aging = useScopedRead(() => '', () => useSalesAging<{ party: string; party_name?: string; range2: number }>(true))
const overdue = useScopedRead(() => '', () => useSalesAging<{ party: string; voucher_type: string; voucher_no: string; posting_date: string; range2: number }>())
const agedVouchers = computed(() => (overdue.value?.data?.result || []).filter((row) => row?.voucher_no && Number(row.range2)))
const lateInvoices = computed(() => new Set(agedVouchers.value.filter((row) => Number(row.range2) > 0).map((row) => row.voucher_no)))
const lateParties = computed(() => (aging.value?.data?.result || []).filter((row) => row?.party && Number(row.range2) > 0)
  .sort((a, b) => Number(b.range2) - Number(a.range2)))
const itemCodes = computed(() => new Set(items.value?.data?.map((row) => row.name)))
const categoryTotal = (rows?: { entity: string; total: number }[]) => (rows || [])
  .filter((row) => row && itemCodes.value.has(row.entity)).reduce((sum, row) => sum + Number(row.total || 0), 0)
const invoicesBySale = computed(() => {
  const grouped = new Map<string, string[]>()
  const vatRows = channel.value ? (channelLinks.value?.vats.data || []) : (vat.value?.data || [])
  for (const row of vatRows) {
    for (const line of row.allocations || []) {
      if (line.reference_doctype !== 'Sales Invoice' || !row.invoice_no) continue
      grouped.set(line.reference_name, [...(grouped.get(line.reference_name) || []), row.invoice_no])
    }
  }
  return grouped
})

function display(type: SalesDocType, row: SalesDocument) {
  const lines = (row.items || []).filter((line) => (!category.value || itemCodes.value.has(line.item_code))
    && (!route.query.variant || itemLabel(line) === route.query.variant))
  const label = row.is_return ? (type === 'Delivery Note' ? '退回发货' : row.bizhub_deduction_credit ? '扣重红字' : '红字退货') : salesDocLabel[type]
  const amount = category.value && type === 'Sales Invoice' ? lines.reduce((sum, line) => sum + Number(line.base_net_amount || 0), 0)
    : Number(type === 'Payment Entry' ? row.paid_amount : row.grand_total)
  return {
    name: row.name, doctype: type, date: row.posting_date, customerKey: row.customer || row.party, customer: row.customer_name || row.party_name || '—',
    label, product: lineSummary(lines), amount, lines, is_return: row.is_return,
    status: type === 'Sales Invoice' && !row.is_return ? (lateInvoices.value.has(row.name) ? '逾期' : Number(row.outstanding_amount) > 0 ? '有未收' : '已结清') : '',
  }
}
function matches(type: SalesDocType, row: SalesDocument) {
  if (!matchesChannelDoc(type, row)) return false
  const record = display(type, row)
  if (category.value && type !== 'Payment Entry' && !record.lines.length) return false
  if (route.query.customer && route.query.customer !== (row.customer || row.party)) return false
  if (route.query.variant && !record.lines.length) return false
  if (route.query.day && row.posting_date !== route.query.day) return false
  if (monthKey.value && row.posting_date.slice(0, 7) !== monthKey.value) return false
  if (statusFilter.value === 'unpaid' && (type !== 'Sales Invoice' || row.is_return || Number(row.outstanding_amount || 0) <= 0)) return false
  if (statusFilter.value === 'overdue' && (type !== 'Sales Invoice' || row.is_return || !lateInvoices.value.has(row.name))) return false
  return includesSearch([record.customer, row.po_no, row.lr_no, ...(invoicesBySale.value.get(row.name) || []),
    ...record.lines.flatMap((line) => [line.item_name, line.description])], String(route.query.q || ''))
}
const loadedInvoices = computed(() => channel.value
  ? (yearInvoices.value?.data || []).filter((row) => matchesChannelDoc('Sales Invoice', row))
  : [...monthReads.value.values()].flatMap((read) => read.data || []))
const channelMonthsByKey = computed(() => {
  const map = new Map<string, SalesDocument[]>()
  if (!channel.value || !channelReady.value) return map
  if (category.value && !items.value?.data) return map
  for (const doc of yearInvoices.value?.data || []) {
    if (!matches('Sales Invoice', doc)) continue
    const key = doc.posting_date.slice(0, 7)
    const bucket = map.get(key)
    if (bucket) bucket.push(doc)
    else map.set(key, [doc])
  }
  return map
})
function sourceMonthDocs(key: string): SalesDocument[] {
  if (channel.value) return channelMonthsByKey.value.get(key) || []
  return (monthReads.value.get(key)?.data || []).filter((row) => matches('Sales Invoice', row))
}
const monthRows = (key: string) => sourceMonthDocs(key).map((row) => display('Sales Invoice', row))
// 客户、日期已在服务端汇总。只有逐行筛选才需要按已加载的明细算小计。
const filterDetails = computed(() => Boolean(route.query.q || route.query.variant || statusFilter.value))
function monthBatches(key: string) {
  const docs = sourceMonthDocs(key)
  return salesBatches(docs).map(batch => {
    const row = display('Sales Invoice', batch)
    if (batch.members?.some(member => lateInvoices.value.has(member.name))) row.status = '逾期'
    return { ...row, batch }
  })
}
const activeBatch = ref<SalesBatch>()
function openBatch(batch: SalesBatch) {
  if (batch.members) activeBatch.value = batch
  else open('Sales Invoice', batch.name)
}
// 品类的各月数量和不含税金额照销售分析报表（服务端按货品、按月算好），只取本品类的货品。
const categoryMonths = computed(() => {
  const months = new Map<number, { value: number; quantity: number }>()
  const add = (reply: { result?: Record<string, unknown>[]; columns?: { fieldname: string }[] } | null | undefined, field: 'value' | 'quantity') => {
    const periods = (reply?.columns || []).map((column) => column.fieldname).filter((name) => !['entity', 'entity_name', 'stock_uom', 'total'].includes(name))
    for (const row of reply?.result || []) {
      if (!row || !itemCodes.value.has(String(row.entity))) continue
      periods.forEach((name, index) => {
        const month = months.get(index + 1) || { value: 0, quantity: 0 }
        month[field] += Number(row[name] || 0)
        months.set(index + 1, month)
      })
    }
  }
  add(analytics.value?.value.data, 'value')
  add(analytics.value?.quantity.data, 'quantity')
  return months
})
const monthly = computed(() => {
  if (channel.value) {
    return [...channelMonthsByKey.value.keys()]
      .filter((key) => !monthKey.value || key === monthKey.value)
      .map((key) => {
        const rows = monthRows(key)
        return { key, m: Number(key.slice(5, 7)), n: rows.length, total: total(rows) }
      })
      .filter((group) => group.n > 0)
      .sort((a, b) => b.key.localeCompare(a.key))
  }
  return (heads.value?.data || []).filter((head) => head && Number(head.n) > 0)
    .map((head) => ({ ...head, m: Number(head.m), key: `${year.value}-${String(head.m).padStart(2, '0')}` }))
    .filter((head) => !monthKey.value || head.key === monthKey.value)
    // 销退相抵时数量和金额都可能为零，只有明细取全后才能判定没有匹配的流水。
    .filter((head) => !(category.value || filterDetails.value) || !monthReads.value.get(head.key)?.data
      || monthReads.value.get(head.key)?.hasNextPage || monthRows(head.key).length > 0)
    .sort((a, b) => b.key.localeCompare(a.key))
})
const expandAll = computed(() => Boolean(route.query.q || route.query.day || monthKey.value || statusFilter.value || (category.value && route.query.customer)))
const customerList = useScopedRead(() => '', () => useCustomers())
const customers = computed(() => (customerList.value?.data || []).map((row) => [row.name, row.customer_name || row.name] as const))
const variants = computed(() => [...new Set(loadedInvoices.value.flatMap((row) => (row.items || [])
  .filter((line) => !category.value || itemCodes.value.has(line.item_code)).map(itemLabel)))].sort())
// 销售明细都来自同一张可见发货单，且整单数量一致才合并。分批、退货及未关联单各自保留。
const recent = computed(() => {
  const sources = activity.value
  if (!sources) return []
  const deliveries = (sources.delivery.data || []).filter(row => matches('Delivery Note', row))
  const byName = new Map(deliveries.map(doc => [doc.name, doc]))
  const merged = new Set<string>()
  const salesRows = (sources.sales.data || []).filter(doc => matches('Sales Invoice', doc)).map(doc => {
    const row = display('Sales Invoice', doc)
    const lines = doc.items || []
    const linked = lines[0]?.delivery_note
    const delivery = linked && byName.get(linked)
    if (!delivery || doc.is_return || delivery.is_return || !lines.every(line => line.delivery_note === linked)
      || !delivery.items?.length || doc.customer !== delivery.customer || doc.posting_date !== delivery.posting_date
      || Number(doc.grand_total) !== Number(delivery.grand_total)) return row
    const quantities = (items: typeof lines) => items.map(line =>
      JSON.stringify([line.item_code, line.stock_uom || line.uom, Number(line.stock_qty ?? line.qty)])).sort()
    if (JSON.stringify(quantities(lines)) !== JSON.stringify(quantities(delivery.items))) return row
    merged.add(delivery.name)
    return { ...row, label: '销售单＋发货', shipment: delivery.name }
  })
  return [
    ...salesRows,
    ...(sources.payment.data || []).filter((row) => matches('Payment Entry', row)).map((row) => display('Payment Entry', row)),
    ...deliveries.filter(doc => !merged.has(doc.name)).map(doc => display('Delivery Note', doc)),
  ].sort((a, b) => b.date.localeCompare(a.date))
})

const spec: PresentSpec = { spec_version: 1, kind: 'table', title: '', columns: [
  { field: 'date', label: '日期', format: 'date', width: '92px' }, { field: 'customer', label: '客户' }, { field: 'product', label: '货品及规格' },
  { field: 'amount', label: '金额', format: 'decimal2', width: '120px' }, { field: 'status', label: '收款状态', width: '96px' },
] }
const rowKey = (row: Record<string, unknown>) => `${row.doctype}:${row.name}`
const creating = ref(false)
const writing = ref(false)
function created(name?: string) {
  if (!name) return
  creating.value = false
  reread()
  open('Sales Invoice', name)
}
const active = ref<{ doctype: SalesDocType; name: string }>()
const trail = ref<{ doctype: SalesDocType; name: string }[]>([])
function open(doctype: SalesDocType, name: string) {
  if (active.value) trail.value.push(active.value)
  active.value = { doctype, name }
}
function close() { activeBatch.value = undefined; active.value = undefined; trail.value = [] }
watch(() => route.query, close)
// 多行的单子一行写合计，点货品数量后面的“›”逐块列（共用 erpnext/lineDetails）；日期列一律顶格。
const expanded = useExpandedRows()
watch([year, category, channel], () => expanded.clear())
// 年度和月度读数沿用原单来源卡，账龄按客户列出未收原单。
type Summary = 'year' | 'month' | 'category' | 'aging'
const summary = ref<Summary>()
const origin = useFinancialNumberOrigin()
const statsPeriodEnd = computed(() => stats.value?.end || (year.value === siteYear.value ? today() : yearRange(year.value)[1]))
const periodAllInvoices = computed(() => {
  const [start] = yearRange(year.value)
  const end = statsPeriodEnd.value
  return (yearInvoices.value?.data || []).filter((doc) => doc.posting_date >= start && doc.posting_date <= end)
})
const periodChannelInvoices = computed(() => periodAllInvoices.value.filter((doc) => matchesChannelDoc('Sales Invoice', doc)))
const channelYearNonReturnAll = computed(() => periodAllInvoices.value.filter((doc) => !doc.is_return))
const channelYearNonReturn = computed(() => periodChannelInvoices.value.filter((doc) => !doc.is_return))
const channelYearReturn = computed(() => periodChannelInvoices.value.filter((doc) => Boolean(doc.is_return)))
const channelYearSale = computed(() => sumAmount(channelYearNonReturn.value.map((doc) => doc.grand_total)))
const channelYearTotals = computed(() => [
  ...(channelYearNonReturn.value.length ? [{ n: channelYearNonReturn.value.length, is_return: 0, total: channelYearSale.value }] : []),
  ...(channelYearReturn.value.length ? [{ n: channelYearReturn.value.length, is_return: 1, total: sumAmount(channelYearReturn.value.map((doc) => doc.grand_total)) }] : []),
])
const channelCategorySummary = computed(() => {
  const byItem = new Map<string, { entity: string; entity_name: string; total: number; quantity: number }>()
  if (!channel.value || !channelReady.value || !items.value?.data) return { value: 0, quantity: 0, rows: [] }
  for (const doc of (yearInvoices.value?.data || []).filter((row) => matchesChannelDoc('Sales Invoice', row))) {
    for (const line of doc.items || []) {
      if (!itemCodes.value.has(line.item_code)) continue
      const current = byItem.get(line.item_code) || {
        entity: line.item_code,
        entity_name: line.item_name || line.item_code,
        total: 0,
        quantity: 0,
      }
      current.total += Number(line.base_net_amount || 0)
      current.quantity += Number(line.stock_qty ?? line.qty ?? 0)
      byItem.set(line.item_code, current)
    }
  }
  const rows = [...byItem.values()].filter((row) => Math.abs(row.total) > 1e-6 || Math.abs(row.quantity) > 1e-6)
    .sort((a, b) => b.total - a.total)
  return {
    value: sumAmount(rows.map((row) => row.total)),
    quantity: rows.reduce((sum, row) => sum + row.quantity, 0),
    rows,
  }
})
const monthWindow = computed<[string, string]>(() => {
  const end = statsPeriodEnd.value
  return [`${end.slice(0, 7)}-01`, end]
})
const monthAllInvoices = computed(() => {
  const [from, to] = monthWindow.value
  return (yearInvoices.value?.data || []).filter((doc) => doc.posting_date >= from && doc.posting_date <= to)
})
const monthChannelInvoices = computed(() => monthAllInvoices.value.filter((doc) => matchesChannelDoc('Sales Invoice', doc)))
const monthChannelNonReturn = computed(() => monthChannelInvoices.value.filter((doc) => !doc.is_return))
const monthChannelReturn = computed(() => monthChannelInvoices.value.filter((doc) => Boolean(doc.is_return)))
const monthChannelSaleTotal = computed(() => sumAmount(monthChannelNonReturn.value.map((doc) => doc.grand_total)))
const monthChannelRows = computed(() => [
  ...(monthChannelNonReturn.value.length ? [{ is_return: 0, n: monthChannelNonReturn.value.length, total: monthChannelSaleTotal.value }] : []),
  ...(monthChannelReturn.value.length ? [{ is_return: 1, n: monthChannelReturn.value.length, total: sumAmount(monthChannelReturn.value.map((doc) => doc.grand_total)) }] : []),
])
const monthAllReceipts = computed(() => {
  const [from, to] = monthWindow.value
  return (channelLinks.value?.payments.data || []).filter((pe) => (pe.posting_date || '') >= from && (pe.posting_date || '') <= to)
})
const monthChannelReceipts = computed(() => monthAllReceipts.value.filter((pe) => matchesChannelDoc('Payment Entry', pe)))
const monthChannelReceiptTotal = computed(() => sumAmount(monthChannelReceipts.value.map((pe) => pe.paid_amount)))

// 全年销售和红字退货分开点（12-09 所有者要数字下面只放数，红字退货挪进点开后的“全年合计”，做法同本月）。
function openYearSale(isReturn: number, expected: number) {
  const data = stats.value
  if (!data) return
  const name = `${year.value} 年${isReturn ? '红字退货' : '销售'}`
  const filters = { ...data.saleFilters, is_return: isReturn }
  if (!channel.value) {
    void origin.open({ kind: 'sum', doctype: 'Sales Invoice', label: name, expected, filters })
    return
  }
  const universe = isReturn ? periodAllInvoices.value.filter((doc) => Boolean(doc.is_return)) : channelYearNonReturnAll.value
  void origin.open({
    kind: 'sum',
    doctype: 'Sales Invoice',
    label: `${name} · ${channelTitle.value}`,
    expected,
    filters: { ...filters, ...partitionNameFilter(universe, isReturn ? channelYearReturn.value : channelYearNonReturn.value) },
  })
}
function openMonthSale(isReturn: number, expected: number) {
  const data = stats.value
  if (!data) return
  const key = data.end.slice(0, 7)
  const [from, end] = monthRange(key)
  const to = end < data.end ? end : data.end
  const baseFilters = { ...data.monthFilters, posting_date: ['between', [from, to]], is_return: isReturn }
  if (!channel.value) {
    void origin.open({ kind: 'sum', doctype: 'Sales Invoice', expected, label: key + (isReturn ? ' 红字退货' : ' 销售'), filters: baseFilters })
    return
  }
  const universe = monthAllInvoices.value.filter((doc) => Number(Boolean(doc.is_return)) === isReturn)
  const matched = monthChannelInvoices.value.filter((doc) => Number(Boolean(doc.is_return)) === isReturn)
  void origin.open({
    kind: 'sum',
    doctype: 'Sales Invoice',
    expected,
    label: `${key} ${isReturn ? '红字退货' : '销售'} · ${channelTitle.value}`,
    filters: { ...baseFilters, ...partitionNameFilter(universe, matched) },
  })
}
function openMonthReceipts() {
  const data = stats.value
  if (!data) return
  if (!channel.value) {
    void origin.open({ kind: 'sum', doctype: 'Payment Entry', label: data.end.slice(0, 7) + ' 收款', filters: data.receiptFilters, expected: Number(data.monthPaid.data?.[0]?.total || 0) })
    return
  }
  void origin.open({
    kind: 'sum',
    doctype: 'Payment Entry',
    label: `${data.end.slice(0, 7)} 收款 · ${channelTitle.value}`,
    filters: { ...data.receiptFilters, ...partitionNameFilter(monthAllReceipts.value, monthChannelReceipts.value) },
    expected: monthChannelReceiptTotal.value,
  })
}
function closeSummary() {
  origin.close()
  summary.value = undefined
}
watch([year, category, channel], closeSummary)
const summaryTitles: Record<Summary, string> = { year: '全年合计', month: '本月合计', category: '年度品类销售明细', aging: '逾期超 180 天未收' }
const monthSale = computed(() => stats.value?.monthSales.data?.find((row) => !row.is_return))
const yearSale = computed(() => Number(stats.value?.totals.data?.find((row) => !row.is_return)?.total || 0))
const lateTotal = computed(() => lateParties.value.reduce((sum, row) => sum + Number(row.range2 || 0), 0))
function filter(key: string, value: string) {
  void router.replace({ query: { ...route.query, ...(key === 'cat' ? { variant: undefined } : {}), ...(key === 'year' ? { day: undefined, month: undefined } : {}), [key]: value || undefined } })
}
// 收进“筛选 (N)”的月份、收款状态、规格，选了就在筛选栏下面列成可删小标签。
const appliedFilters = computed<AppliedFilter[]>(() => [
  ...(monthKey.value ? [{ key: 'month', label: `月份：${monthKey.value}` }] : []),
  ...(statusFilter.value ? [{ key: 'status', label: `收款：${statusFilter.value === 'overdue' ? '逾期未收' : '未收款'}` }] : []),
  ...(route.query.variant ? [{ key: 'variant', label: `规格：${String(route.query.variant)}` }] : []),
])
function clearFilters() {
  query.value = ''
  void router.replace({ query: { ...route.query, channel: undefined, cat: undefined, q: undefined, customer: undefined, variant: undefined, day: undefined, month: undefined, status: undefined } })
}
function reread() {
  void heads.value?.reload()
  for (const read of monthReads.value.values()) void read.reload()
  void yearInvoices.value?.reload()
  void channelLinks.value?.reload()
  void vat.value?.reload()
  void activity.value?.sales.reload()
  void activity.value?.payment.reload()
  void activity.value?.delivery.reload()
  void stats.value?.totals.reload()
  void stats.value?.monthSales.reload()
  void stats.value?.monthPaid.reload()
  void orders.value?.reload()
  void aging.value?.reload()
  void overdue.value?.reload()
  void analytics.value?.value.reload()
  void analytics.value?.quantity.reload()
}
type Row = ReturnType<typeof display>
function total(month: Row[]) { return sumAmount(month.map((row) => row.amount)) }
function categoryQuantity(month: Row[]) {
  if (!category.value?.unit) return ''
  const lines = month.flatMap((row) => row.lines)
  const unit = category.value.unit
  const matchesUnit = (uom?: string) => uom === unit || (['克', 'g'].includes(unit) && ['克', 'g', 'Gram'].includes(uom || ''))
  const values = lines.map((line) => matchesUnit(line.uom) ? line.qty : matchesUnit(line.stock_uom) ? line.stock_qty : undefined)
  if (values.some((value) => value == null)) return ''
  return ` · ${fmtNumber(values.reduce<number>((sum, value) => sum + Number(value), 0), 3, 'NaN')} ${unit}`
}
</script>

<template>
  <div class="desktop-sales-page desktop-sales-ledger">
    <UiPageHeader title="销售流水">
      <template #actions>
        <UiButton :disabled="!erpnextBoot?.bizhub_page_write" :title="erpnextBoot?.bizhub_page_write ? undefined : '只读账号'" variant="primary"
          @click="creating = true">记销售单</UiButton>
      </template>
    </UiPageHeader>

    <UiDetailPanel v-if="creating" open title="记销售单" @close="!writing && (creating = false)">
      <SalesCustomerWrite :initial-customer="scopeFilter.customer" @busy="writing = $event" @saved="created" />
    </UiDetailPanel>

    <UiStatRow label="销售汇总">
      <div class="ui-stat"><span>{{ year }} 年{{ category ? ` ${category.label}` : '' }}销售</span>
        <ReadBlock v-if="channel" :reads="[...channelBaseReads, ...(category ? [items || {}] : []), stats?.totals || {}]" :label="category ? '年度品类销售' : '年度销售'">
          <template v-if="channelReady && stats && (!category || items?.data)">
            <template v-if="category">
              <b><UiNumberOrigin :value="money(channelCategorySummary.value)" :label="category.label + '年度销售'" @open="summary = 'category'" /></b>
              <small>{{ fmtNumber(channelCategorySummary.quantity, 3, 'NaN') }} {{ category.unit }}</small>
            </template>
            <template v-else>
              <b><UiNumberOrigin :value="money(channelYearSale)" :label="year + ' 年销售'" @open="summary = 'year'; openYearSale(0, channelYearSale)" /></b>
              <small>{{ channelYearNonReturn.length }} 张</small>
            </template>
          </template>
        </ReadBlock>
        <ReadBlock v-else-if="category" :reads="[analytics?.value || {}, analytics?.quantity || {}, items || {}]" label="年度品类销售">
          <template v-if="analytics?.value.data && analytics.quantity.data && items?.data">
            <b><UiNumberOrigin :value="money(categoryTotal(analytics.value.data.result))" :label="category.label + '年度销售'" @open="summary = 'category'" /></b>
            <small>{{ fmtNumber(categoryTotal(analytics.quantity.data.result), 3, 'NaN') }} {{ category.unit }}</small>
          </template>
        </ReadBlock>
        <ReadBlock v-else :reads="stats?.totals || {}" label="年度销售">
          <template v-if="stats?.totals.data">
            <b><UiNumberOrigin :value="money(yearSale)" :label="year + ' 年销售'" @open="summary = 'year'; openYearSale(0, yearSale)" /></b>
            <small>{{ stats.totals.data.find((row) => !row.is_return)?.n || 0 }} 张</small>
          </template>
        </ReadBlock></div>
      <div class="ui-stat"><span>{{ year === siteYear ? '本月销售' : '12 月销售' }}</span>
        <ReadBlock v-if="channel" :reads="[...channelBaseReads, stats?.monthSales || {}]" label="本月销售">
          <template v-if="channelReady && stats">
            <b><UiNumberOrigin :value="money(monthChannelSaleTotal)" label="本月销售" @open="summary = 'month'; openMonthSale(0, monthChannelSaleTotal)" /></b>
            <small>{{ monthChannelNonReturn.length }} 张</small>
          </template>
        </ReadBlock>
        <ReadBlock v-else :reads="stats?.monthSales || {}" label="本月销售"><template v-if="stats?.monthSales.data">
          <b><UiNumberOrigin :value="money(Number(monthSale?.total || 0))" label="本月销售" @open="summary = 'month'; openMonthSale(0, Number(monthSale?.total || 0))" /></b>
          <small>{{ monthSale?.n || 0 }} 张</small>
        </template></ReadBlock></div>
      <div class="ui-stat" :class="{ 'is-notice': lateParties.length }"><span>逾期超 180 天未收</span>
        <ReadBlock :reads="aging || {}" label="应收账龄"><template v-if="aging?.data">
          <b><UiNumberOrigin :value="money(lateTotal)" label="逾期超 180 天未收" @open="summary = 'aging'" /></b>
          <small>{{ lateParties.length }} 家客户</small>
        </template></ReadBlock></div>
      <div class="ui-stat"><span>到期未发订单</span>
        <ReadBlock :reads="orders || {}" label="到期未发订单">
          <b v-if="orders?.data"><UiNumberOrigin :value="(orders.hasNextPage ? '至少 ' : '') + late.length + ' 张'" label="到期未发订单"
            @open="router.push({ path: '/sales/plans', query: { status: 'due' } })" /></b>
        </ReadBlock></div>
    </UiStatRow>

    <!-- 筛选栏只占一行（所有者 12-09 批，共用 UiFilterBar）：左边三档切换和搜索；中间客户、品类；
         规格收进“筛选 (N)”并在下面列成可删小标签；最右年份和某天。 -->
    <UiFilterBar label="销售筛选" :applied="appliedFilters" :more-count="appliedFilters.length"
      :clearable="['channel', 'cat', 'q', 'customer', 'variant', 'day', 'month', 'status'].some((key) => route.query[key])"
      refresh @remove="filter($event, '')" @clear="clearFilters" @refresh="reread">
      <template #lead>
        <UiTabs :tabs="LEDGER_CHANNEL_TABS" :model-value="channel" aria-label="结算与发票范围" @update:model-value="filter('channel', $event)" />
        <UiSearchToggle v-model="query" label="搜索销售" :applied="String(route.query.q || '')" @clear="query = ''; filter('q', '')" placeholder="搜索客户、产品或规格" @submit="filter('q', query.trim())" />
      </template>
      <select :value="String(route.query.customer || '')" aria-label="客户" @change="filter('customer', ($event.target as HTMLSelectElement).value)">
        <option value="">全部客户</option><option v-for="[name, label] in customers" :key="name" :value="name">{{ label }}</option>
      </select>
      <select v-if="tabs.length > 1" :value="category?.label || ''" aria-label="品类" @change="filter('cat', ($event.target as HTMLSelectElement).value)">
        <option v-for="tab in tabs" :key="tab.key" :value="tab.key">{{ tab.label }}</option>
      </select>
      <template #more>
        <label>收款状态
          <select :value="statusFilter" @change="filter('status', ($event.target as HTMLSelectElement).value)">
            <option value="">全部状态</option><option value="unpaid">未收款</option><option value="overdue">逾期未收</option>
          </select>
        </label>
        <label>月份
          <select :value="monthKey" @change="filter('month', ($event.target as HTMLSelectElement).value)">
            <option value="">全部月份</option>
            <option v-for="m in 12" :key="m" :value="`${year}-${String(m).padStart(2, '0')}`">{{ m }} 月</option>
          </select>
        </label>
        <label v-if="category">规格
          <select :value="String(route.query.variant || '')" @change="filter('variant', ($event.target as HTMLSelectElement).value)">
            <option value="">全部货品及规格</option><option v-for="label in variants" :key="label">{{ label }}</option>
          </select>
        </label>
      </template>
      <template #end>
        <select :value="year" aria-label="年份" @change="filter('year', ($event.target as HTMLSelectElement).value)">
          <option v-for="item in years" :key="item" :value="item">{{ item }} 年</option>
        </select>
        <UiDateField :model-value="String(route.query.day || '')" :min="yearRange(year)[0]" :max="yearRange(year)[1]" aria-label="查看某天" @change="filter('day', ($event.target as HTMLInputElement).value)" compact />
      </template>
    </UiFilterBar>
    <section class="desktop-sales-card" aria-label="近期动态">
      <details class="desktop-sales-activity" @toggle="activityOpen = ($event.currentTarget as HTMLDetailsElement).open">
        <summary>近期动态</summary>
        <div v-if="activityOpen" class="desktop-sales-activity__body">
          <div>
            <ReadBlock v-if="channel" :reads="channelBaseReads" label="结算与发票关联" />
            <ReadBlock :reads="activity?.sales || {}" label="近期销售单" />
            <ReadBlock :reads="activity?.payment || {}" label="近期收款" />
            <ReadBlock :reads="activity?.delivery || {}" label="近期发货" />
            <ReadBlock v-if="category" :reads="items || {}" label="品类货品" />
            <DataView v-if="channelReady && (activity?.sales.data || activity?.payment.data || activity?.delivery.data)" :spec="spec" :rows="recent" :row-key="rowKey" :row-clickable="() => true"
              :row-expanded="row => expanded.isOpen('recent:' + rowKey(row))" compact
              @row-activate="open($event.doctype as SalesDocType, String($event.name))">
              <template #cell-product="{ row }">
                <LineExpandButton v-if="row.lines.length > 1" trailing :open="expanded.isOpen('recent:' + rowKey(row))" @toggle="expanded.toggle('recent:' + rowKey(row))" />
                <UiTag meaning="info">{{ row.label }}</UiTag> {{ row.product }}
                <UiButton v-if="row.shipment" @click.stop="open('Delivery Note', row.shipment)">查看发货单</UiButton>
              </template>
              <template #row-detail="{ row }"><LineDetailTable :lines="row.lines" /></template>
            </DataView>
            <div class="desktop-sales-actions">
              <UiButton v-for="source in [activity?.sales, activity?.payment, activity?.delivery].filter(source => source?.hasNextPage)" :key="source === activity?.sales ? 'sale' : source === activity?.payment ? 'payment' : 'delivery'"
                :disabled="source?.loading" @click="source?.next()">读取更多{{ source === activity?.sales ? '销售' : source === activity?.payment ? '收款' : '发货' }}</UiButton>
              <UiButton v-if="activityDates[0] > yearRange(year)[0]" @click="filter('days', String((Number(route.query.days) || 60) + 60))">再往前看</UiButton>
            </div>
          </div>
        </div>
      </details>
    </section>

    <section class="desktop-sales-card" aria-label="销售按月流水">
      <ReadBlock :reads="channel ? [...channelBaseReads, ...(category ? [items || {}] : [])] : [heads || {}, ...(category ? [items || {}, analytics?.value || {}, analytics?.quantity || {}] : [])]" label="销售流水">
        <MonthFoldList v-if="(channel ? channelReady && (!category || items?.data) : heads?.data && (!category || (items?.data && analytics?.value.data && analytics.quantity.data)))" :groups="monthly" :reference-year="year"
          :reset-key="scopeKey + ':' + (category?.label || '') + ':' + channel + ':' + monthKey + ':' + statusFilter" :expand-all="expandAll" empty-text="当前筛选没有销售单">
          <template #summary="{ group }">
            <template v-if="channel || ((category || filterDetails) && monthReads.get(group.key)?.data)">· {{ !channel && monthReads.get(group.key)?.hasNextPage ? '已加载小计 ' : '' }}{{ monthRows(group.key).length }} 张{{ categoryQuantity(monthRows(group.key)) }} · {{ category ? '不含税' : '价税合计' }} {{ money(total(monthRows(group.key))) }}</template>
            <template v-else-if="category && !filterDetails && !route.query.customer && !route.query.day">· {{ fmtNumber(categoryMonths.get(group.m)?.quantity || 0, 3, 'NaN') }} {{ category.unit }} · 不含税 {{ money(categoryMonths.get(group.m)?.value || 0) }}</template>
            <template v-else-if="!category && !filterDetails">· {{ group.n }} 张 · 价税合计 {{ money(Number(group.total)) }}</template>
          </template>
          <template #month="{ group }">
            <div :onVnodeMounted="() => loadMonth(group.key)">
            <ReadBlock :reads="channel ? [] : (monthReads.get(group.key) || {})" :label="`${group.m} 月销售单`" :reserve="monthReserve(group.n)">
            <DataView v-if="channel || monthReads.get(group.key)?.data" :spec="spec" :rows="monthBatches(group.key)" :row-key="rowKey" :row-clickable="() => true" :row-expanded="row => expanded.isOpen(rowKey(row))" compact
              @row-activate="openBatch($event.batch as SalesBatch)">
              <template #cell-customer="{ row }"><RouterLink :to="customerTarget({ name: row.customerKey, customer_name: row.customer })" @click.stop @keydown.stop>{{ row.customer }}</RouterLink></template>
              <template #cell-product="{ row }">
                <LineExpandButton v-if="row.lines.length > 1" trailing :open="expanded.isOpen(rowKey(row))" @toggle="expanded.toggle(rowKey(row))" />
                <UiTag v-if="row.is_return" meaning="notice">{{ row.label }}</UiTag> {{ row.product }}
              </template>
              <template #row-detail="{ row }"><LineDetailTable :lines="row.lines" show-rate @invoice="open('Sales Invoice', $event)" @delivery="open('Delivery Note', $event)" /></template>
              <template #cell-amount="{ row }"><span :class="{ 'desktop-sales-error': row.is_return }">{{ money(row.amount) }}</span></template>
            </DataView>
            <UiButton v-if="!channel && monthReads.get(group.key)?.hasNextPage" :disabled="monthReads.get(group.key)?.loading" @click="monthReads.get(group.key)?.next()">读取这个月更多销售单</UiButton>
            </ReadBlock>
            </div>
          </template>
        </MonthFoldList>
      </ReadBlock>
      <ReadBlock v-if="!channel && route.query.q" :reads="vat || {}" label="发票号搜索">
        <UiButton v-if="vat?.hasNextPage" :disabled="vat.loading" @click="vat.next()">读取更多发票号</UiButton>
      </ReadBlock>
    </section>

    <UiDetailPanel :open="Boolean(summary) || origin.isOpen" :title="origin.isOpen ? '数字来源' : summary ? summaryTitles[summary] : '汇总'" :subtitle="origin.target?.label" @close="closeSummary">
      <template v-if="origin.isOpen">
        <div v-if="summary"><UiButton variant="link" @click="origin.close()">返回{{ summary ? summaryTitles[summary] : '汇总' }}</UiButton></div>
        <NumberOriginStatement :statement="origin.statement" :loading="origin.loading" :error="origin.error" :reload="origin.reload"
          :more="origin.more" :more-loading="origin.moreLoading" :more-error="origin.moreError" />
      </template>
      <div v-else-if="summary" class="desktop-sales-summary">
        <ReadBlock v-if="summary === 'year'" :reads="channel ? channelBaseReads : (stats?.totals || {})" label="全年销售">
          <template v-if="channel ? channelReady : stats?.totals.data">
            <div v-for="row in channel ? channelYearTotals : stats?.totals.data" :key="row.is_return">{{ row.is_return ? '红字退货' : '销售' }} {{ row.n }} 张 · <UiNumberOrigin :value="money(Number(row.total))" @open="openYearSale(Number(Boolean(row.is_return)), Number(row.total))" /></div>
          </template>
        </ReadBlock>
        <template v-else-if="summary === 'month'">
          <template v-if="channel">
            <ReadBlock :reads="channelBaseReads" label="本月销售">
              <template v-if="channelReady">
                <div v-for="row in monthChannelRows" :key="row.is_return">{{ row.is_return ? '红字退货' : '销售' }} {{ row.n }} 张 · <UiNumberOrigin :value="money(Number(row.total))" @open="openMonthSale(row.is_return, Number(row.total))" /></div>
                <div v-if="!monthChannelRows.length">销售 0 张 · {{ money(0) }}</div>
                <div>收款 {{ monthChannelReceipts.length }} 笔 · <UiNumberOrigin :value="money(monthChannelReceiptTotal)" label="本月收款" @open="openMonthReceipts" /></div>
              </template>
            </ReadBlock>
          </template>
          <template v-else>
            <ReadBlock :reads="stats?.monthSales || {}" label="本月销售">
              <div v-for="row in stats?.monthSales.data" :key="row.is_return">{{ row.is_return ? '红字退货' : '销售' }} {{ row.n }} 张 · <UiNumberOrigin :value="money(Number(row.total))" @open="openMonthSale(row.is_return, Number(row.total))" /></div>
            </ReadBlock>
            <ReadBlock :reads="stats?.monthPaid || {}" label="本月收款">
              <div v-if="stats?.monthPaid.data">收款 {{ stats.monthPaid.data[0]?.n || 0 }} 笔 · <UiNumberOrigin :value="money(Number(stats.monthPaid.data[0]?.total || 0))" label="本月收款"
                @open="openMonthReceipts" /></div>
            </ReadBlock>
          </template>
        </template>
        <ReadBlock v-else-if="summary === 'category'" :reads="channel ? [...channelBaseReads, items || {}] : (analytics?.value || {})" label="年度品类销售">
          <p>{{ year }} 年 · {{ category?.label }} · 不含税 · 已冲减红字</p>
          <ul v-if="channel"><li v-for="row in channelCategorySummary.rows" :key="row.entity">
            {{ row.entity_name || row.entity }} · {{ money(Number(row.total)) }}
          </li></ul>
          <ul v-else><li v-for="row in analytics?.value.data?.result?.filter(item => item && itemCodes.has(item.entity))" :key="row.entity">
            {{ row.entity_name || row.entity }} · {{ money(Number(row.total)) }}
          </li></ul>
        </ReadBlock>
        <ReadBlock v-else :reads="[aging || {}, overdue || {}]" label="应收账龄">
          <ul v-if="lateParties.length"><li v-for="row in lateParties" :key="row.party">
            <RouterLink :to="customerTarget({ name: row.party, customer_name: row.party_name || '' })">{{ row.party_name || row.party }}</RouterLink> · {{ money(Number(row.range2)) }}
            <ul><li v-for="entry in agedVouchers.filter(entry => entry.party === row.party)" :key="entry.voucher_no">
              <NativeDocEditPanel view :doctype="entry.voucher_type" :name="entry.voucher_no"
                :label="entry.posting_date + ' · ' + money(Number(entry.range2)) + ' · 看原单'" @saved="reread" />
            </li></ul>
          </li></ul>
          <span v-else-if="aging?.data">无</span>
        </ReadBlock>
      </div>
    </UiDetailPanel>
    <UiDetailPanel :open="Boolean(active || activeBatch)" :title="active ? salesDocLabel[active.doctype] : '同批销售明细'" @close="close">
      <UiButton v-if="trail.length" variant="link" @click="active = trail.pop()">返回上一张</UiButton>
      <LineDetailTable v-if="activeBatch && !active" :lines="activeBatch.items" show-rate @invoice="open('Sales Invoice', $event)" @delivery="open('Delivery Note', $event)" />
      <UiButton v-if="activeBatch && active && !trail.length" variant="link" @click="active = undefined">返回同批销售</UiButton>
      <SalesDocumentDetail v-if="active" :key="rowKey(active)" :doctype="active.doctype" :name="active.name" @open="open" @saved="reread" />
    </UiDetailPanel>
  </div>
</template>
