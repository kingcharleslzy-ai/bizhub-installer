// 销售流水由后端销售 Owner 组装（/api/sales/homepage-activity）：
// 合并"一笔"、每笔应收、逐规格金额和月合计都在后端算，页面只排版，不再自己相加。
export type SalesActivityOrderItem = {
  id?: number
  card_ref: string | null
  business_date: string
  spec: string
  physical: string
  receivable_effect: number | null
}

export type SalesActivityRow = {
  key: string
  kind: 'sale' | 'return' | 'quality_reject'
  category: 'rough' | 'slice'
  business_date: string
  order: { id?: number; card_ref?: string | null; customer_party_id?: number | null }
  customer: string
  // 往来方卡签名引用（销售 Owner 给出）；没有就只显示客户名文字。
  customer_card_ref?: string | null
  product: string
  spec: string
  physical: string
  receivable_effect: number | null
  adjustment_pending?: boolean
  crystal_id?: string | null
  movement_id?: number | null
  pending_return_case?: boolean
  order_count?: number
  order_items?: SalesActivityOrderItem[]
  customer_party_id?: number | null
  product_id?: number | null
  spec_items?: Array<{ spec: string; quantity: number; amount: number | null }>
  rough_count?: number | null
  source_trace?: Record<string, any>
}

export type SalesActivityTotals = { sale_count: number; row_count: number; receivable_total: number }

export type SalesActivityMonth = {
  month: string
  totals?: Record<'all' | 'rough' | 'slice', SalesActivityTotals>
  rows: SalesActivityRow[]
}

export function salesDate(value: unknown) {
  const text = String(value || '').trim()
  return text ? text.slice(0, 10) : '-'
}

export function salesPlanDisplayDate(row: Record<string, any>) {
  return salesDate(
    row?.requested_delivery_date
    || row?.business_date
    || row?.order_received_at,
  )
}

export function salesCustomerLabel(row: Record<string, any>) {
  return row?.customer_canonical_name || row?.customer_name || row?.customer || '未标客户'
}

export function salesProductLabel(row: Record<string, any>) {
  return row?.product_canonical_name || row?.product_name || row?.product || '未标产品'
}

export function salesSpecLabel(row: Record<string, any>) {
  return row?.spec_canonical_name || row?.spec || '-'
}

export function sortOpenSalesPlans(
  plans: Array<Record<string, any>>,
  today = new Date().toISOString().slice(0, 10),
) {
  const planSortValue = (row: Record<string, any>) => {
    const due = salesDate(row.requested_delivery_date)
    const overdue = due !== '-' && due < today
    const rank = overdue ? 0 : row.status === 'partial' ? 1 : due === '-' ? 3 : 2
    return [rank, due === '-' ? '9999-12-31' : due, String(row.plan_key || '')] as const
  }
  return plans
    .filter((row) =>
      ['scheduled', 'pending', 'partial'].includes(String(row.status || '')))
    .sort((left, right) => {
      const a = planSortValue(left)
      const b = planSortValue(right)
      return a[0] - b[0] || a[1].localeCompare(b[1]) || a[2].localeCompare(b[2])
    })
}
