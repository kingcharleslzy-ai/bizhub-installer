// 客户主页和专项对账页用到的单据字段、月度对账和专项配置。
import { useCall, useList } from 'frappe-ui'
import { allocationFields } from './procurement'
import { useViewSource } from './documents'
import { company, useSalesDocuments, yearRange, type SalesDocument, type SalesOrder } from './sales'
import { erpnextBoot } from './session'

const itemFields = ['name', 'item_code', 'item_name', 'qty', 'uom', 'rate', 'amount']

export const labels = {
  'Sales Invoice': '销售单',
  'Delivery Note': '发货单',
  'Payment Entry': '收款单',
  'VAT Invoice': '增值税发票',
  'Sales Order': '销售订单',
  ToDo: '退货审核',
} as const

export type SalesDoctype = keyof typeof labels
export type RecordLink = { doctype: SalesDoctype; name: string; itemName?: string; itemIndex?: number }

const fields = {
  'Sales Invoice': ['customer', 'is_opening', 'bizhub_source_key', 'bizhub_source_message', 'remarks', 'is_return', 'return_against', 'update_stock', 'grand_total', 'outstanding_amount', 'payer_entity', 'po_no', 'bizhub_tax_invoice_no', 'bizhub_no_vat_invoice',
    { items: [...itemFields, 'batch_no', 'description', 'stock_qty', 'stock_uom', 'dn_detail', 'delivery_note', 'sales_invoice_item'] }],
  'Delivery Note': ['customer', 'bizhub_source_key', 'bizhub_source_message', 'is_return', 'return_against', 'per_billed', 'per_returned', 'grand_total', 'po_no', 'lr_no',
    { items: [...itemFields, 'batch_no', 'description', 'stock_qty', 'stock_uom', 'dn_detail', 'against_sales_invoice'] }],
  // 收付方向和收款科目类型给现金判定用（erpnext/documents 的 isCashPaymentEntry，和销售台账三档筛选同一口径）。
  'Payment Entry': ['payment_type', 'paid_amount', 'unallocated_amount', 'mode_of_payment', 'paid_from_account_type', 'paid_to_account_type',
    'reference_no', { references: allocationFields }],
  'VAT Invoice': ['grand_total', 'invoice_status', 'is_return', 'invoice_type', 'invoice_no', { allocations: allocationFields },
    { face_lines: ['printed_item_name', 'weight_g', 'receipt_no', 'rt_line'] }],
}

export type LedgerDoctype = keyof typeof fields

// 选某一年时按过账日期读这一年的单。names 给了时改读这个客户的这几张单、不论过账日期：
// 客户主页用它补读本年增值税发票分配到的别年销售单（所有者 2026-07-30：“如果发票是2026年开的 那么对应的那条销售也要展示在对应客户页面里”）。
export function useCustomerLedger(doctype: LedgerDoctype, customer: string, year?: number, names?: () => string[]) {
  return useSalesDocuments(doctype, year && !names ? yearRange(year) : undefined, 2000, {
    customer, names, fields: ['name', 'posting_date', ...fields[doctype]],
    cacheKey: ['desktop-customer-ledger', doctype, company(), customer, year || 'all', ...(names ? ['invoiced-in-year'] : [])],
  })
}

export function useOpenSalesOrders(customer: () => string) {
  return useList<SalesOrder>({
    doctype: 'Sales Order',
    fields: [
      'name', 'transaction_date', 'delivery_date', 'customer', 'customer_name', 'po_no', 'status', 'docstatus', 'per_delivered', 'bizhub_source_key',
      { items: ['name', 'item_code', 'item_name', 'description', 'qty', 'uom', 'rate', 'amount', 'delivered_qty', 'delivery_date',
        'stock_uom', 'conversion_factor', 'bizhub_customer_delivery_batch', 'bizhub_customer_order_line'] },
    ] as never,
    filters: () => ({ docstatus: 1, company: company(), customer: customer(),
      status: ['not in', ['Closed', 'Completed']], skip_delivery_note: 0 }) as never,
    orderBy: 'delivery_date asc, name asc',
    limit: 2000,
    immediate: false,
    refetch: false,
    cacheKey: ['desktop-customer-open-sales-orders', company(), customer()],
  })
}

export interface MonthlySalesRow {
  month: string
  product: string
  planned_g: number
  shipped_g: number
  rejected_g: number
  reported_g: number | null
  received_g: number | null
  invoiced_g: number
  invoice_amount: number
  opening_g: number
  unbilled_g: number
  closing_g: number
  documents: (RecordLink & { line: string; metric: string; weight_g: number; note?: string })[]
}

export function useMonthlySalesReconciliation(customer: string) {
  // 报表名和筛选不写在这里：按视图目录登记的来源读（页面取数合同 #4271），总管照同一份登记取数。
  return useViewSource<{ result: MonthlySalesRow[]; message?: string | null; columns?: { fieldname: string }[] }>(
    'sales.customer', 'monthly', () => ({ customer }),
    { immediate: false, cacheKey: ['desktop-customer-monthly-reconciliation', company(), customer] },
  )
}

export function salesMonthlyProfile() {
  const pack = erpnextBoot.value?.bizhub_profile_pack as
    { salesMonthlyReconciliation?: { customer: string; products: Record<string, string[]> } } | null
  return pack?.salesMonthlyReconciliation
}

// 退货案件（原生待办上的退货栏）：一件一行，进度、实物、申报和复称克重、处置；逐块看原发货。
export interface ReturnCaseItem {
  [field: string]: number | string | null | undefined
  item_name?: string | null
  spec?: string | null
  original_weight_g?: number | string | null
  claimed_weight_g?: number | string | null
  actual_weight_g?: number | string | null
}
export interface ReturnCase {
  name: string
  date?: string | null
  status?: string
  case_no?: string | null
  po_number?: string | null
  waybill_no?: string | null
  lifecycle_status?: string | null
  physical_return_mode?: string | null
  inventory_resolution_status?: string | null
  financial_adjustment_status?: string | null
  claimed_weight_g?: string | null
  actual_received_weight_g?: string | null
  original_shipped_weight_g?: string | null
  items?: ReturnCaseItem[]
}
// 退货案件代号的说法，和老系统退货负责方一致。
export const RETURN_CASE_LABELS: Record<string, Record<string, string>> = {
  lifecycle: { reported: '客户提出', accepted: '我方同意', in_transit: '已寄出', received_pending_weigh: '已签收待复称', weighed: '已复称', closed: '已闭合' },
  physical: { required: '退实物', not_required: '不退实物' },
  inventory: { pending: '待回库', review_required: '待复核', applied: '已回库', not_applicable: '不涉及' },
  financial: { existing_quality_reject: '按质量拒收处理', pending: '待处理', confirmed: '已确认', not_applicable: '不涉及' },
}
export function returnCaseLabel(kind: keyof typeof RETURN_CASE_LABELS, code: string | null | undefined) {
  return code ? RETURN_CASE_LABELS[kind]?.[code] || code : '—'
}
export function useReturnCases(names: () => string[]) {
  return useCall<ReturnCase[], { company: string; customers: string }>({
    url: '/api/v2/method/bizhub_erp.return_claims.customer_cases',
    method: 'GET',
    params: () => ({ company: company(), customers: JSON.stringify(names().filter(Boolean)) }),
    immediate: false,
    cacheKey: ['desktop-customer-return-cases', ...names()],
  })
}
