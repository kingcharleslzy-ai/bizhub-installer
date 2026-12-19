// 销售台账沿用网页版的原生单据、子表和报表读法。
import { SALES_CUSTOMER_PAGE_CONFIG } from '@bizhub-desktop-profile/pageConfig'
import { computed, reactive } from 'vue'
import { frappeRequest, useCall, useList, type UseListOptions, type UseListResponse } from 'frappe-ui'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'
import { liveResourceKey } from '@/api'
import { fmtMoney, fmtNumber } from '@/utils/salesDisplay'
import { readAllPartyPages, usePartyActivity, useExternalPartyList, viewListOptions, allocationFields, type Allocation, type VatFaceLine } from './procurement'
import { humanRemarks, siteToday, useReport, useViewList, viewListCall, viewSourceCall } from './documents'
import { erpnextBoot } from './session'

export function company() {
  return erpnextBoot.value?.default_company || ''
}

export function salesCategories() {
  const pack = erpnextBoot.value?.bizhub_profile_pack as { salesCategories?: { label: string; itemGroup: string; unit?: string }[] } | null
  return pack?.salesCategories || []
}

export function useSalesReport<T>(
  report: string,
  filters: Record<string, unknown> | (() => Record<string, unknown>) = {},
  options: { immediate?: boolean; cacheKey?: string[] } = {},
) {
  const read = () => (typeof filters === 'function' ? filters() : filters)
  return useReport<{ result: T[]; message?: string | null; columns?: { fieldname: string }[] }>(report, read, {
    immediate: options.immediate,
    cacheKey: options.cacheKey ?? ['desktop-sales-report', report, JSON.stringify({ company: company(), ...read() })],
  })
}

export interface SalesItem {
  sourceInvoice?: string
  sourceDelivery?: string
  name: string
  item_code: string
  item_name: string
  stock_qty?: number
  stock_uom?: string
  description?: string
  qty: number
  uom: string
  rate?: number
  amount?: number
  base_net_amount?: number
  batch_no?: string
  delivery_note?: string
  sales_invoice_item?: string
  dn_detail?: string
  against_sales_invoice?: string
  bizhub_customer_shipment_no?: string
  delivery_date?: string
  delivered_qty?: number
  bizhub_customer_order_line?: string
  bizhub_customer_delivery_batch?: string
  conversion_factor?: number
}

export interface SalesDocument {
  bizhub_source_message?: string
  bizhub_source_key?: string
  name: string
  face_lines?: VatFaceLine[]
  docstatus?: number
  posting_date: string
  transaction_date?: string
  delivery_date?: string
  customer: string
  customer_name: string
  due_date?: string
  grand_total: number
  outstanding_amount?: number
  is_return?: number
  update_stock?: number
  is_opening?: string
  return_against?: string
  items: SalesItem[]
  po_no?: string
  lr_no?: string
  lr_date?: string
  transporter_name?: string
  remarks?: string
  status?: string
  payer_entity?: string
  party?: string
  party_name?: string
  party_tax_id?: string
  payment_type?: string
  paid_amount?: number
  unallocated_amount?: number
  mode_of_payment?: string
  paid_from_account_type?: string | null
  paid_to_account_type?: string | null
  reference_no?: string
  references?: Allocation[]
  invoice_no?: string
  invoice_type?: string
  invoice_status?: string
  bizhub_tax_invoice_no?: string
  bizhub_no_vat_invoice?: number
  net_total?: number
  currency?: string
  total_taxes_and_charges?: number
  base_grand_total?: number
  base_total_taxes_and_charges?: number
  conversion_rate?: number
  tax_amount?: number
  allocated_total?: number
  allocated_before_cutover?: number
  allocations?: Allocation[]
  per_billed?: number
  per_returned?: number
  bizhub_estimated?: number
  bizhub_deduction_credit?: number
  description?: string
}

export interface SalesOrder {
  name: string
  transaction_date: string
  delivery_date?: string
  customer: string
  customer_name: string
  po_no?: string
  status: string
  docstatus: number
  per_delivered: number
  bizhub_source_key?: string
  // 下单来源：每行一个“渠道:原编号”（wechat_order_group:… 下单群，其余渠道由企业配置）。
  bizhub_order_sources?: string
  items: SalesItem[]
}

const itemFields = ['item_code', 'item_name', 'description', 'qty', 'uom', 'rate', 'amount']
const invoiceFields = ['name', 'posting_date', 'due_date', 'customer', 'customer_name', 'grand_total', 'outstanding_amount', 'is_return', 'return_against', 'bizhub_deduction_credit', 'po_no', 'bizhub_source_key', 'bizhub_source_message', 'remarks', 'payer_entity', 'bizhub_tax_invoice_no', { items: [...itemFields, 'delivery_note', 'batch_no', 'base_net_amount', 'stock_qty', 'stock_uom'] }]
const deliveryFields = ['name', 'posting_date', 'customer', 'customer_name', 'grand_total', 'is_return', 'per_billed', 'status', 'po_no', 'lr_no', { items: ['name', ...itemFields, 'batch_no', 'stock_qty', 'stock_uom', 'bizhub_customer_shipment_no'] }]
const paymentFields = ['name', 'posting_date', 'payment_type', 'party', 'party_name', 'paid_amount', 'unallocated_amount', 'mode_of_payment', 'paid_to_account_type', { references: allocationFields }]
const vatFields = ['name', 'posting_date', 'party', 'party_name', 'party_tax_id', 'payer_entity', 'invoice_no', 'invoice_type', 'invoice_status', 'is_return', 'grand_total', 'net_total', 'tax_amount', 'allocated_total', 'allocated_before_cutover', 'unallocated_amount',
  { allocations: allocationFields }, { face_lines: ['printed_item_name'] }]

export type SalesDocType = 'Sales Invoice' | 'Delivery Note' | 'Payment Entry' | 'VAT Invoice'
export const salesDocLabel: Record<SalesDocType, string> = {
  'Sales Invoice': '销售单', 'Delivery Note': '发货', 'Payment Entry': '收款', 'VAT Invoice': '销项发票',
}

export function yearRange(year: number): [string, string] {
  return [`${year}-01-01`, `${year}-12-31`]
}

const salesFields = {
  'Sales Invoice': invoiceFields, 'Delivery Note': deliveryFields, 'Payment Entry': paymentFields, 'VAT Invoice': vatFields,
}
const salesFilters = {
  'Sales Invoice': {}, 'Delivery Note': {},
  'Payment Entry': { payment_type: 'Receive', party_type: 'Customer' },
  'VAT Invoice': { direction: '销项' },
}

// options.customer：只读一个客户的单据（客户主页，手动读）；options.stockShipments：只读出库的发货单和带出库的销售单（分规格库存月底用）；
// options.names：只读这几张单，不论过账日期（名单变了自动重读）。
export function useSalesDocuments(
  type: SalesDocType, dates?: string[], limit = 500,
  options?: { customer?: string; fields?: UseListOptions<SalesDocument>['fields']; cacheKey?: (string | number)[]; stockShipments?: boolean;
    names?: () => string[] },
) {
  const stockShipments = Boolean(options?.stockShipments)
  const shipmentFilters = stockShipments
    ? { is_return: 0, is_internal_customer: 0, ...(type === 'Sales Invoice' ? { update_stock: 1 } : {}) }
    : {}
  const shipmentFields = ['name', 'posting_date', 'customer', 'customer_name', {
    items: ['name', 'item_code', 'stock_qty', ...(type === 'Sales Invoice' ? ['delivery_note', 'dn_detail'] : [])],
  }]
  const customer = options?.customer
  const names = options?.names
  const filters = { ...salesFilters[type], company: company(), docstatus: 1, ...shipmentFilters,
    ...(customer ? { [type === 'Payment Entry' || type === 'VAT Invoice' ? 'party' : 'customer']: customer } : {}),
    ...(dates ? { posting_date: ['between', dates] } : {}) }
  return useList<SalesDocument>({
    doctype: type, fields: options?.fields ?? (stockShipments ? shipmentFields : salesFields[type]),
    filters: names ? () => ({ ...filters, name: ['in', names()] }) as never : filters,
    orderBy: 'posting_date desc, name desc', limit,
    immediate: customer ? false : undefined,
    cacheKey: options?.cacheKey ?? [stockShipments ? 'desktop-stock-shipments' : 'desktop-sales-documents', company(), type, dates?.join(','), limit],
  })
}

// 销售流水按月读：月份标题的张数和价税合计由服务端按月分组求和，哪个月点开才读那个月的单（一次一个月，不再整年几千张拿到浏览器里算）。
// 页面取数合同（#4271）：销售流水的单据、栏位、筛选、分组只写在视图目录（sales.overview 的来源）里，这里按登记读；
// 总管用 read_view_data 照同一份登记取到同一个数。
const SALES = 'sales.overview'

function periodParams(range: [string, string], customer?: string) {
  return { from_date: range[0], to_date: range[1], customer: customer || '' }
}

export function useSalesMonthHeads(year: number, filter: { customer?: string; day?: string } = {}) {
  const params = periodParams(filter.day ? [filter.day, filter.day] : yearRange(year), filter.customer)
  return useViewList<{ m: number; n: number; total: number }>(SALES, 'month_heads', () => params, {
    cacheKey: ['desktop-sales-month-heads', company(), year, filter.customer || '', filter.day || ''],
  })
}

export function monthRange(key: string): [string, string] {
  const year = Number(key.slice(0, 4)); const month = Number(key.slice(5, 7))
  const last = new Date(Date.UTC(year, month, 0)).getUTCDate()
  return [`${key}-01`, `${key}-${String(last).padStart(2, '0')}`]
}

export function useSalesMonthInvoices(month: string, filter: { customer?: string; day?: string } = {}) {
  const params = periodParams(filter.day ? [filter.day, filter.day] : monthRange(month), filter.customer)
  return useViewList<SalesDocument>(SALES, 'month_invoices', () => params, {
    cacheKey: ['desktop-sales-month-invoices', company(), month, filter.customer || '', filter.day || ''],
  })
}

// frappe-ui 的 reload 重读当前页。刷新完整列表时先回第一页，避免保留前几页的旧单。
export function useCompleteList<T>(list: UseListResponse<T>) {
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

export function useSalesYearAllInvoices(year: number) {
  return useCompleteList(useViewList<SalesDocument>(SALES, 'year_invoices', () => ({ year }), {
    cacheKey: ['desktop-sales-year-all-invoices', company(), year],
  }))
}

export function useSalesChannelLinks() {
  const payments = useCompleteList(useViewList<SalesDocument>(SALES, 'channel_payments', () => ({}), {
    cacheKey: ['desktop-sales-channel-payments', company()],
  }))
  const vats = useCompleteList(useViewList<SalesDocument>(SALES, 'channel_vats', () => ({}), {
    cacheKey: ['desktop-sales-channel-vats', company()],
  }))
  const journalEntries = useCompleteList(useViewList<{ name: string; against_voucher_no: string }>(SALES, 'channel_journal_links',
    () => ({}), { cacheKey: ['desktop-sales-channel-je', company()] }))
  return {
    payments,
    vats,
    journalEntries,
    reload: () => Promise.all([payments.reload(), vats.reload(), journalEntries.reload()]),
  }
}

export function useStockShipments(type: 'Delivery Note' | 'Sales Invoice', dates: [string, string]) {
  return useCompleteList(useSalesDocuments(type, dates, 500, { stockShipments: true }))
}

export function useItemsInGroup(itemGroup: string) {
  return useList<{ name: string }>({
    doctype: 'Item', fields: ['name'], filters: { item_group: ['descendants of (inclusive)', itemGroup] },
    limit: 5000, cacheKey: ['desktop-sales-items-in-group', itemGroup],
  })
}

const orderFields = ['name', 'transaction_date', 'delivery_date', 'customer', 'customer_name', 'po_no', 'status', 'docstatus', 'per_delivered', 'bizhub_source_key', 'bizhub_order_sources',
      { items: ['name', ...itemFields, 'delivered_qty', 'delivery_date', 'stock_uom', 'conversion_factor', 'bizhub_customer_order_line', 'bizhub_customer_delivery_batch'] }]

// 页面取数合同（#4271 销售批下半）：待发货页的订单历史、到期订单按 sales.plans 的登记读，总管照同一份取数。
const PLANS = 'sales.plans'

export function useOrders() {
  const due = useDueOrders()
  const history = useViewList<SalesOrder>(PLANS, 'orders', () => ({}), { cacheKey: ['desktop-sales-orders', company()] })
  return reactive({
    data: computed(() => {
      if (!history.data || !due.data) return null
      const orders = new Map(history.data.filter(row => !isPlanOrder(row) || !isOrderDue(row)).map(row => [row.name, row]))
      for (const row of due.data) orders.set(row.name, row)
      return [...orders.values()].sort((a, b) => b.transaction_date.localeCompare(a.transaction_date) || b.name.localeCompare(a.name))
    }),
    hasNextPage: computed(() => history.hasNextPage),
    next: history.next,
    loading: computed(() => history.loading || due.loading),
    error: computed(() => history.error || due.error),
    reload: () => Promise.all([history.reload(), due.reload()]),
  })
}

export interface CustomerRow {
  name: string
  customer_name: string
}

export function useCustomers(view: 'list' | 'fresh' | 'switch' = 'list', includeArchived = false) {
  const immediate = view !== 'switch'
  type Master = CustomerRow & { disabled: number; is_internal_customer: number }
  const master = useExternalPartyList<Master>(useList, {
    ...viewListOptions(CUSTOMERS, 'customers', { disabled: includeArchived ? '' : 0 }), immediate,
    // 登记发票前的客户名单现场读取。
    cacheKey: view === 'fresh' ? undefined : ['desktop-external-customers', company(), includeArchived],
  } as UseListOptions<Master>, row => row.customer_name, CUSTOMERS)
  const activity = useCustomerSales(Number(siteToday().slice(0, 4)), immediate)
  const totals = viewSourceCall(CUSTOMERS, 'customer_totals')
  const balance = useSalesReport<CustomerTotals>(totals.report, totals.filters, { immediate })
  const lists = [master, activity.sales, activity.paid, ...activity.transactions.lists]
  lists.forEach(readAllPartyPages)
  const reads = [...lists, balance]
  const records = computed(() => {
    if (lists.some(list => !list.data || list.hasNextPage || list.error) || !balance.data?.result || balance.error) return null
    const sales = new Map(activity.sales.data?.map(row => [row.customer, row.sold]))
    const paid = new Map(activity.paid.data?.map(row => [row.party, row.paid]))
    const balances = new Map(balance.data.result.filter(row => row?.customer && row.indent === 0).map(row => [row.customer, row]))
    const recent = activity.transactions.recent.value
    return master.data!.map(customer => {
      const name = customer.name
      const amount = balances.get(name)
      const owed = Number(amount?.receivable || 0)
      const unbilled = amount ? amount.remaining_amount : 0
      const active = !customer.disabled && (Math.abs(owed) >= 0.01 || Math.abs(unbilled || 0) >= 0.01
        || sales.has(name) || paid.has(name) || recent.has(name))
      return { customer, customer_name: customer.customer_name, sold: Number(sales.get(name) || 0),
        paid: Number(paid.get(name) || 0), owed, unbilled, recent: recent.get(name) || '', active }
    })
  })
  return reactive({
    records, data: computed(() => records.value?.filter(row => includeArchived || row.active).map(row => row.customer) ?? null),
    loading: computed(() => reads.some(read => read.loading) || balance.preparing),
    error: computed(() => reads.find(read => read.error)?.error),
    reload: () => Promise.all(reads.map(read => read.reload())), saleFilters: activity.saleFilters, paymentFilters: activity.paymentFilters,
  })
}

export function customerTarget(customer: CustomerRow) {
  return SALES_CUSTOMER_PAGE_CONFIG.specialCustomerPath && customer.name === SALES_CUSTOMER_PAGE_CONFIG.specialCustomer
    ? { path: SALES_CUSTOMER_PAGE_CONFIG.specialCustomerPath }
    : { path: '/sales/customer', query: { customer: customer.name } }
}

export interface CustomerTotals {
  customer: string
  indent: number
  remaining_amount: number | null
  receivable: number
}

// 客户名单（sales.customers）的档案、本年按客户的销售额和收款、客户总数对账按登记读，总管照同一份取数。
const CUSTOMERS = 'sales.customers'

export function useCustomerSales(year: number, immediate = true) {
  const transactions = usePartyActivity('Customer', useList, immediate)
  const sales = useViewList<{ customer: string; sold: number }>(CUSTOMERS, 'customer_sales', () => ({ year }),
    { immediate, cacheKey: ['desktop-customer-sales', company(), year] })
  const paid = useViewList<{ party: string; paid: number }>(CUSTOMERS, 'customer_receipts', () => ({ year }),
    { immediate, cacheKey: ['desktop-customer-paid', company(), year] })
  const saleFilters = viewListCall(CUSTOMERS, 'customer_sales', { year }).filters
  const paymentFilters = viewListCall(CUSTOMERS, 'customer_receipts', { year }).filters
  return { sales, paid, transactions, saleFilters, paymentFilters }
}

// 本年回款里“冲往年账”的那部分（总管 11-28）：按客户名单页登记的来源读账本自带报表“按开票日期看收款”
// （sales.customers 的 past_year_settlements，客户详情页登记同一条），开票日期早于当年的金额按客户加总。
// customer 给了只看这一家。总管照同一份登记取数。
export function usePastYearSettlements(year: number, customer?: string) {
  const viewId = customer ? 'sales.customer' : CUSTOMERS
  const { report: name, filters } = viewSourceCall(viewId, 'past_year_settlements', { year, customer: customer || '' })
  const report = useSalesReport<{ party?: string; invoice_posting_date?: string; amount?: number }>(name, filters)
  const start = `${year}-01-01`
  // 每家客户冲往年账的金额；报表还没读到时给 null。合计行不是对象，跳过。
  const byCustomer = computed(() => {
    if (!report.data?.result) return null
    const sums = new Map<string, number>()
    for (const row of report.data.result) {
      if (!row || typeof row !== 'object' || Array.isArray(row) || !row.party || !row.invoice_posting_date) continue
      if (row.invoice_posting_date >= start) continue
      sums.set(row.party, Math.round(((sums.get(row.party) || 0) + Number(row.amount || 0)) * 100) / 100)
    }
    return sums
  })
  return { report, byCustomer }
}

export function useSalesInvoiceCandidates(customer: string, outstandingOnly = false) {
  // 办事前现场核对：候选、未收金额及已挂单的资料直接读此刻的销售单。
  return useList<SalesDocument>({
    doctype: 'Sales Invoice',
    fields: outstandingOnly ? ['name', 'posting_date', 'grand_total', 'outstanding_amount', { items: ['item_name'] }] : invoiceFields,
    filters: { docstatus: 1, company: company(), customer, ...(outstandingOnly ? { is_return: 0, outstanding_amount: ['>', 0] } : {}) },
    orderBy: outstandingOnly ? 'posting_date asc' : 'posting_date asc, name asc', limit: 500,
  })
}

export function includesSearch(values: unknown[], search: string) {
  return values.some((value) => String(value ?? '').toLowerCase().includes(search.trim().toLowerCase()))
}

export function itemLabel(item: SalesItem) {
  // 货品说明里读单写进去的机器标记、内部单号不给人看，走共用去杂字。
  const description = humanRemarks(item.description)
  return description && !description.startsWith(item.item_name) ? [item.item_name, description].filter(Boolean).join(' · ') : description || item.item_name
}

export function goods(items: SalesItem[] = []) {
  return items.map((item) => `${itemLabel(item)} · ${fmtNumber(Number(item.qty), 3, 'NaN')} ${item.uom || ''}`).join('、')
}

export function itemSummary(items?: SalesItem[]) {
  return [...new Set((items || []).map((item) => item.item_name).filter(Boolean))].join('、')
}

export function invoiceLabel(doc: SalesDocument) {
  return [doc.posting_date, '销售单', itemSummary(doc.items), fmtMoney(doc.grand_total)].filter(Boolean).join(' · ')
}

export function useDocumentsByName(type: SalesDocType, names: string[]) {
  const fields = type === 'Sales Invoice' ? invoiceFields : type === 'Delivery Note' ? deliveryFields : vatFields
  return useList<SalesDocument>({
    doctype: type, fields, filters: { name: ['in', names] }, orderBy: 'posting_date desc', limit: names.length,
    cacheKey: ['desktop-sales-related-docs', type, ...names],
  })
}

export function useDocumentsByChild(
  type: SalesDocType, child: string, field: string, name: string,
  detail?: { fields: UseListOptions<SalesDocument>['fields']; filters: string[][] },
) {
  const fields = detail?.fields ?? (type === 'Payment Entry' ? [...paymentFields, { references: allocationFields }]
    : type === 'VAT Invoice' ? vatFields : invoiceFields)
  const filters = [[child, field, '=', name], ['docstatus', '=', 1], ...(detail
    ? [['company', '=', company()], ...detail.filters]
    : type === 'VAT Invoice' ? [['direction', '=', '销项']] : [])]
  return useCall<SalesDocument[] | { data?: SalesDocument[] }, { fields: string; filters: string; limit: number; group_by?: string }>({
    url: `/api/v2/document/${type}`, method: 'GET',
    params: { fields: JSON.stringify(fields), filters: JSON.stringify(filters),
      ...(detail ? { group_by: 'name' } : {}), limit: detail ? 200 : 100 },
    immediate: detail ? false : undefined,
    cacheKey: detail ? ['desktop-customer-detail-related', type, child, name]
      : ['desktop-sales-related-child', type, name, child, field],
  })
}

export function callRows<T>(body: T[] | { data?: T[] } | null | undefined) {
  return Array.isArray(body) ? body : body?.data || []
}

// 商贸按本位币未税净额，贷项单保留 ERPNext 给出的符号，不沿用销售流水的含税口径。
export function useTradeNetSales(date: string, scope: string) {
  const start = date.slice(0, 7) + '-01'
  return useList<{ n: number; net: number | null }>({
    doctype: 'Sales Invoice', fields: [{ COUNT: 'name', as: 'n' }, { SUM: 'base_net_total', as: 'net' }],
    filters: { company: company(), docstatus: 1, is_opening: 'No', posting_date: ['between', [start, date]] },
    limit: 1, cacheKey: ['trade-net-sales', scope, company(), start, date],
  })
}

export function useSalesActivityTotals(year: number) {
  const start = yearRange(year)[0]
  const end = year === Number(siteToday().slice(0, 4)) ? siteToday() : yearRange(year)[1]
  const yearPeriod = periodParams([start, end])
  const monthPeriod = periodParams([end.slice(0, 7) + '-01', end])
  const totals = useViewList<{ n: number; is_return: number; total: number; outstanding: number }>(SALES, 'period_totals',
    () => yearPeriod, { cacheKey: ['desktop-sales-year-totals', company(), start, end] })
  const monthSales = useViewList<{ n: number; is_return: number; total: number }>(SALES, 'month_totals',
    () => monthPeriod, { cacheKey: ['desktop-sales-month-totals', company(), end] })
  const monthPaid = useViewList<{ n: number; total: number }>(SALES, 'period_receipts',
    () => monthPeriod, { cacheKey: ['desktop-sales-month-paid', company(), end] })
  const months = useViewList<{ m: number; total: number }>(SALES, 'monthly_sales',
    () => yearPeriod, { cacheKey: ['desktop-sales-monthly', company(), start, end] })
  return {
    totals, monthSales, monthPaid, months, end,
    saleFilters: viewListCall(SALES, 'period_totals', yearPeriod).filters,
    monthFilters: viewListCall(SALES, 'month_totals', monthPeriod).filters,
    receiptFilters: viewListCall(SALES, 'period_receipts', monthPeriod).filters,
  }
}

export function useSalesAging<T>(summary = false, customer?: string, date = siteToday(), immediate = false) {
  if (customer === undefined && date === siteToday()) {
    // 销售流水页的应收（全部客户，截至今天）按登记读。
    const { report, filters } = viewSourceCall(SALES, summary ? 'receivable_summary' : 'receivable_detail')
    return useSalesReport<T>(report, filters)
  }
  const scope = customer === undefined ? { report_date: date, party_type: 'Customer' }
    : { party_type: 'Customer', party: [customer], report_date: date }
  return useSalesReport<T>(summary ? 'Accounts Receivable Summary' : 'Accounts Receivable', {
    ...scope, ageing_based_on: 'Posting Date', range: customer === undefined ? '180' : '30, 60, 90, 180',
  }, customer === undefined ? undefined
    : { immediate, cacheKey: ['desktop-customer-receivables', company(), customer, date, String(summary)] })
}

export function useSalesItemAnalytics(year: number, valueQuantity: 'Value' | 'Quantity') {
  // 与网页版同口径：按货品读销售分析，再用当前货品分组取对应行。
  const { report, filters } = viewSourceCall(SALES, 'item_analytics', { year, value_quantity: valueQuantity })
  return useSalesReport<{ entity: string; total: number } & Record<string, unknown>>(report, filters)
}

// ---- 只要几个数的地方（手机今天页、经营页）：在 ERPNext 那边筛好、数好再拿回来，不整份拉 1000 张订单 ----
const openOrderFilters = () => ({ company: company(), docstatus: 1, status: ['not in', ['Closed', 'Completed']] })

export function useOpenPlanOrders() {
  const read = useCompleteList(useList<SalesOrder>({
    doctype: 'Sales Order', fields: orderFields, filters: openOrderFilters() as never,
    orderBy: 'delivery_date asc, name asc', limit: 200, cacheKey: ['open-sales-orders', company()],
  }))
  return reactive({ data: computed(() => read.data?.filter((order) => salesOrderLines([order], ['due', 'scheduled']).length > 0) ?? null),
    loading: computed(() => read.loading), error: computed(() => read.error), reload: read.reload })
}

export function useOpenPlanOrderHeads() {
  const options = { doctype: 'Sales Order', filters: JSON.stringify({ ...openOrderFilters(), per_delivered: ['<', 100] }),
    or_filters: JSON.stringify([['bizhub_source_key', 'is', 'not set'], ['bizhub_source_key', 'not like', 'bos:sales_opening:unbilled:%']]) }
  function query<T>(fields: unknown[], limit: number) {
    return useCall<T[], Record<string, string | number>>({ url: '/api/v2/method/frappe.client.get_list', params: { ...options,
      fields: JSON.stringify(fields), limit_page_length: limit,
      order_by: limit === 1 ? '' : 'delivery_date asc, name asc' }, method: 'GET' })
  }
  const count = query<{ n: number }>([{ COUNT: 'name', as: 'n' }], 1)
  const recent = query<SalesOrder>(['name', 'customer', 'customer_name'], 2)
  return reactive({ data: computed(() => recent.data), count: computed(() => Number(count.data?.[0]?.n || 0)),
    loading: computed(() => count.loading || recent.loading), error: computed(() => count.error || recent.error),
    reload: () => Promise.all([count.reload(), recent.reload()]) })
}

// 一张订单的行交期可能不同。官方列表先选命中表头或行交期的父单，返回完整行用于核实剩余量。
export function useDueOrders() {
  const read = useReadResource<SalesOrder[]>({
    key: liveResourceKey('due-sales-orders', { company: company(), date: siteToday() }),
    fetcher: async () => {
      const orders: SalesOrder[] = []
      // 到期订单按待发货页登记的来源读（单据、栏位、表头或明细交期不晚于今天、按单号去重），每页按登记条数读到底。
      const call = viewListCall(PLANS, 'due_orders')
      for (let offset = 0; ; offset += call.limit) {
        const page = await frappeRequest<SalesOrder[]>({ url: 'frappe.client.get_list', method: 'GET', params: {
          doctype: call.doctype, fields: JSON.stringify(call.fields), filters: JSON.stringify(call.filters),
          or_filters: JSON.stringify(call.orFilters), group_by: call.groupBy, order_by: call.orderBy,
          limit_start: offset, limit_page_length: call.limit,
        } })
        orders.push(...page.filter(order => isPlanOrder(order) && isOrderDue(order)))
        if (page.length < call.limit) return orders
      }
    },
  })
  return reactive({ data: read.data, loading: read.initialLoading, error: read.error, reload: read.refresh })
}

export function isPlanOrder(order: SalesOrder) {
  return !order.bizhub_source_key?.startsWith('bos:sales_opening:unbilled:')
}

export type SalesOrderLineStatus = 'due' | 'scheduled' | 'fulfilled' | 'closed' | 'cancelled'

export interface SalesOrderLine {
  key: string
  order: SalesOrder
  item: SalesItem
  index: number
  due: string
  planned: number
  shipped: number
  remaining: number
  status: SalesOrderLineStatus
  undated: boolean
}

export function orderLineTag(line: Pick<SalesOrderLine, 'status' | 'undated'>): { label: string; meaning: 'notice' | 'plan' | 'done' | 'info' } {
  if (line.status === 'due') return { label: '到期未发', meaning: 'notice' }
  if (line.status === 'fulfilled') return { label: '已结清', meaning: 'done' }
  if (line.status === 'closed') return { label: '已关闭', meaning: 'info' }
  if (line.status === 'cancelled') return { label: '已取消', meaning: 'info' }
  return line.undated ? { label: '交期未定', meaning: 'info' } : { label: '未到交期', meaning: 'plan' }
}

export function isPendingOrderLine(line: Pick<SalesOrderLine, 'status' | 'remaining'>) {
  return (line.status === 'due' || line.status === 'scheduled') && line.remaining > 1e-6
}

// 对齐官方《待发货订单明细》粒度：每条交货计划行（Sales Order Item）作为履约、催货、结清的最小单位。
export function salesOrderLines(
  orders: readonly SalesOrder[],
  scope?: SalesOrderLineStatus | readonly SalesOrderLineStatus[],
  today = siteToday(),
  options?: { includeNonPlan?: boolean },
): SalesOrderLine[] {
  const allowed = scope ? new Set(Array.isArray(scope) ? scope : [scope]) : null
  return orders.flatMap((order) => {
    if (!options?.includeNonPlan && !isPlanOrder(order)) return []
    const cancelled = Number(order.docstatus) === 2
    const closed = !cancelled && order.status === 'Closed'
    const items = order.items || []
    if (!items.length) {
      if (!cancelled && !closed) return []
      const status: SalesOrderLineStatus = cancelled ? 'cancelled' : 'closed'
      if (allowed && !allowed.has(status)) return []
      const due = order.delivery_date || ''
      return [{
        key: `${order.name}:0`,
        order,
        item: { name: '', item_code: '', item_name: '', qty: 0, uom: '', delivered_qty: 0, delivery_date: order.delivery_date },
        index: 0,
        due,
        planned: 0,
        shipped: 0,
        remaining: 0,
        status,
        undated: !due,
      }]
    }
    return items.flatMap((item, index) => {
      const due = item.delivery_date || order.delivery_date || ''
      const planned = Number(item.qty || 0)
      const shipped = Number(item.delivered_qty || 0)
      const remaining = Math.max(0, Number((planned - shipped).toFixed(9)))
      const status: SalesOrderLineStatus = cancelled
        ? 'cancelled'
        : closed
          ? 'closed'
          : order.status === 'Completed' || remaining <= 1e-6
            ? 'fulfilled'
            : due && due <= today
              ? 'due'
              : 'scheduled'
      if (allowed && !allowed.has(status)) return []
      return [{
        key: `${order.name}:${item.name || index}`,
        order,
        item,
        index,
        due,
        planned,
        shipped,
        remaining,
        status,
        undated: status === 'scheduled' && !due,
      }]
    })
  })
}

export function isOrderDue(order: SalesOrder, today = siteToday()) {
  return salesOrderLines([order], 'due', today).length > 0
}

export function useSalesBatches(names: string[]) {
  return useList<{ name: string; description?: string }>({
    doctype: 'Batch', fields: ['name', 'description'], filters: { name: ['in', names] }, limit: names.length,
    cacheKey: ['desktop-sales-batches', ...names],
  })
}
