<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
import { loadMore } from '@/erpnext/write/nativeDocOps'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import ObjectHomeSection from '@/components/ObjectHomeSection.vue'
import CustomerOrderPlans from './CustomerOrderPlans.vue'
import CustomerMonthlyReconciliation from './CustomerMonthlyReconciliation.vue'
import CustomerVatInvoicesPanel from './CustomerVatInvoicesPanel.vue'
import UiNumberOrigin from '@/components/ui/UiNumberOrigin.vue'
import NumberOriginDrawer from '@/components/ui/NumberOriginDrawer.vue'
import { useFinancialNumberOrigin } from '@/erpnext/numberOrigin'
import { deliveryBatches, salesBatches, type SalesBatch } from '@/erpnext/salesBatches'
import UiStatRow from '@/components/ui/UiStatRow.vue'
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter, type LocationQuery } from 'vue-router'
import BusinessSearchField from '@bizhub-shared/components/BusinessSearchField.vue'
import MonthFoldList from '@/components/MonthFoldList.vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiDetailPanel from '@/components/ui/UiDetailPanel.vue'
import UiPageHeader from '@/components/ui/UiPageHeader.vue'
import UiTabs from '@/components/ui/UiTabs.vue'
import UiTag from '@/components/ui/UiTag.vue'
import { groupByMonth } from '@/composables/useMonthFold'
import { customerDebtOf, useAdvancePayments, useCustomerReceivables, useCustomerTotals, useEstimatedInvoices, useOutstandingInvoices } from '@/erpnext/customerDebt'
import { labels, salesMonthlyProfile, useOpenSalesOrders, useCustomerLedger, type LedgerDoctype, type RecordLink } from '@/erpnext/customerSales'
import { buildLedgerChannelIndex, thisYear, useDocument, type ChannelPaymentEntry, type ChannelVatInvoice } from '@/erpnext/documents'
import { company, yearRange, customerTarget, itemSummary, useCustomers, usePastYearSettlements, type CustomerRow, type SalesDocument } from '@/erpnext/sales'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import LineDetailTable from '@/components/LineDetailTable.vue'
import LineExpandButton from '@/components/LineExpandButton.vue'
import { crystalIdOf, isWeightUnit, lineColumns, useExpandedRows } from '@/erpnext/lineDetails'
import { fmtMoney, fmtNumber, sayUom, sumAmount } from '@/utils/salesDisplay'
import CustomerDebtBreakdown from './CustomerDebtBreakdown.vue'
import SalesCustomerDetail from './SalesCustomerDetail.vue'
import SalesCustomerWrite from './SalesCustomerWrite.vue'
import CustomerReturnCases from './CustomerReturnCases.vue'
import { writeReady, type WriteRequest } from '@/erpnext/write/gate'
import '@/erpnext/sales-ledger.css'
import './customerHome.css'

const props = defineProps<{ customer: string; year: number; filters: Partial<LocationQuery>; productTabs?: { key: string; label: string }[] }>()
const standardTabs = [
  { key: 'delivery', label: '发货' }, { key: 'vat', label: '开票' }, { key: 'payment', label: '收款' },
  { key: 'return', label: '退货' }, { key: 'settlement', label: '欠款结算' },
]
const route = useRoute()
const router = useRouter()
const orders = useOpenSalesOrders(() => props.customer)
const monthlyConfigured = computed(() => {
  const profile = salesMonthlyProfile()
  return profile?.customer === props.customer && Object.keys(profile.products || {}).length > 0
})
// 页签顺序各客户一致：发货在前，有计划订单、配了按月对账的再插在发货后面（所有者 12-03）。
const tabs = computed(() => [
  standardTabs[0]!,
  ...(props.productTabs?.length || orders.data?.length ? [{key: 'plans', label: '计划订单'}] : []),
  ...(monthlyConfigured.value ? [{key: 'monthly', label: '月度对账'}] : []), ...standardTabs.slice(1),
])
const product = computed(() => props.productTabs?.find(tab => tab.key === String(props.filters.product).toUpperCase())?.key || 'all')
const vatPanel = ref<InstanceType<typeof CustomerVatInvoicesPanel>>()
const section = computed(() => {
  const key = String(props.filters.section || '')
  if (!props.productTabs?.length && props.filters.returns === '1') return 'return'
  if (key === 'returns') return 'return'
  if (key === 'ledger') return 'delivery'
  if (key === 'invoices') return 'vat'
  if (tabs.value.some(tab => tab.key === key)) return key
  if (props.filters.status) return 'vat'
  if (props.filters.returns === '1') return monthlyConfigured.value ? 'monthly' : 'return'
  // 没指定分段时一律先看发货（所有者 12-03）。
  return 'delivery'
})
const search = computed(() => String(props.filters.q || '').trim())
const searchDraft = ref(search.value)
watch(search, (value) => { searchDraft.value = value })

function switchCustomer(customer: string) {
  const target = customerTarget({ name: customer, customer_name: '' })
  void router.push({ path: target.path, query: { ...target.query, year: props.year } })
}

function filter(key: string, value: string) {
  const query = { ...route.query }
  if (value) query[key] = value
  else delete query[key]
  delete query.open
  if (key === 'section') { delete query.returns; delete query.status }
  void router.replace({ query })
}

const directory = useCustomers('switch')
const customerDoc = useDocument<CustomerRow>('Customer', props.customer)
const deliveries = useCustomerLedger('Delivery Note', props.customer, props.year)
const vats = useCustomerLedger('VAT Invoice', props.customer, props.year)
const payments = useCustomerLedger('Payment Entry', props.customer, props.year)
const invoices = useCustomerLedger('Sales Invoice', props.customer, props.year)
// 进度列算开票、现金结清用这家客户不分年份的税票和收款：别年开的票、别年收的现金也算到对应销售单上。
// 开票、收款两个页签的条数和列表仍只按所选年份（上面两份）。
const allVats = useCustomerLedger('VAT Invoice', props.customer)
const allPayments = useCustomerLedger('Payment Entry', props.customer)
const totals = useCustomerTotals(() => props.customer)
const outstanding = useOutstandingInvoices(() => props.customer)
const estimated = useEstimatedInvoices(() => props.customer)
const advances = useAdvancePayments(() => props.customer)
const receivables = useCustomerReceivables(props.customer)
// 本年回款里冲往年账的部分：照收款单挂接明细挂到的销售单开票日期分（总管 11-28）。
const settled = usePastYearSettlements(props.year, props.customer)
const pastYearPaid = computed(() => settled.byCustomer.value ? settled.byCustomer.value.get(props.customer) || 0 : null)
const balanceReads = [totals, outstanding, advances]
const name = computed(() => customerDoc.doc?.customer_name || props.customer)
const currentYear = thisYear()
const years = computed(() => {
  const available = Array.from({ length: Math.max(2, currentYear - 2025) }, (_, index) => currentYear - index)
  return [...new Set([...available, props.year])].sort((a, b) => b - a)
})
const debt = computed(() => customerDebtOf(totals.data?.result))
const unbilledGrams = computed(() => debt.value?.unbilledRows.filter(row => ['克', 'Gram', 'g'].includes(row.stock_uom || '')
  && (product.value === 'all' || (row.item_name || row.item_code || '').toUpperCase().includes(product.value)))
  .reduce((total, row) => total + Number(row.remaining_qty), 0))
const origin = useFinancialNumberOrigin()
function periodOrigin(receipt: boolean) {
  const filters = { company: company(), docstatus: 1, posting_date: ['between', yearRange(props.year)],
    ...(receipt ? { party: props.customer, party_type: 'Customer', payment_type: 'Receive' } : { customer: props.customer, is_opening: 'No' }) }
  // 口径不写在数字下面（所有者 12-09：数字下面只放数），点开后写在来源卡标题里。
  const label = props.year + (receipt ? ' 年收款' + (pastYearPaid.value ? ` · 其中冲往年账 ${fmtMoney(pastYearPaid.value)}` : '') : ' 年销售 · 含红字贷项')
  void origin.open({kind: 'sum', doctype: receipt ? 'Payment Entry' : 'Sales Invoice', label,
    expected: receipt ? collected.value : sold.value, filters })
}
const batch = ref<SalesBatch>()
const expanded = ref(Boolean(props.filters.t))
const active = ref<RecordLink | null>(null)
const writing = ref<WriteRequest | null>(null)
const detailVersion = ref(0)

function open(record: RecordLink) {
  expanded.value = false
  batch.value = undefined
  writing.value = null
  active.value = {
    doctype: record.doctype,
    name: record.name,
    ...(record.itemName ? { itemName: record.itemName } : {}),
    ...(record.itemIndex != null ? { itemIndex: record.itemIndex } : {}),
  }
}
function readBack() {
  for (const read of [orders, deliveries, vats, payments, invoices, allVats, allPayments, receivables, estimated, settled.report, ...balanceReads]) void read.reload()
  vatPanel.value?.reload()
  detailVersion.value += 1
}

onMounted(() => {
  void customerDoc.reload()
  void directory.reload()
  readBack()
})

watch([section, product], closePanel)
watch(() => props.filters.open, (openParam) => {
  if (typeof openParam !== 'string') return
  const [type, ...parts] = openParam.split(':')
  if (type === 'Delivery Note' || type === 'Sales Invoice' || type === 'Payment Entry' || type === 'VAT Invoice' || type === 'Sales Order' || type === 'ToDo') {
    open({ doctype: type, name: parts.join(':') })
  }
}, { immediate: true })
watch(() => props.filters.t, (value) => { if (value) expanded.value = true })

const yearInvoices = computed(() => (invoices.data || []).filter((row) => row.is_opening !== 'Yes'))
const collected = computed(() => sumAmount((payments.data || []).map((row) => row.paid_amount)))
const sold = computed(() => sumAmount(yearInvoices.value.map((row) => row.grand_total)))
const aging = computed(() => receivables.data?.result.find((row) => row && !Array.isArray(row) && row.party === props.customer))
const ageFields = [
  ['range1', '30 天内'], ['range2', '31–60 天'], ['range3', '61–90 天'],
  ['range4', '91–180 天'], ['range5', '180 天以上'],
] as const
interface Entry extends RecordLink {
  doctype: LedgerDoctype
  row: SalesBatch
  title: string
  amount: number | undefined
  note?: string
  // 归并行是按同批销售单合的，还是按同批发货单合的。
  batchOf?: 'invoice' | 'delivery'
  // 发货段：这批有退回时的提示和对应退回单。
  returnMark?: { label: string; record?: RecordLink } | null
}

function entries(doctype: LedgerDoctype, list: SalesDocument[], title: string) {
  return list.map((row): Entry => ({ doctype, row, name: row.name, title, amount: row.paid_amount ?? row.grand_total }))
}

function sectionReadsOf(key: string) {
  switch (key) {
    case 'vat': return [vats]
    case 'payment': return [payments]
    case 'return': return [deliveries, invoices]
    case 'settlement': return [invoices, vats, allVats, allPayments]
    default: return [deliveries, invoices, allVats, allPayments]
  }
}
const sectionReads = computed(() => sectionReadsOf(section.value))
const panelTitle = computed(() => {
  if (writing.value) return writing.value.kind === 'receipt' ? '补收款' : writing.value.kind === 'serviceInvoice' ? '补销售单'
    : writing.value.kind === 'relink' ? '改挂收款' : '撤挂收款'
  if (batch.value) return batch.value.items.some(line => line.sourceDelivery) ? '同批发货明细' : '同批销售明细'
  if (!active.value) return '单据详情'
  if (returned.value) return active.value.doctype === 'Sales Invoice' ? '红字退货单' : active.value.doctype === 'Delivery Note' ? '退回入库' : labels[active.value.doctype]
  return labels[active.value.doctype]
})
function closePanel() { active.value = null; writing.value = null; batch.value = undefined; expanded.value = false }

function listFor(key: string) {
  let list: Entry[]
  switch (key) {
    case 'vat':
      list = entries('VAT Invoice', vats.data || [], '开票')
      break
    case 'payment':
      list = entries('Payment Entry', payments.data || [], '收款')
      break
    case 'return':
      list = [
        ...entries('Delivery Note', (deliveries.data || []).filter((row) => row.is_return), '退回入库'),
        ...entries('Sales Invoice', (invoices.data || []).filter((row) => row.is_return), '红字退货'),
      ]
      break
    case 'settlement':
      list = entries('Sales Invoice', yearInvoices.value, '销售单').map(entry => ({ ...entry, title: entry.row.is_return ? '红字贷项' : '销售单' }))
      break
    default:
      list = [
        ...entries('Delivery Note', (deliveries.data || []).filter((row) => !row.is_return), '发货'),
        ...entries('Sales Invoice', yearInvoices.value.filter((row) => !row.is_return && row.update_stock && !row.items?.some((item) => item.delivery_note)), '销售单出库'),
      ]
  }
  return list
}
const sectionTabs = computed(() => tabs.value.map((tab) => ({ ...tab,
  count: ['plans', 'monthly', 'settlement'].includes(tab.key) ? null : sectionReadsOf(tab.key).every((read) => read.data)
    ? (tab.key === 'delivery' ? displayEntries(listFor(tab.key), tab.key) : listFor(tab.key)).length : null })))
const rows = computed(() => {
  const list = listFor(section.value)
  const q = search.value.toUpperCase()
  const from = String(route.query.from_date || '')
  const to = String(route.query.to_date || '')
  return list.filter(({ row, title }) => {
    if (product.value !== 'all' && row.items?.length && !row.items.some(line =>
      (line.item_name || line.item_code).toUpperCase().includes(product.value))) return false
    if ((from && row.posting_date < from) || (to && row.posting_date > to)) return false
    return !q || [row.posting_date, title, itemSummary(row.items), row.mode_of_payment, row.invoice_type, row.invoice_status,
      row.lr_no, row.po_no, row.invoice_no, row.bizhub_tax_invoice_no, row.reference_no]
      .some((value) => value?.toUpperCase().includes(q))
  }).sort((left, right) => right.row.posting_date.localeCompare(left.row.posting_date))
})
// 发货段：完整对应同批销售的发货单合在一起；没开销售单的发货单按同日、同客户订单号／运单／原消息合成“同批发货”。
// 按月按总数开票的客户，月结销售单不反映哪批货，发货单一律按同批发货合。保留每一张原单和原段的金额。
function displayEntries(list: Entry[], key = section.value) {
  if (key !== 'delivery' && key !== 'settlement') return list
  const entriesByName = new Map(list.map(entry => [`${entry.doctype}:${entry.name}`, entry]))
  const grouped = new Map<Entry, Entry>()
  const covered = new Set<Entry>()
  const docs = key === 'delivery' ? yearInvoices.value : list.map(entry => entry.row)
  for (const row of salesBatches(docs)) {
    if (!row.members) continue
    const delivered = new Set(row.items.map(line => line.dn_detail))
    const matches = row.members.map(member => key === 'delivery' && member.items[0]?.delivery_note
      ? entriesByName.get(`Delivery Note:${member.items[0].delivery_note}`) : entriesByName.get(`Sales Invoice:${member.name}`))
    if (!matches.every((source): source is Entry => Boolean(source && source.row.posting_date === row.posting_date
      && (source.doctype !== 'Delivery Note' || source.row.items.every(line => delivered.has(line.name)))))) continue
    const sources = [...new Set(matches)]
    const first = sources[0]!
    grouped.set(first, { ...first, row, title: '同批销售', batchOf: 'invoice', amount: sumAmount(sources.map(entry => entry.amount)) })
    for (const entry of sources) covered.add(entry)
  }
  if (key === 'delivery') {
    const pending = list.filter(entry => entry.doctype === 'Delivery Note' && !entry.row.is_return && !covered.has(entry))
    for (const row of deliveryBatches(pending.map(entry => entry.row))) {
      if (!row.members) continue
      const sources = row.members.map(member => entriesByName.get(`Delivery Note:${member.name}`)!)
      const first = sources[0]!
      grouped.set(first, { ...first, row, title: '同批发货', batchOf: 'delivery', amount: sumAmount(sources.map(entry => entry.amount)) })
      for (const entry of sources) covered.add(entry)
    }
  }
  return list.flatMap(entry => grouped.get(entry) || (covered.has(entry) ? [] : [entry]))
}
// 这批货是客户哪个订单号（合并行去重列全）。
function orderNos(entry: Entry) {
  return [...new Set((entry.row.members || [entry.row]).map(doc => doc.po_no?.trim()).filter(Boolean))].join('、')
}
const showOrderNo = computed(() => section.value === 'delivery' && rows.value.some(entry => orderNos(entry)))
// 实物只认更新库存的单据。普通红字销售单只冲减应收。
// 所读年份里没有退回单、但原单已记退货比例的，只写“有退货”。
const returnDocs = computed(() => [
  ...(deliveries.data || []).filter(row => row.is_return).map(row => ({ doctype: 'Delivery Note' as const, row })),
  ...(invoices.data || []).filter(row => row.is_return && Number(row.update_stock) === 1).map(row => ({ doctype: 'Sales Invoice' as const, row })),
])
const returnDeliveryNames = computed(() => new Set((deliveries.data || []).filter(row => row.is_return).map(row => row.name)))
const returnDeliveryLines = computed(() => new Set((deliveries.data || []).filter(row => row.is_return).flatMap(row => row.items.map(line => line.name))))
const invoiceItems = computed(() => new Map(yearInvoices.value.filter(row => !row.is_return).flatMap(row => row.items.map(line => [line.name, line] as const))))
function returnMark(entry: Entry) {
  if (entry.row.is_return || (entry.doctype !== 'Delivery Note' && entry.doctype !== 'Sales Invoice')) return null
  const docs = entry.row.members || [entry.row]
  const names = new Set([...docs.map(doc => doc.name), ...entry.row.items.flatMap(line => [line.delivery_note, line.sourceDelivery])].filter(Boolean))
  const details = new Set(entry.row.items.flatMap(line => [line.name, line.dn_detail]).filter(Boolean))
  let grams = 0, pieces = 0, other = 0, otherUom = ''
  const hits: RecordLink[] = []
  for (const { doctype, row } of returnDocs.value) {
    const lines = row.items.filter(line => {
      // 发货凭证已经承接出入库的销售单行，只在对应发货凭证上计实物。
      if (doctype === 'Sales Invoice' && line.delivery_note && returnDeliveryNames.value.has(line.delivery_note)) return false
      if (doctype === 'Sales Invoice' && line.dn_detail && returnDeliveryLines.value.has(line.dn_detail)) return false
      if (line.dn_detail) return details.has(line.dn_detail)
      if (line.sales_invoice_item) {
        const original = invoiceItems.value.get(line.sales_invoice_item)
        return details.has(line.sales_invoice_item) || Boolean(original?.dn_detail && details.has(original.dn_detail))
      }
      if (line.delivery_note) return names.has(line.delivery_note)
      return Boolean(row.return_against && names.has(row.return_against))
    })
    if (!lines?.length) continue
    hits.push({ doctype, name: row.name })
    for (const line of lines) {
      if (isWeightUnit(line.stock_uom || line.uom)) {
        grams += Math.abs(Number(line.stock_qty ?? line.qty) || 0)
        if (crystalIdOf(line.batch_no)) pieces += 1
      } else { other += Math.abs(Number(line.qty) || 0); otherUom = sayUom(line.uom) }
    }
  }
  if (!hits.length && !docs.some(doc => Number(doc.per_returned) > 0)) return null
  const amount = grams ? `${pieces ? `${pieces} 块 ` : ''}${fmtNumber(grams, 1)} 克` : other ? `${fmtNumber(other, 3)} ${otherUom}` : ''
  return { label: amount ? `有退货 · 退 ${amount}` : '有退货', record: hits[0] }
}
function openEntry(entry: Entry) {
  if (entry.row.members) { closePanel(); batch.value = entry.row }
  else open(entry)
}
const groups = computed(() => groupByMonth(rows.value, (entry) => entry.row.posting_date).map(group => ({ ...group,
  entries: displayEntries(group.rows).map(entry => ({ ...(section.value === 'delivery' ? { ...entry, returnMark: returnMark(entry) } : entry),
    cols: (entry.row.items?.length || 0) > 1 ? lineColumns(entry.row.items) : null })) })))
// 多行的单子也按列写：规格、数量合计、单价（或价格区间）各一格，点数量后面的“›”在下面逐块列，照旧带单价（共用 erpnext/lineDetails，所有者 12-14）。
const lineRows = useExpandedRows()
const returned = computed(() => active.value && rows.value.some((entry) => entry.name === active.value?.name
  && entry.doctype === active.value?.doctype && Boolean(entry.row.is_return)))

// 发货、欠款结算的进度：不写“已记销售单”，直接写配对销售单收没收清、开没开票（所有者 12-14 拍板选 A）。
// 现金、有效税票的判定和销售台账三档筛选共用 erpnext/documents 的同一套（buildLedgerChannelIndex）。
type Badge = { label: string; meaning: 'error' | 'done' | 'plan' | 'notice' }
const channelIndex = computed(() => allVats.data && allPayments.data ? buildLedgerChannelIndex({
  invoiceDoctype: 'Sales Invoice', paymentDirection: 'Receive', journalSettledInvoiceNames: [],
  payments: allPayments.data as ChannelPaymentEntry[], vats: allVats.data as ChannelVatInvoice[],
}) : null)
// 发货单配销售单：销售单行上的发货单号、发货单行号，以及发货单行反挂的销售单（0 元赠样常见），三条都认、去重。
const yearSales = computed(() => yearInvoices.value.filter(row => !row.is_return))
const invoicesByDelivery = computed(() => {
  const map = new Map<string, Set<SalesDocument>>()
  const add = (key: string, doc: SalesDocument) => map.set(key, (map.get(key) || new Set()).add(doc))
  for (const doc of yearSales.value) {
    add(`invoice:${doc.name}`, doc)
    for (const line of doc.items || []) {
      if (line.delivery_note) add(`delivery:${line.delivery_note}`, doc)
      if (line.dn_detail) add(`line:${line.dn_detail}`, doc)
    }
  }
  return map
})
function linkedInvoices(entry: Entry) {
  const docs = entry.row.members || [entry.row]
  if (entry.doctype === 'Sales Invoice' || entry.batchOf === 'invoice') return docs.filter(doc => !doc.is_return && doc.is_opening !== 'Yes')
  const found = new Set<SalesDocument>()
  for (const doc of docs) {
    const keys = [`delivery:${doc.name}`, ...(doc.items || []).flatMap(line => [`line:${line.name}`,
      ...(line.against_sales_invoice ? [`invoice:${line.against_sales_invoice}`] : [])])]
    for (const key of keys) for (const invoice of invoicesByDelivery.value.get(key) || []) found.add(invoice)
  }
  return [...found]
}
// 开票只在要逐张开票的销售单上写：按月按总数开票的客户、0 元赠样、标了不开票、没开票的纯现金结清都不写。
// 红字贷项（退货、扣重）连同它冲的原单一起算净额；有效税票净分摊差 10 元以内算开齐（所有者 10 元尾差口径）。
function vatBadge(linked: SalesDocument[], total: number): Badge | null {
  const index = channelIndex.value
  if (!index || monthlyConfigured.value || total <= 0.005) return null
  const taxable = linked.filter(doc => Number(doc.bizhub_no_vat_invoice || 0) !== 1)
  if (!taxable.length) return null
  const names = new Set(taxable.map(doc => doc.name))
  const group = [...taxable, ...(invoices.data || []).filter(doc => doc.is_return && doc.return_against && names.has(doc.return_against))]
  const net = sumAmount(group.map(doc => index.vatNetByInvoice.get(doc.name) || 0))
  const due = sumAmount(group.map(doc => doc.grand_total))
  if (due <= 0.005) return null
  if (net <= 0.005 && taxable.every(doc => Number(doc.outstanding_amount || 0) <= 0.005)
    && taxable.some(doc => index.cashPaidInvoices.has(doc.name)) && !taxable.some(doc => index.bankPaidInvoices.has(doc.name))) return null
  if (net >= due - 10) return { label: '已开票', meaning: 'done' }
  return net > 0.005 ? { label: '部分开票', meaning: 'notice' } : { label: '未开票', meaning: 'notice' }
}
function badges(entry: Entry): Badge[] {
  if (entry.row.is_return || (section.value !== 'delivery' && section.value !== 'settlement')) return [{ label: state(entry), meaning: stateMeaning(entry) }]
  const linked = linkedInvoices(entry)
  if (!linked.length) {
    if (Number(entry.amount || 0) <= 0.005) return [{ label: '赠样', meaning: 'done' }]
    return [{ label: state(entry), meaning: stateMeaning(entry) }]
  }
  const total = sumAmount(linked.map(doc => doc.grand_total))
  const open = sumAmount(linked.map(doc => doc.outstanding_amount))
  const paid: Badge = total <= 0.005 ? { label: '赠样', meaning: 'done' }
    : open <= 0.005 ? { label: '已收清', meaning: 'done' } : { label: `未收 ${fmtMoney(open)}`, meaning: 'notice' }
  const vat = vatBadge(linked, total)
  return vat ? [paid, vat] : [paid]
}
function stateMeaning(entry: Entry): 'error' | 'done' | 'plan' | 'notice' {
  if (entry.row.is_return) return 'error'
  const text = state(entry) || ''
  return /^已/.test(text) ? 'done' : /^预收/.test(text) ? 'plan' : 'notice'
}
function state(entry: Entry) {
  const { doctype, row } = entry
  if (doctype === 'VAT Invoice') return row.invoice_status || '已归档'
  if (doctype === 'Payment Entry') {
    // 还剩多少预收按台账算（见 useAdvancePayments）；台账还没读回来时先按收款单的未分配金额。
    const open = advances.data ? advances.data.find((advance) => advance.name === entry.name)?.unallocated_amount ?? 0 : Number(row.unallocated_amount)
    return open ? `预收 ${fmtMoney(open)}` : '已核销'
  }
  if (row.is_return) return doctype === 'Delivery Note' ? '已回库' : '已冲减'
  if (doctype === 'Delivery Note' && entry.batchOf !== 'invoice') {
    const billed = (row.members || [row]).map(doc => Number(doc.per_billed) || 0)
    return billed.every(value => value >= 100) ? '已记销售单' : billed.some(value => value > 0) ? '部分记销售单' : '未记销售单'
  }
  return Number(row.outstanding_amount) ? `未收 ${fmtMoney(row.outstanding_amount)}` : '已收清'
}
</script>

<template>
  <div class="sales-customer-home desktop-sales-page">
    <UiPageHeader :title="name" refresh @refresh="customerDoc.reload(); readBack()">
      <template #actions>
        <select aria-label="年份" :value="year" @change="filter('year', ($event.target as HTMLSelectElement).value)">
          <option v-for="candidate in years" :key="candidate" :value="candidate">{{ candidate }} 年</option>
        </select>
        <select v-if="directory.data?.length" aria-label="切换客户" :value="customer"
          @change="switchCustomer(($event.target as HTMLSelectElement).value)">
          <option v-if="!directory.data.some((row) => row.name === customer)" :value="customer">{{ name }}</option>
          <option v-for="row in directory.data" :key="row.name" :value="row.name">{{ row.customer_name || row.name }}</option>
        </select>
        <select v-if="productTabs?.length" aria-label="品类" :value="product" @change="filter('product', ($event.target as HTMLSelectElement).value)">
          <option v-for="tab in productTabs" :key="tab.key" :value="tab.key">{{ tab.label }}</option>
        </select>
        <NativeDocEditPanel doctype="Customer" :name="customer" label="改客户资料" @saved="customerDoc.reload(); directory.reload(); readBack()" />
        <UiButton :disabled="!writeReady" @click="writing = { kind: 'serviceInvoice' }">补销售单</UiButton>
        <UiButton :disabled="!writeReady" variant="primary" @click="writing = { kind: 'receipt' }">记收款</UiButton>
      </template>
    </UiPageHeader>
    <ReadBlock v-if="directory.error" :reads="directory" label="客户名单" />
    <ReadBlock v-if="customerDoc.error" :reads="customerDoc" label="客户资料" />

    <UiStatRow>
      <div class="ui-stat is-notice">
        <span>总欠款</span>
        <b><UiNumberOrigin :value="debt ? fmtMoney(debt.total) : null" label="总欠款" @open="expanded = true" /></b>
      </div>
      <div class="ui-stat">
        <span>未开税票</span><b><UiNumberOrigin :value="debt ? fmtMoney(debt.unbilledEstimate) : null" label="未开税票" @open="expanded = true" /></b>
        <small v-if="unbilledGrams">{{ fmtNumber(unbilledGrams, 1) }} 克</small>
      </div>
      <div class="ui-stat">
        <span>{{ year }} 年销售</span><b><UiNumberOrigin :value="invoices.data && !invoices.hasNextPage ? fmtMoney(sold) : null" @open="periodOrigin(false)" /></b>
        <small v-if="invoices.data && !invoices.hasNextPage">{{ yearInvoices.length }} 笔</small>
      </div>
      <div class="ui-stat">
        <span>{{ year }} 年收款</span><b><UiNumberOrigin :value="payments.data && !payments.hasNextPage ? fmtMoney(collected) : null" @open="periodOrigin(true)" /></b>
        <small v-if="payments.data && !payments.hasNextPage">{{ payments.data.length }} 笔到账</small>
      </div>
    </UiStatRow>
    <ReadBlock :reads="[settled.report]" label="冲往年账" />
    <UiDetailPanel :open="expanded" title="欠款构成" :subtitle="name" @close="expanded = false">
    <ReadBlock :reads="balanceReads" label="欠款构成">
      <section v-if="debt && expanded" class="sales-customer-panel" aria-label="欠款构成">
        <CustomerDebtBreakdown :customer="customer" :customer-name="name" :debt="debt" :invoices="outstanding.data || []" :estimated-invoices="estimated" :advances="advances.data || []" :sales-documents="!monthlyConfigured"
          @open-invoice="(name) => open({ doctype: 'Sales Invoice', name })" @open-payment="(name) => open({ doctype: 'Payment Entry', name })" />
      </section>
    </ReadBlock>
    </UiDetailPanel>
    <NumberOriginDrawer :origin="origin" @close="origin.close()" />
    <UiTabs :tabs="sectionTabs" :model-value="section" aria-label="客户详情分段" @update:model-value="filter('section', $event)" />
    <ObjectHomeSection v-if="section === 'settlement'" title="欠款账龄（按开单日）" aria-label="欠款账龄">
      <template #actions>
        <UiButton v-if="debt" variant="link" @click="expanded = true">查看欠款构成</UiButton>
      </template>
      <ReadBlock :reads="receivables" label="欠款账龄">
        <dl v-if="aging" class="sales-customer-facts">
          <template v-for="[field, label] in ageFields" :key="field"><dt>{{ label }}</dt><dd>{{ fmtMoney(aging[field] ?? 0) }}</dd></template>
        </dl>
        <p v-else-if="receivables.data">当前没有欠款账龄记录。</p>
      </ReadBlock>
    </ObjectHomeSection>

    <UiDetailPanel :open="Boolean(writing || active || batch)" :title="panelTitle" :subtitle="name" @close="closePanel">
      <SalesCustomerWrite v-if="writing" :key="JSON.stringify(writing)" :request="writing" :customer="customer" :customer-name="name"
        @close="writing = null" @saved="readBack" />
      <LineDetailTable v-else-if="batch" :lines="batch.items" show-rate @invoice="open({doctype: 'Sales Invoice', name: $event})" @delivery="open({doctype: 'Delivery Note', name: $event})" />
      <SalesCustomerDetail @saved="readBack" v-else-if="active" :key="`${active.doctype}:${active.name}:${active.itemName ?? active.itemIndex ?? ''}:${detailVersion}`" :record="active" :customer="customer"
        :returned="Boolean(returned)" @close="active = null" @open="open" @write="writing = $event" />
    </UiDetailPanel>

    <ReadBlock v-if="orders.error" :reads="orders" label="计划订单" />
    <CustomerOrderPlans v-if="section === 'plans'" :orders="orders" :year="year" :product="product" :q="search" @open="open" />
    <template v-else-if="section === 'monthly'">
      <CustomerMonthlyReconciliation :customer="customer" :product="product" :year="year" :configured="monthlyConfigured" @open="open" />
      <CustomerReturnCases :names="[customer, name]" @open="open({doctype: 'ToDo', name: $event})" />
    </template>
    <CustomerVatInvoicesPanel v-else-if="section === 'vat' && productTabs?.length" ref="vatPanel" :customer="customer" :year="route.query.year ? year : undefined" :product="product"
      :unbilled="debt?.unbilledRows || []" :totals="totals" @open="open" />
    <section v-else class="sales-customer-panel" :aria-label="tabs.find((tab) => tab.key === section)?.label">
      <div class="sales-customer-toolbar">
        <BusinessSearchField v-model="searchDraft" placeholder="搜日期、货品、业务或对方单号" @submit="filter('q', searchDraft)" />
        <label>从 <UiDateField :model-value="String(route.query.from_date || '')" @change="filter('from_date', ($event.target as HTMLInputElement).value)" compact /></label>
        <label>到 <UiDateField :model-value="String(route.query.to_date || '')" @change="filter('to_date', ($event.target as HTMLInputElement).value)" compact /></label>
        <UiButton v-if="route.query.from_date || route.query.to_date"
          @click="router.replace({ query: { ...route.query, from_date: undefined, to_date: undefined } })">清除日期</UiButton>
        <UiButton v-if="section === 'return'" to="/messages/attention?q=退货">退货审核</UiButton>
      </div>
      <ReadBlock :reads="sectionReads" :label="tabs.find((tab) => tab.key === section)?.label">
        <UiButton v-if="sectionReads.some(read => read.hasNextPage)" @click="loadMore(sectionReads)">加载更多记录</UiButton>
        <MonthFoldList :groups="groups" :reference-year="year" :reset-key="section" :expand-all="Boolean(search || route.query.from_date || route.query.to_date)" empty-text="没有符合条件的记录">
          <template #summary="{ group }">
            <template v-if="section === 'return'">
              退回入库 {{ group.rows.filter((entry) => entry.doctype === 'Delivery Note').length }} 笔
              · 红字销售单冲减 {{ fmtMoney(sumAmount(group.rows.filter((entry) => entry.doctype === 'Sales Invoice').map((entry) => entry.amount))) }}
            </template>
            <template v-else-if="section === 'delivery'">{{ group.entries.length }} 批 · {{ fmtMoney(sumAmount(group.rows.map((entry) => entry.amount))) }}</template>
            <template v-else>{{ group.rows.length }} 笔 · {{ fmtMoney(sumAmount(group.rows.map((entry) => entry.amount))) }}</template>
          </template>
          <template #month="{ group }">
            <div class="sales-customer-scroll">
              <table class="sales-customer-table">
                <colgroup><col style="width: 92px"><col style="width: 72px"><col v-if="showOrderNo"><template v-if="section !== 'vat' && section !== 'payment'"><col><col style="width: 140px"><col style="width: 96px"></template><col><col style="width: 112px"></colgroup>
                <thead><tr><th>日期</th><th>业务</th><th v-if="showOrderNo">客户订单号</th><th v-if="section !== 'vat' && section !== 'payment'">货品／规格</th>
                  <th v-if="section !== 'vat' && section !== 'payment'">数量</th><th v-if="section !== 'vat' && section !== 'payment'">单价</th>
                  <th>进度</th><th class="num">金额（元）</th></tr></thead>
                <tbody>
                  <template v-for="entry in group.entries" :key="`${entry.doctype}:${entry.name}`">
                  <tr class="is-clickable"
                    :class="{ 'is-selected': active?.doctype === entry.doctype && active?.name === entry.name }" tabindex="0"
                    @click="openEntry(entry)" @keydown.enter.self="openEntry(entry)">
                    <td>{{ entry.row.posting_date }}<small v-if="entry.note">{{ entry.note }}</small></td>
                    <td><b>{{ entry.row.is_return && entry.doctype === 'VAT Invoice' ? '开红字票' : entry.title }}</b>
                      <small>{{ entry.row.mode_of_payment || entry.row.invoice_type }}</small></td>
                    <td v-if="showOrderNo" class="customer-order-no">{{ orderNos(entry) || '—' }}</td>
                    <template v-if="section !== 'vat' && section !== 'payment'">
                      <template v-if="entry.cols">
                        <td>{{ entry.cols.spec }}</td>
                        <td class="customer-line-qty"><LineExpandButton trailing :open="lineRows.isOpen(`${entry.doctype}:${entry.name}`)" @toggle="lineRows.toggle(`${entry.doctype}:${entry.name}`)" />{{ entry.cols.quantity }}</td>
                        <td class="customer-line-rate">{{ entry.cols.rate }}</td>
                      </template>
                      <template v-else>
                        <td><div v-for="line in entry.row.items" :key="line.name">{{ line.item_name }}</div></td>
                        <td><div v-for="line in entry.row.items" :key="line.name">{{ fmtNumber(line.qty, 3) }} {{ line.uom }}</div></td>
                        <td><div v-for="line in entry.row.items" :key="line.name">{{ fmtMoney(line.rate) }}</div></td>
                      </template>
                    </template>
                    <td><span class="customer-progress">
                      <template v-for="(badge, index) in badges(entry)" :key="badge.label"><span v-if="index" class="customer-progress-sep" aria-hidden="true">·</span><UiTag :meaning="badge.meaning" quiet>{{ badge.label }}</UiTag></template>
                      <template v-if="entry.returnMark">
                        <UiButton v-if="entry.returnMark.record" variant="link" class="customer-return-mark" title="查看退回单" @click.stop="open(entry.returnMark.record)"><UiTag meaning="error">{{ entry.returnMark.label }}</UiTag></UiButton>
                        <UiTag v-else meaning="error" class="customer-return-mark">{{ entry.returnMark.label }}</UiTag>
                      </template>
                      </span></td>
                    <td class="num" :class="{ 'desktop-sales-error': entry.row.is_return }">{{ fmtMoney(entry.amount) }}</td>
                  </tr>
                  <tr v-if="section !== 'vat' && section !== 'payment' && (entry.row.items?.length || 0) > 1 && lineRows.isOpen(`${entry.doctype}:${entry.name}`)" class="sales-customer-lines">
                    <td :colspan="showOrderNo ? 8 : 7"><LineDetailTable :lines="entry.row.items || []" show-rate @invoice="open({doctype: 'Sales Invoice', name: $event})" @delivery="open({doctype: 'Delivery Note', name: $event})"  /></td>
                  </tr>
                  </template>
                </tbody>
              </table>
            </div>
          </template>
        </MonthFoldList>
      </ReadBlock>
      <CustomerReturnCases v-if="section === 'return'" :key="customer" :names="[customer, customerDoc.doc?.customer_name || '']"
        @open="open({ doctype: 'ToDo', name: $event })" />
    </section>
  </div>
</template>
