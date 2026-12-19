import { erpnextBoot } from './session'
import { siteToday, useViewList, useViewSource, viewListCall } from './documents'
import type { PaymentRow, PurchaseRow, VatInvoiceRow } from './procurement'

// 页面取数合同（#4271）：供应商主页的单据、栏位、筛选只写在视图目录（procurement.supplier 的来源）里，
// 这里按登记读；总管用 read_view_data 照同一份登记取到同一个数。
const VIEW = 'procurement.supplier'

interface MoneyTotals { name: string; n: number; total: number }
interface Payable { party: string; advance: number; outstanding: number }

const company = () => erpnextBoot.value?.default_company || ''

export function useSupplierHistory(supplier: string, year: number) {
  const params = () => ({ supplier, year })
  const key = [company(), supplier, `${year}-01-01`, `${year}-12-31`]
  return {
    invoices: useViewList<PurchaseRow>(VIEW, 'invoices', params, { cacheKey: ['desktop-purchases', ...key] }),
    orders: useViewList<PurchaseRow & { transaction_date: string }>(VIEW, 'unbilled_orders', params, { cacheKey: ['desktop-unbilled-orders', ...key] }),
    payments: useViewList<PaymentRow>(VIEW, 'payments', params, { cacheKey: ['desktop-supplier-payments', ...key] }),
    vats: useViewList<VatInvoiceRow>(VIEW, 'vats', params, { cacheKey: ['desktop-supplier-vat', ...key] }),
    purchaseTotals: useViewList<MoneyTotals>(VIEW, 'invoice_totals', params, { cacheKey: ['desktop-purchase-totals', ...key] }),
    paid: useViewList<MoneyTotals>(VIEW, 'payment_totals', params, { cacheKey: ['desktop-supplier-payment-totals', ...key] }),
    vatTotals: useViewList<MoneyTotals>(VIEW, 'vat_totals', params, { cacheKey: ['desktop-supplier-vat-totals', ...key] }),
  }
}

export function useSupplierPayables(supplier: string) {
  const date = siteToday()
  const params = () => ({ supplier })
  const key = [company(), supplier]
  return {
    date,
    // 点“未付金额”看来源时用的就是登记里的同一份筛选。
    filters: viewListCall(VIEW, 'unpaid_totals', params()).filters,
    report: useViewSource<{ result: Payable[] }>(VIEW, 'payables', params, { cacheKey: ['desktop-supplier-payables', ...key, date] }),
    unpaid: useViewList<MoneyTotals>(VIEW, 'unpaid_totals', params, { cacheKey: ['desktop-supplier-unpaid', ...key] }),
    bills: useViewList<PurchaseRow>(VIEW, 'unpaid_bills', params, { cacheKey: ['desktop-supplier-unpaid-bills', ...key] }),
  }
}
