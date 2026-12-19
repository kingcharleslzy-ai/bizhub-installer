import { computed, ref, watch } from 'vue'
import { call, useCall } from 'frappe-ui'
import type { Allocation } from '../procurement'
import { erpnextBoot } from '../session'
import router from '@/router'

// 页面写账唯一门禁。手机页（/mobile 下各页签）只看不改：卡里的更正、改价、挂款、作废入口都跟着隐藏；
// 待办回复走工作台待办动作，不经这里。路由切换时随当前路径响应式变化（路径不含 /app 前缀）。
const onMobilePage = computed(() => {
  const current = router.currentRoute.value
  const path = current.path.toLowerCase()
  return path === '/mobile' || path.startsWith('/mobile/') || String(current.name || '').startsWith('mobile-')
})

export const writeReady = computed(() => Boolean(erpnextBoot.value?.bizhub_page_write) && !onMobilePage.value)

type SalesMethod = 'receive_payment' | 'set_payment_allocations' | 'amend_sales_invoice'
  | 'set_vat_allocations' | 'put_vat_invoice' | 'create_sales_invoice'
type ProcurementMethod = 'pay_supplier' | 'set_payment_allocations' | 'put_purchase_lines' | 'amend_purchase'
  | 'price_order' | 'set_received' | 'put_vat_invoice' | 'set_vat_allocations'
type MoneyMethod = `sales_money.${SalesMethod}` | `procurement_money.${ProcurementMethod}`

export interface MoneyAction {
  method: MoneyMethod
  payload: Record<string, unknown>
}

export type WriteRequest =
  | { kind: 'receipt' }
  | { kind: 'serviceInvoice' }
  | { kind: 'relink'; payment: string }
  | { kind: 'unlink'; payment: string; invoice: string }

export function salesInvoiceAmounts(lines?: Allocation[], amountOf: (amount: number) => number = Number) {
  const totals = new Map<string, number>()
  for (const line of lines || []) {
    if (line.reference_doctype !== 'Sales Invoice') continue
    totals.set(line.reference_name, (totals.get(line.reference_name) || 0) + amountOf(line.allocated_amount))
  }
  return totals
}

interface MoneyResult {
  status: 'preview' | 'applied' | 'already_done' | 'needs_review'
  docs?: Record<string, unknown>
  cancelled?: string[]
  name?: string
  summary?: string
  error?: string
}

export function positiveAllocations(
  amounts: Iterable<readonly [string, number | string]>,
  field: 'purchase_invoice' | 'sales_invoice',
) {
  return [...amounts].flatMap(([name, value]) => {
    const amount = Number(value)
    return amount > 0 ? [{ [field]: name, amount }] : []
  })
}

function plain(text: string) {
  return text.replace(/<[^>]+>/g, '').replace(/&nbsp;/g, ' ')
}

function resultMessage(error: unknown, fallback: string) {
  const details = error as { messages?: string[]; message?: string } | null
  return details?.messages?.join('；') || details?.message || fallback
}

function procurementSummary(text: string, request: MoneyAction, result?: MoneyResult) {
  const allocations = (request.payload.allocations || []) as Record<string, unknown>[]
  const identifiers = ['purchase_invoice', 'purchase_order', 'payment_entry', 'vat_invoice']
  const names = [result?.name, ...Object.values(result?.docs || {}), ...(result?.cancelled || []),
    ...[request.payload, ...allocations].flatMap((row) => identifiers.map((key) => row[key]))]
    .filter((name): name is string => typeof name === 'string' && Boolean(name))
  let summary = plain(text)
  for (const name of [...new Set(names)].sort((left, right) => right.length - left.length)) {
    summary = summary.split(name).join('')
  }
  return summary.replace(/\b(?:ACC-(?:PINV|PAY)|PUR-(?:ORD|REC)|VAT(?:-INV)?)-[\w-]*\d[\w-]*/gi, '')
    .replace(/\b(?:bizhub|bos):[^\s，；]+/gi, '')
    .replace(/[「“(（]\s*[」”)）]/g, '').replace(/ +/g, ' ').trim()
}

export function useMoneyPreview(
  view: 'sales' | 'customer' | 'procurement' | 'supplier',
  action: () => MoneyAction | null,
  canSubmit: () => boolean,
  saved: (name?: string) => void,
  changeBusy?: (value: boolean) => void,
) {
  const customer = view === 'customer'
  const sales = view === 'sales' || customer
  const basis = ref('')
  const phase = ref<'edit' | 'preview' | 'confirm' | 'apply' | 'done'>('edit')
  const result = ref<MoneyResult>()
  const error = ref('')
  const busy = computed(() => phase.value === 'preview' || phase.value === 'apply')
  const completed = computed(() => phase.value === 'done')
  const confirmed = ref('')
  const reason = computed(() => [action()?.payload.basis, basis.value.trim()].filter(Boolean).join('\n') || (sales ? '页面办理' : ''))
  const input = computed(() => JSON.stringify([action(), customer ? basis.value.trim() : reason.value]))
  const previewed = computed(() => Boolean(confirmed.value) && confirmed.value === input.value)
  const enabled = computed(() => writeReady.value && action() && reason.value && canSubmit() && !busy.value && !completed.value)
  const activeMethod = ref<MoneyMethod>()
  const resource = view === 'supplier' || customer ? null : useCall<MoneyResult, { payload: string }>({
    url: computed(() => activeMethod.value ? `/api/v2/method/bizhub_erp.${activeMethod.value}` : ''),
    method: 'POST', immediate: false, refetch: false,
  })
  watch(input, () => {
    if (phase.value === 'confirm') phase.value = 'edit'
    confirmed.value = ''
    if (!customer && (!sales || !busy.value)) error.value = ''
  })

  async function submit(preview: boolean) {
    const request = action()
    if (!enabled.value || !request || (!preview && !previewed.value)) return
    const snapshot = input.value
    const payload = JSON.stringify({ ...request.payload, basis: reason.value, preview })
    activeMethod.value = request.method
    phase.value = preview ? 'preview' : 'apply'
    changeBusy?.(true)
    error.value = ''
    let response: MoneyResult | undefined
    try {
      response = resource
        ? await resource.submit({ payload })
        : await call<MoneyResult>(`bizhub_erp.${request.method}`, { payload })
      if (sales) {
        const accepted = preview ? 'preview' : 'applied'
        if (!response || (response.status !== accepted && response.status !== 'already_done')) {
          throw new Error('没有收到办理结果，请重读单据后确认。')
        }
      } else if (view === 'procurement' && (!response || !['preview', 'applied', 'already_done'].includes(response.status))) {
        throw new Error(response?.error || '这笔需要核对，请重新读取单据确认。')
      }
      result.value = sales || !response ? response : {
        ...response, summary: procurementSummary(response.summary || '', request, response),
      }
      if (!preview) {
        if (sales) phase.value = 'done'
        saved(response?.name)
      } else if (input.value === snapshot) {
        confirmed.value = snapshot
        phase.value = 'confirm'
      }
    } catch (cause) {
      confirmed.value = ''
      const text = resultMessage(cause, view === 'sales' ? '办理失败' : '没写成')
      error.value = customer ? plain(text).trim() || '没写成'
        : sales ? plain(text).replace(/\b(?:ACC-(?:SINV|PAY)|VAT|BOS)-[\w-]+/gi, '').trim() || '办理失败'
        : procurementSummary(text, request, view === 'procurement' ? response : undefined) || '没写成'
    } finally {
      if (busy.value) phase.value = 'edit'
      changeBusy?.(false)
    }
  }

  return { basis, phase, result, error, busy, completed, previewed, enabled, submit }
}
