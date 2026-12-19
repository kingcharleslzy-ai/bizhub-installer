import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useCall, useDoc, useList, type UseListOptions, type UseListResponse } from 'frappe-ui'
import { fmtAmount, fmtNumber, sayUom } from '@/utils/salesDisplay'
import { siteToday, useDesktopList, useDesktopViewList, useReport, useViewList, viewListCall, viewSourceCall } from './documents'
import { erpnextBoot, ensureErpnextSession } from './session'

export type PurchaseDocType = 'Purchase Invoice' | 'Purchase Order'
export type LedgerDocType = PurchaseDocType | 'Payment Entry' | 'VAT Invoice'

export interface PurchaseItem {
  name: string
  item_name: string
  item_group?: string
  qty: number
  uom: string
  rate: number
  amount: number
  purchase_order?: string
  purchase_receipt?: string
  // 车间：采购应付单明细的原生成本中心（第 47 轮起照老采购的车间写）。
  cost_center?: string | null
  description?: string
}

interface LedgerHead {
  name: string
  company: string
  posting_date: string
  remarks?: string
  payer_entity?: string
}

export interface PurchaseRow extends LedgerHead {
  transaction_date?: string
  schedule_date?: string
  bill_date?: string
  bill_no?: string
  supplier: string
  supplier_name: string
  grand_total: number
  outstanding_amount: number
  per_received: number
  is_return?: number
  return_against?: string | null
  status?: string
  // 开票预期：unknown 不确定、expected 会开票、not_available 开不了（另写原因）。
  bizhub_invoice_expectation?: string | null
  bizhub_invoice_expectation_reason?: string | null
  items: PurchaseItem[]
}

export interface Allocation {
  reference_name: string
  reference_doctype: string
  allocated_amount: number
}

export interface PaymentRow extends LedgerHead {
  payment_type?: string
  party: string
  party_name: string
  paid_amount: number
  unallocated_amount: number
  mode_of_payment?: string
  paid_from_account_type?: string | null
  reference_no?: string
  references: Allocation[]
}

export interface VatInvoiceRow extends LedgerHead {
  invoice_no: string
  party: string | null
  party_name: string
  party_tax_id?: string
  invoice_status?: string
  invoice_type?: string
  is_return?: number
  grand_total: number
  net_total: number
  tax_amount: number
  allocated_total: number
  allocated_before_cutover?: number
  unallocated_amount: number
  allocations: Allocation[]
  bizhub_business_classification?: string
  face_lines?: VatFaceLine[]
}

// 税票逐品种票面明细：货品和票面品名（发票页按商品搜）。
export interface VatFaceLine {
  item_code?: string | null
  printed_item_name?: string | null
  weight_g?: number | null
  receipt_no?: string | null
  rt_line?: string | null
}

export interface Supplier {
  name: string
  supplier_name: string
  supplier_group?: string
  country?: string
  payment_terms?: string
  tax_id?: string
}
interface ReceiptRow { name: string; posting_date: string; remarks?: string }
interface ItemGroup { name: string; parent_item_group?: string }

export const allocationFields = ['reference_doctype', 'reference_name', 'allocated_amount']
const ledgerAllocationFields = [allocationFields[1], allocationFields[0], allocationFields[2]]
const itemFields = ['name', 'item_name', 'item_group', 'qty', 'uom', 'rate', 'amount', 'cost_center']
const purchaseHead = ['name', 'supplier', 'supplier_name', 'company', 'per_received', 'status',
  'grand_total']
export const purchaseFields = [
  ...purchaseHead, 'posting_date', 'bill_no', 'bill_date', 'remarks', 'is_return', 'return_against', 'payer_entity', 'outstanding_amount',
  'bizhub_invoice_expectation', 'bizhub_invoice_expectation_reason',
  { items: itemFields },
]
const paymentFields = [
  'name', 'company', 'posting_date', 'payment_type', 'party', 'party_name', 'paid_amount', 'unallocated_amount',
  'remarks', 'mode_of_payment', 'paid_from_account_type', 'reference_no', { references: ledgerAllocationFields },
]
const vatFields = [
  'name', 'company', 'posting_date', 'invoice_no', 'payer_entity', 'party', 'party_name', 'party_tax_id',
  'invoice_status', 'invoice_type', 'is_return', 'grand_total', 'net_total', 'tax_amount',
  'allocated_total', 'unallocated_amount', 'bizhub_business_classification', { allocations: ledgerAllocationFields },
  { face_lines: ['printed_item_name'] },
]

export function useLedgerDoc<T>(doctype: LedgerDocType, name: string) {
  const doc = useDoc<T>({ doctype, name, immediate: false })
  onMounted(async () => {
    if (await ensureErpnextSession() === 'ready') await doc.reload()
  })
  return doc
}

// 页面取数合同（#4271）：采购流水、取得发票的单据、栏位、筛选只写在视图目录（procurement.overview、
// procurement.invoices 的来源）里，这里按登记读；总管用 read_view_data 照同一份登记取到同一个数。
const LEDGER = 'procurement.overview'
const INVOICES = 'procurement.invoices'

export function usePurchases(year: number, supplier: string, type: PurchaseDocType) {
  return useDesktopViewList<PurchaseRow>(LEDGER, type === 'Purchase Order' ? 'unbilled_orders' : 'invoices', { year, supplier },
    ['desktop-purchases', erpnextBoot.value?.default_company, type, year, supplier])
}

export interface LedgerTotals { n: number; total: number; outstanding?: number; unallocated?: number }

// 页头年度合计：在 ERPNext 服务端数和求和，不拿整年单据到页面里加（和下面按年读的流水同一组筛选）。
export function useProcurementTotals(year: number, supplier: string, part: 'purchases' | 'payments' | 'vat') {
  const key = [erpnextBoot.value?.default_company, year, supplier]
  const params = { year, supplier }
  if (part === 'payments') return [useDesktopViewList<LedgerTotals>(LEDGER, 'payment_totals', params,
    ['desktop-supplier-payment-year-totals', ...key])]
  if (part === 'vat') return [
    useDesktopViewList<LedgerTotals>(INVOICES, 'vat_totals', { year }, ['desktop-received-vat-year-totals', year]),
    useDesktopViewList<LedgerTotals>(INVOICES, 'vat_open_totals', { year }, ['desktop-received-vat-year-open', year]),
  ]
  return [
    useDesktopViewList<LedgerTotals>(LEDGER, 'invoice_totals', params, ['desktop-purchase-year-totals', ...key]),
    useDesktopViewList<LedgerTotals>(LEDGER, 'unbilled_order_totals', params, ['desktop-purchase-order-year-totals', ...key]),
  ]
}

// 采购流水上方的汇总条（所有者 11-30 批的台账改版）：本月采购（笔数、金额）、未付合计。
// 都在 ERPNext 服务端数和求和；未付不分年份，是现在所有还欠着的应付。
export function useProcurementStrip(year: number, supplier: string) {
  const today = siteToday()
  const end = year === Number(today.slice(0, 4)) ? today : `${year}-12-31`
  const key = [erpnextBoot.value?.default_company, supplier]
  const period = { supplier, from_date: `${end.slice(0, 7)}-01`, to_date: end }
  const month = useDesktopViewList<LedgerTotals>(LEDGER, 'period_totals', period, ['desktop-purchase-month-totals', ...key, end])
  const unpaid = useDesktopViewList<LedgerTotals>(LEDGER, 'unpaid_totals', { supplier }, ['desktop-purchase-unpaid-totals', ...key])
  return {
    month, unpaid, end,
    yearFilters: viewListCall(LEDGER, 'invoices', { year, supplier }).filters,
    monthFilters: viewListCall(LEDGER, 'period_totals', period).filters,
    unpaidFilters: viewListCall(LEDGER, 'unpaid_totals', { supplier }).filters,
  }
}

// 公司默认成本中心：采购没写车间时 ERPNext 落在这里，页面当“未标车间”。
export function useCompanyCostCenter() {
  return useDesktopList<{ name: string; cost_center: string | null }>({
    doctype: 'Company',
    fields: ['name', 'cost_center'],
    filters: { name: erpnextBoot.value?.default_company || '' },
    limit: 1,
    cacheKey: ['desktop-company-cost-center', erpnextBoot.value?.default_company],
  })
}

export function useItemGroups() {
  return useDesktopList<ItemGroup>({
    doctype: 'Item Group',
    fields: ['name', 'parent_item_group'],
    limit: 1000,
    cacheKey: 'desktop-purchase-item-groups',
  })
}

export function useSupplierPayments(year: number, supplier: string) {
  return useDesktopViewList<PaymentRow>(LEDGER, 'payments', { year, supplier },
    ['desktop-supplier-payments', erpnextBoot.value?.default_company, year, supplier])
}

// 进项发票挂到哪些应付单（不分年份），页面用来标哪笔采购还没收到发票。
export function useReceivedVat(supplier = '') {
  return useDesktopViewList<VatInvoiceRow>(LEDGER, 'vat_links', { supplier },
    ['desktop-received-vat', erpnextBoot.value?.default_company, supplier])
}

type PartyListPage = Pick<UseListResponse<unknown>, 'isFinished' | 'loading' | 'error' | 'hasNextPage' | 'next'>

export function readAllPartyPages(list: PartyListPage) {
  watch(() => list.isFinished && !list.loading && !list.error && list.hasNextPage, more => { if (more) list.next() }, { immediate: true })
}

function completeRead<T>(list: UseListResponse<T>) {
  const pages = list as typeof list & { hasPreviousPage: boolean; previous(): void }
  readAllPartyPages(pages)
  return reactive({
    data: computed(() => pages.isFinished && !pages.hasNextPage && !pages.error ? pages.data : null),
    loading: computed(() => pages.loading || (!pages.error && pages.hasNextPage)),
    error: computed(() => pages.error),
    reload: () => {
      if (!pages.hasPreviousPage) return pages.reload()
      while (pages.hasPreviousPage) pages.previous()
    },
  })
}

export function supplierPaymentFilters(year: number, supplier: string) {
  return viewListCall(LEDGER, 'payments', { year, supplier }).filters
}

export function useInputVatChannelLinks() {
  const company = erpnextBoot.value?.default_company || ''
  return completeRead(useViewList<VatInvoiceRow>(LEDGER, 'channel_vats', () => ({}),
    { cacheKey: ['desktop-purchase-channel-vats', company] }))
}

export function usePurchaseChannelLinks(supplier: string) {
  const company = erpnextBoot.value?.default_company || ''
  const payments = completeRead(useViewList<PaymentRow>(LEDGER, 'channel_payments', () => ({}),
    { cacheKey: ['desktop-purchase-channel-payments', company] }))
  const journalEntries = completeRead(useViewList<{ name: string; against_voucher_no: string }>(LEDGER, 'channel_journal_links',
    () => ({}), { cacheKey: ['desktop-purchase-channel-je', company] }))
  const unpaid = completeRead(useViewList<PurchaseRow>(LEDGER, 'channel_unpaid', () => ({ supplier }),
    { cacheKey: ['desktop-purchase-channel-unpaid', company, supplier] }))
  const allVats = supplier ? useInputVatChannelLinks() : null
  return {
    payments,
    journalEntries,
    unpaid,
    allVats,
  }
}

// 同一公司、同一站点日期下按往来方分组。旧付款或进项票还有未分配余额时也保留供应商。
// 页面取数合同（#4271 销售批下半）：客户名单、供应商名单的“近两年最近一笔”和“没挂完的金额”按各自页面登记的来源读
// （sales.customers、procurement.supplier），总管照同一份取数；“最近一笔”取几条来源里最晚的那天，属简单组合。
const PARTY_ACTIVITY = {
  Customer: { view: 'sales.customers', sources: ['recent_sales', 'recent_deliveries', 'recent_receipts'] },
  Supplier: { view: 'procurement.supplier', sources: ['recent_purchases', 'recent_receipts', 'party_payments', 'party_vats'] },
} as const

/** 登记的单据列表来源换成 useList 的参数（不含“任一条件成立”，名单这几条用不到）。 */
export function viewListOptions(viewId: string, sourceId: string, params: Record<string, unknown> = {}) {
  const { doctype, fields, filters, orderBy, groupBy, limit } = viewListCall(viewId, sourceId, params)
  return { doctype, fields, filters, limit, ...(orderBy ? { orderBy } : {}), ...(groupBy ? { groupBy } : {}) }
}

export function usePartyActivity(partyType: 'Customer' | 'Supplier', list = useList, immediate = true) {
  const today = siteToday()
  const anniversary = new Date(today + 'T00:00:00Z')
  anniversary.setUTCFullYear(anniversary.getUTCFullYear() - 2)
  if (anniversary.getUTCMonth() + 1 !== Number(today.slice(5, 7))) anniversary.setUTCDate(0)
  const since = anniversary.toISOString().slice(0, 10)
  const company = erpnextBoot.value?.default_company || ''
  const { view, sources } = PARTY_ACTIVITY[partyType]
  const lists = sources.map(source => {
    const options = viewListOptions(view, source, { since })
    const field = String(options.groupBy)
    return list<{ party_name: string; last: string; unallocated?: number }>({
      ...options, immediate, cacheKey: ['desktop-party-activity', company, today, partyType, options.doctype],
      // 分组栏（客户、供应商或往来方）统一叫 party_name，三四条来源才能合在一起看。
      transform: (rows: Record<string, unknown>[]) => rows.map(row => ({ ...row, party_name: row[field] })),
    } as unknown as UseListOptions<{ party_name: string; last: string; unallocated?: number }>)
  })
  const recent = computed(() => {
    const dates = new Map<string, string>()
    for (const read of lists) for (const row of read.data || []) {
      if (row.last >= since && row.last > (dates.get(row.party_name) || '')) dates.set(row.party_name, row.last)
    }
    return dates
  })
  const unallocated = computed(() => new Set(lists.flatMap(read => (read.data || [])
    .filter(row => Math.abs(Number(row.unallocated || 0)) >= 0.01).map(row => row.party_name))))
  return { lists, recent, unallocated }
}

// 我方开票主体可能与账套公司名称不同，也可能出现在没有勾内部标记的往来档案中。主体名单按名单页登记的来源读。
export function useExternalPartyList<T extends { name: string }>(
  list: typeof useList, options: UseListOptions<T>, title: (row: T) => string, viewId: string,
) {
  const own = list<{ name: string }>({ ...viewListOptions(viewId, 'own_entities'),
    immediate: options.immediate, cacheKey: ['desktop-own-party-names', erpnextBoot.value?.default_company] } as UseListOptions<{ name: string }>)
  const master = list<T>(options)
  readAllPartyPages(own)
  const names = computed(() => new Set([erpnextBoot.value?.default_company, ...(own.data || []).map(row => row.name)]))
  return reactive({
    data: computed(() => own.data && !own.hasNextPage && !own.error && master.data
      ? master.data.filter(row => !names.value.has(row.name) && !names.value.has(title(row))) : null),
    loading: computed(() => own.loading || master.loading),
    error: computed(() => own.error || master.error),
    isFinished: computed(() => master.isFinished && own.isFinished),
    hasNextPage: computed(() => master.hasNextPage),
    next: master.next,
    reload: () => Promise.all([master.reload(), own.reload()]),
  })
}

const SUPPLIER = 'procurement.supplier'

interface Payable { party: string; advance: number; outstanding: number }

export function usePayableSummary(date: string, supplier?: string) {
  const company = erpnextBoot.value?.default_company || ''
  return useReport<{ result: Payable[] }>('Accounts Payable Summary', () => ({
    report_date: date, party_type: 'Supplier', ...(supplier ? { party: [supplier] } : {}), ageing_based_on: 'Posting Date', range: '180',
  }), { cacheKey: ['desktop-supplier-payables', company, supplier || '', date] })
}

export function useSuppliers(scope: 'ledger' | 'home' | 'fresh' = 'ledger', selected?: () => string) {
  // 补录或登记选供应商时，属于办事前现场核对。已停用档案只供名单页查历史。
  const list = scope === 'home' ? useList : useDesktopList
  const master = useExternalPartyList<Supplier & { disabled: number }>(list, {
    ...viewListOptions(SUPPLIER, 'suppliers', { disabled: scope === 'home' ? '' : 0 }),
    cacheKey: scope === 'fresh' ? undefined : ['desktop-supplier-directory', scope, erpnextBoot.value?.default_company],
  } as UseListOptions<Supplier & { disabled: number }>, row => row.supplier_name, SUPPLIER)
  const activity = usePartyActivity('Supplier', list)
  const { report, filters } = viewSourceCall(SUPPLIER, 'payables_all')
  const balance = useReport<{ result: Payable[] }>(report, () => filters,
    { cacheKey: ['desktop-supplier-payables', erpnextBoot.value?.default_company || '', '', siteToday()] })
  const showDormant = ref(false)
  const lists = [master, ...activity.lists]
  lists.forEach(readAllPartyPages)
  const reads = [...lists, balance]
  const records = computed(() => {
    if (lists.some(read => !read.data || read.hasNextPage || read.error) || !balance.data?.result || balance.error) return null
    const amounts = new Map(balance.data.result.filter(row => row?.party).map(row => [row.party, row]))
    return master.data!.map(row => {
      const amount = amounts.get(row.name)
      const outstanding = Number(amount?.outstanding || 0)
      const active = !row.disabled && (Math.abs(outstanding) >= 0.01 || Math.abs(Number(amount?.advance || 0)) >= 0.01
        || activity.unallocated.value.has(row.name) || activity.recent.value.has(row.name))
      return { ...row, active, balance: outstanding }
    })
  })
  return reactive({
    records, showDormant, hasDormant: computed(() => records.value?.some(row => !row.active)),
    data: computed(() => records.value?.filter(row => row.active || showDormant.value || row.name === selected?.()) ?? null),
    loading: computed(() => reads.some(read => read.loading) || balance.preparing),
    error: computed(() => reads.find(read => read.error)?.error),
    reload: () => Promise.all(reads.map(read => read.reload())),
  })
}

export function usePurchaseReceipts(field: 'purchase_order' | 'purchase_invoice', names: string[]) {
  return useDesktopList<ReceiptRow>({
    doctype: 'Purchase Receipt',
    fields: ['name', 'posting_date', 'remarks'],
    filters: { docstatus: 1, is_return: 0, [`items.${field}`]: ['in', names] },
    groupBy: 'name',
    orderBy: 'posting_date desc',
    limit: 100,
    cacheKey: ['desktop-purchase-receipts', field, ...names],
  })
}

export function usePurchaseTargets(names: string[]) {
  return useDesktopList<PurchaseRow>({
    doctype: 'Purchase Invoice',
    fields: purchaseFields,
    filters: { name: ['in', names] },
    limit: Math.max(1, names.length),
    cacheKey: ['desktop-purchase-targets', ...names],
  })
}

export function usePurchaseRelations<T>(doctype: 'Payment Entry' | 'VAT Invoice', name: string, view: 'ledger' | 'supplier' = 'ledger') {
  const vat = doctype === 'VAT Invoice'
  const supplier = view === 'supplier'
  const child = vat ? 'VAT Invoice Allocation' : 'Payment Entry Reference'
  const fields = supplier
    ? vat ? ['name', 'invoice_no', 'posting_date', 'grand_total', { allocations: allocationFields }]
      : ['name', 'posting_date', 'mode_of_payment', 'paid_amount', { references: allocationFields }]
    : vat ? vatFields : paymentFields
  const read = useCall<T[], { fields: string; filters: string; limit: number }>({
    url: `/api/v2/document/${doctype}`,
    method: 'GET',
    params: {
      fields: JSON.stringify(fields),
      filters: JSON.stringify([
        [child, 'reference_name', '=', name],
        ...(supplier ? [[child, 'reference_doctype', '=', 'Purchase Invoice']] : []),
        ['docstatus', '=', 1],
        ...(supplier ? [] : vat ? [['direction', '=', '进项']] : [['payment_type', '=', 'Pay'], ['party_type', '=', 'Supplier']]),
      ]),
      limit: supplier ? 1000 : 100,
    },
    cacheKey: [supplier ? 'desktop-purchase-allocation-details' : 'desktop-purchase-relations', doctype, name],
    ...(supplier ? {} : { immediate: false }),
  })
  if (!supplier) onMounted(async () => {
    if (await ensureErpnextSession() === 'ready') await read.reload()
  })
  return read
}

export const supplierHistoryPurchaseFields = [
  'name', 'posting_date', 'bill_no', 'grand_total', 'outstanding_amount', 'per_received', 'is_return',
  'payer_entity',
  { items: ['item_name', 'qty', 'uom', 'rate', 'amount'] },
]

// 办事前现场核对：候选从本次选定的公司和供应商直接读，不用页面里的历史列表。
// 候选应付单排序和标记（老页做法）：原来挂着的在前，金额和这笔款或票相同的、日期近的往前排，
// 标“金额相同”“隔 N 天”（45 天内）；只排序和提示，挂哪张由人点。
export function rankPurchaseCandidates<T extends { key: string; text: string; current?: number }>(
  rows: T[], byName: Map<string, PurchaseRow>, target: { amount?: number | null; date?: string | null },
): T[] {
  const amount = Math.abs(Number(target.amount) || 0)
  const day = (value?: string | null) => value ? Date.parse(`${value.slice(0, 10)}T00:00:00Z`) / 86_400_000 : NaN
  const marked = rows.map((row, index) => {
    const purchase = byName.get(row.key)
    const same = Boolean(purchase && amount > 0 && [purchase.outstanding_amount, purchase.grand_total]
      .some((value) => Math.abs(Math.abs(Number(value) || 0) - amount) < 0.005))
    const gap = purchase ? Math.round(Math.abs(day(purchase.posting_date) - day(target.date))) : NaN
    const hints = [same ? '金额相同' : '', Number.isFinite(gap) && gap <= 45 ? `隔 ${gap} 天` : ''].filter(Boolean)
    return { row: hints.length ? { ...row, text: `${row.text} · ${hints.join(' · ')}` } : row,
      order: [row.current ? 0 : 1, same ? 0 : 1, Number.isFinite(gap) ? gap : 1e9, index] }
  })
  return marked.sort((a, b) => {
    for (let i = 0; i < a.order.length; i += 1) {
      const diff = (a.order[i] ?? 0) - (b.order[i] ?? 0)
      if (diff) return diff
    }
    return 0
  }).map((item) => item.row)
}

export function usePurchaseCandidates(
  party: () => string, ledger: () => string,
  kind: 'payment' | 'vat', view: 'supplier' | 'ledger' = 'ledger',
) {
  const supplier = view === 'supplier'
  const list = supplier ? useList : useDesktopList
  const filters = () => ({
    docstatus: 1,
    supplier: supplier ? party() : party() || '__no_supplier__',
    company: ledger(),
    ...(kind === 'payment' ? { is_return: 0, outstanding_amount: ['>', 0] } : {}),
  })
  const direction = kind === 'vat' ? 'desc' : 'asc'
  return list<PurchaseRow>({
    doctype: 'Purchase Invoice',
    fields: supplier ? supplierHistoryPurchaseFields : purchaseFields,
    filters: !supplier && kind === 'vat' ? filters() : filters,
    orderBy: `posting_date ${direction}${supplier ? `, name ${direction}` : ''}`,
    limit: 500,
    ...(supplier ? { immediate: false, refetch: false } : {}),
  })
}

export function purchaseAllocationTotal(rows: Allocation[] | undefined, name: string) {
  return (rows || []).filter((row) => row.reference_doctype === 'Purchase Invoice' && row.reference_name === name)
    .reduce((sum, row) => sum + Number(row.allocated_amount), 0)
}

export { vatNumber } from '@bizhub-shared/presentationText'

export function purchaseGoods(doc: PurchaseRow) {
  return doc.items || []
}

export function purchaseWords(doc: PurchaseRow) {
  return purchaseGoods(doc).map((item) => `${item.item_name} × ${fmtNumber(item.qty, 3)} ${sayUom(item.uom)}`.trim()).join('、') || '采购'
}

export function sayPurchase(doc: PurchaseRow) {
  return [doc.posting_date || doc.transaction_date, purchaseWords(doc), fmtAmount(doc.grand_total)].filter(Boolean).join(' · ')
}

export function supplierLink(supplier: string) {
  return { path: '/procurement/supplier', query: { supplier } }
}

export function purchaseLabel(doc: PurchaseRow) {
  const goods = purchaseGoods(doc)
  const first = goods[0]?.item_name
  return [doc.is_return ? '退给供应方' : '采购', first, goods.length > 1 ? `等 ${goods.length} 项` : ''].filter(Boolean).join(' ')
}
