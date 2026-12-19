// 应收余额取付款台账。未开税票独立按可开票销售额减已归档的销项税票计算。
import { computed, reactive } from 'vue'
import { useCall, useList } from 'frappe-ui'
import { sumAmount } from '@/utils/salesDisplay'
import { company, useSalesAging, useSalesReport } from './sales'

export interface CustomerTotalsRow {
  customer: string
  item_code?: string | null
  item_name?: string | null
  stock_uom?: string | null
  remaining_qty?: number | null
  /** 货品行展示的含税单价。 */
  rate?: number | null
  remaining_amount: number | null
  /** 只在客户这一行（indent 0）：应收余额。 */
  receivable?: number | null
  detail_note?: string
  indent: number
}

/** 一家客户的按总数对账：客户一行（剩余未开票金额合计、应收余额），下面每个货品一行。 */
export function useCustomerTotals(customer: () => string) {
  return useSalesReport<CustomerTotalsRow>('Customer Totals Reconciliation', () => ({ customer: customer() }), {
    immediate: false, cacheKey: ['desktop-customer-totals', company(), customer()],
  })
}

export function useCustomerReceivables(customer: string) {
  return useSalesAging<Record<string, unknown>>(true, customer)
}

export interface EstimatedInvoice {
  name: string
  posting_date: string
  grand_total: number
}

export interface OutstandingInvoice extends EstimatedInvoice {
  bizhub_tax_invoice_no: string | null
  outstanding_amount: number
}

function useDebtInvoices<T>(customer: () => string, scope: string, fields: string[], filters: Record<string, unknown>) {
  return useCall<T[], Record<string, unknown>>({
    url: '/api/v2/method/frappe.client.get_list',
    // 这是读数，用 GET（只读口和本机只读预览都只放行 GET）。
    method: 'GET',
    params: () => ({
      doctype: 'Sales Invoice', fields: JSON.stringify(['name', 'posting_date', 'grand_total', ...fields]),
      filters: JSON.stringify({ customer: customer(), company: company(), docstatus: 1, ...filters }),
      order_by: 'posting_date desc, name desc',
      // 汇总要覆盖这家客户的全部匹配单据，不能只合计第一页。
      limit_page_length: 0,
    }),
    immediate: false,
    cacheKey: ['desktop-debt-invoices', scope, company(), customer()],
  })
}

/** 未收清的销售单。 */
export function useOutstandingInvoices(customer: () => string) {
  return useDebtInvoices<OutstandingInvoice>(customer, 'outstanding', ['bizhub_tax_invoice_no', 'outstanding_amount'], {
    outstanding_amount: ['!=', 0],
  })
}

/** 仍标记为估价的已提交销售单，包括已回款的单。 */
export function useEstimatedInvoices(customer: () => string) {
  return useDebtInvoices<EstimatedInvoice>(customer, 'estimated', [], { bizhub_estimated: 1 })
}

export function outstandingByYear(invoices: OutstandingInvoice[], year: number) {
  const groups = [
    { label: `本年（${year} 年）`, rows: invoices.filter((row) => row.posting_date.startsWith(`${year}-`)) },
    { label: `去年（${year - 1} 年）`, rows: invoices.filter((row) => row.posting_date.startsWith(`${year - 1}-`)) },
    { label: '更早', rows: invoices.filter((row) => row.posting_date < `${year - 1}-01-01`) },
  ]
  const later = invoices.filter((row) => row.posting_date >= `${year + 1}-01-01`)
  if (later.length) groups.push({ label: '以后年度', rows: later })
  return groups.map((group) => ({ ...group, amount: sumAmount(group.rows.map((row) => row.outstanding_amount)) }))
}

export interface AdvancePayment {
  name: string
  posting_date: string
  paid_amount: number
  unallocated_amount: number
  reference_no: string | null
  mode_of_payment?: string | null
}

/** 预收：客户已经付了、还没冲到单据上的钱。发票欠款里已经扣过，这里只把是哪几笔、各剩多少列出来。
 *  还剩多少按付款台账（Payment Ledger Entry，ERPNext 应收报表用的同一本账）里挂在这张收款单名下的合计算，
 *  收款单只给到账日期、原到账金额和流水号。
 *  为什么不直接用收款单的“未分配金额”：它只随收款单自己的挂接变；用日记账把收款冲掉（抵账、转期初）时，
 *  ERPNext 只在台账里记一笔冲到这张收款单上，收款单的未分配金额不动，卡上就会把已经冲掉的钱还算成预收
 *  （某客户 4-22 的 59,000 和 8-06 的 24,741 在 12-06 用抵账凭证冲掉后仍列在预收里，总欠款却是对的，12-08 真人验收发现）。
 *  供应商的预付同一个算法（partyType 传 Supplier）：台账里付款也记负数，冲到它上面的记正数（12-14 正式站只读核过）。 */
export function useAdvancePayments(customer: () => string, partyType: 'Customer' | 'Supplier' = 'Customer') {
  const supplier = partyType === 'Supplier'
  const payments = useList<AdvancePayment>({
    doctype: 'Payment Entry',
    fields: ['name', 'posting_date', 'paid_amount', 'unallocated_amount', 'reference_no', 'mode_of_payment'],
    filters: () => ({
      party_type: partyType, party: customer(), company: company(), payment_type: supplier ? 'Pay' : 'Receive',
      docstatus: 1, unallocated_amount: ['>', 0],
    }) as never,
    orderBy: 'posting_date asc',
    limit: 1000,
    immediate: false,
    cacheKey: ['desktop-advance-payments', partyType, company(), customer()],
  })
  // 台账里挂在各张收款单名下的合计：收款记负数，冲到它上面的日记账、挂接记正数，剩下的负数就是还没冲掉的。
  const ledger = useList<{ against_voucher_no: string; remaining: number }>({
    doctype: 'Payment Ledger Entry',
    fields: ['against_voucher_no', { SUM: 'amount', as: 'remaining' }],
    filters: () => ({
      company: company(), party_type: partyType, party: customer(), account_type: supplier ? 'Payable' : 'Receivable',
      against_voucher_type: 'Payment Entry', delinked: 0,
    }) as never,
    groupBy: 'against_voucher_no',
    limit: 1000,
    immediate: false,
    cacheKey: ['desktop-advance-ledger', partyType, company(), customer()],
  })
  const data = computed<AdvancePayment[] | null>(() => {
    if (!payments.data || !ledger.data) return null
    const open = new Map(ledger.data.map((row) => [row.against_voucher_no, -Number(row.remaining || 0)]))
    return payments.data
      .map((row) => ({ ...row, unallocated_amount: Math.min(Number(row.unallocated_amount), open.get(row.name) ?? 0) }))
      .filter((row) => row.unallocated_amount > 0.005)
  })
  return reactive({
    data,
    loading: computed(() => Boolean(payments.loading || ledger.loading)),
    error: computed(() => payments.error || ledger.error),
    reload: () => Promise.all([payments.reload(), ledger.reload()]),
  })
}

export interface CustomerDebt {
  /** 发票欠款（客户应收余额）。 */
  invoiceDebt: number
  /** 应开票销售与有效销项税票之间的价税合计差额。 */
  unbilledEstimate: number | null
  detailNote: string
  /** 客户应收余额。 */
  total: number | null
  /** 每个货品的剩余未开票。 */
  unbilledRows: CustomerTotalsRow[]
}

/** 应收与未开税票分列。 */
export function customerDebtOf(rows: CustomerTotalsRow[] | undefined | null): CustomerDebt | null {
  if (!rows) return null
  const head = rows.find((row) => row.indent === 0)
  const unbilledRows = rows.filter(row => row.indent === 1)
  const invoiceDebt = Number(head?.receivable || 0)
  return { invoiceDebt, unbilledEstimate: Number(head?.remaining_amount || 0), total: invoiceDebt,
    detailNote: head?.detail_note || '', unbilledRows }
}
