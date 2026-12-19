<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useDoc, useList } from 'frappe-ui'
import ReadBlock from '../ReadBlock.vue'
import { useScopedRead } from '../documents'
import { company, goods, invoiceLabel, useSalesInvoiceCandidates, type SalesDocument } from '../sales'
import { fmtMoney, formatDecimalMoney as money, sumAmount } from '@/utils/salesDisplay'
import { siteToday as today, useDocument, useModesOfPayment } from '@/erpnext/documents'
import AllocationRows, { allocationErrors } from './AllocationRows.vue'
import WritePanel from './WritePanel.vue'
import FieldError from '@/components/ui/FieldError.vue'
import { useFormGuard, vClamp } from '@/utils/formGuard'
import { positiveAllocations, salesInvoiceAmounts, type MoneyAction } from './gate'

// advanceRoom：从“用已有未分配收款抵扣”进来时，这笔收款按付款台账真实还剩多少（日记账冲掉的已扣），能分的不超过它。
const props = defineProps<{ party: string; customerName?: string; payment?: string; unlink?: string; advanceRoom?: number }>()
const emit = defineEmits<{ close: []; saved: [] }>()
const customerView = props.customerName !== undefined
const relinking = customerView && Boolean(props.payment) && !props.unlink
const unlinking = customerView && Boolean(props.payment) && Boolean(props.unlink)
// 办事前现场核对：重读现有挂接，取完整分配后才可改挂或撤一张。
const payment = !props.payment ? null : customerView
  ? useDocument<SalesDocument>('Payment Entry', props.payment)
  : useDoc<SalesDocument>({ doctype: 'Payment Entry', name: props.payment })
const invoice = unlinking ? useDocument<SalesDocument>('Sales Invoice', props.unlink!) : null
const party = computed(() => payment ? payment.doc?.party || '' : props.party)
const outstanding = customerView && !unlinking ? useSalesInvoiceCandidates(props.party, true) : null
const invoices = customerView ? null : useScopedRead(() => party.value, () => party.value ? useSalesInvoiceCandidates(party.value) : undefined)
const modes = props.payment ? null : useModesOfPayment()
const date = ref(today())
const amount = ref<number | string>('')
const mode = ref('')
const modeTouched = ref(false)
const reference = ref('')
const amounts = reactive<Record<string, number | string>>({})
const current = computed(() => salesInvoiceAmounts(payment?.doc?.references))
const linked = relinking ? useList<SalesDocument>({
  doctype: 'Sales Invoice',
  fields: ['name', 'posting_date', 'grand_total', 'outstanding_amount', { items: ['item_name'] }],
  filters: () => ({ name: ['in', [...current.value.keys()]], customer: props.party, company: company(), docstatus: 1 }),
  limit: 500, immediate: false, refetch: false,
}) : null
if (customerView && payment) {
  if (linked) payment.onSuccess(() => {
    for (const [name, value] of current.value) amounts[name] = value
    if (current.value.size) void linked.reload()
  })
  onMounted(() => { void payment.reload(); void invoice?.reload() })
} else if (!customerView) {
  watch(current, (rows) => {
    for (const [name, value] of rows) amounts[name] = value
    if (props.unlink) amounts[props.unlink] = 0
  }, { immediate: true })
}
const candidates = computed(() => {
  const rows = customerView
    ? [...new Map([...(linked?.data || []), ...(outstanding?.data || [])].map((row) => [row.name, row])).values()]
    : (invoices?.value?.data || []).filter((row) => Number(row.outstanding_amount) > 0 || current.value.has(row.name))
  return rows.map((row) => {
    const assigned = current.value.get(row.name)
    return {
      key: row.name,
      text: customerView ? invoiceLabel(row) : [row.posting_date, goods(row.items)].filter(Boolean).join(' · '),
      room: Number(customerView ? row.outstanding_amount : row.outstanding_amount || 0) + (assigned || 0),
      current: assigned,
    }
  })
})
const total = computed(() => relinking
  ? (props.advanceRoom != null ? sumAmount([...current.value.values()]) + props.advanceRoom : Number(payment?.doc?.paid_amount || 0))
  : Number(props.payment ? payment?.doc?.paid_amount : amount.value) || 0)
const unlinkAmount = computed(() => props.unlink ? current.value.get(props.unlink) || 0 : 0)
const allocations = computed(() => positiveAllocations(Object.entries(amounts), 'sales_invoice'))
// 办事前现场核对：读取候选销售单是否不开票；所选单全部不开票且未手改付款方式时默认预选“现金”。
const candidateNames = computed(() => candidates.value.map((row) => row.key))
const invoiceVatFlags = useScopedRead(
  () => (!props.payment && candidateNames.value.length ? candidateNames.value.join(',') : ''),
  () => (!props.payment && candidateNames.value.length ? useList<{ name: string; bizhub_no_vat_invoice?: number }>({
    doctype: 'Sales Invoice', fields: ['name', 'bizhub_no_vat_invoice'],
    filters: { name: ['in', candidateNames.value], company: company(), docstatus: 1 },
    limit: candidateNames.value.length,
  }) : undefined),
)
const noVatInvoices = computed(() => new Set(
  (invoiceVatFlags.value?.data || [])
    .filter((row) => Number(row.bizhub_no_vat_invoice || 0) === 1)
    .map((row) => row.name),
))
const allSelectedNoVat = computed(() => !props.payment && allocations.value.length > 0 && Boolean(invoiceVatFlags.value?.data)
  && allocations.value.every((row) => noVatInvoices.value.has(String(row.sales_invoice || ''))))
const hasCashMode = computed(() => Boolean(modes?.data?.some((row) => row.name === '现金')))
watch([allSelectedNoVat, hasCashMode], ([allNoVat, hasCash]) => {
  if (modeTouched.value || props.payment) return
  mode.value = allNoVat && hasCash ? '现金' : ''
}, { immediate: true })
// 按分求和并配合 0.004 分位容差比较，避免浮点 0.1 + 0.2 > 0.3 误拦（#4132，同 SupplierAllocationForm.vue）。
const allocated = computed(() => customerView
  ? sumAmount(allocations.value.map((row) => row.amount))
  : sumAmount(Object.values(amounts)))
const ready = computed(() => {
  const paymentRead = payment?.isFinished && payment.doc
  if (!customerView) return props.unlink ? Boolean(paymentRead)
    : Boolean(invoices?.value?.data && !invoices.value.error && (!payment || paymentRead))
  if (unlinking) return Boolean(paymentRead && !payment?.error && invoice?.isFinished && invoice.doc && !invoice.error)
  if (!outstanding?.data || outstanding.error) return false
  return relinking ? Boolean(paymentRead && !payment?.error && (!current.value.size || (linked?.data && !linked.error)))
    : Boolean(modes?.data && !modes.error)
})
const title = unlinking ? '撤挂收款' : relinking ? '改挂收款' : '补收款'
// 逐栏的错：点“预览”后就地标红写原因。原来的几条防错一条不少，只是从“灰按钮＋底部一行字”改成写在出错的栏旁边。
const fieldErrors = computed(() => {
  if (unlinking) return {}
  const creating = !props.payment
  // 没填到账金额时只提示先填金额，不再重复说分配超了。
  const over = !(creating && total.value <= 0) && allocated.value > total.value + 0.004
  return {
    date: creating && !date.value ? '先填到账日期。' : '',
    amount: creating && total.value <= 0 ? '先填收到的金额。' : '',
    allocations: over ? (creating ? `分配合计 ${fmtMoney(allocated.value)}，超过到账金额 ${fmtMoney(total.value)}。`
      : `分配合计 ${fmtMoney(allocated.value)}，超过这笔收款能分的 ${fmtMoney(total.value)}。`) : '',
    ...(props.unlink ? {} : allocationErrors(candidates.value, amounts, relinking || !customerView ? '最多能挂' : '还欠')),
  }
})
const guard = useFormGuard(() => fieldErrors.value)
const problem = computed(() => {
  if (unlinking) return ready.value && !unlinkAmount.value ? '这笔款没有挂在这张销售单上。' : ''
  if (relinking && ready.value && !candidates.value.some((row) => Math.abs((Number(amounts[row.key]) || 0) - (row.current || 0)) > 0.004)) {
    return '还没填要冲哪张销售单：在下面欠款单里填金额，或点“最多能挂”填满。'
  }
  return ''
})
const summary = computed(() => {
  if (!customerView) return '收款 ' + money(total.value) + ' · 挂接 ' + money(allocated.value)
  if (unlinking) return ''
  if (relinking && props.advanceRoom != null && ready.value) {
    return `原到账 ${fmtMoney(Number(payment?.doc?.paid_amount))}，可分配总额 ${fmtMoney(total.value)}，冲销售单 ${fmtMoney(allocated.value)}，剩余可用 ${fmtMoney(total.value - allocated.value)}。`
  }
  if (relinking) return ready.value
    ? `到账 ${fmtMoney(total.value)}，冲销售单 ${fmtMoney(allocated.value)}，未分配 ${fmtMoney(total.value - allocated.value)}。` : ''
  return `给${props.customerName}记收款 ${fmtMoney(total.value)}，冲销售单 ${fmtMoney(allocated.value)}，余款 ${fmtMoney(total.value - allocated.value)} 留作预收。`
})
const action = computed<MoneyAction | null>(() => {
  if (!ready.value) return null
  if (guard.invalid || problem.value) return null
  if (props.payment) {
    const changed = unlinking ? Boolean(unlinkAmount.value) : relinking
      ? candidates.value.some((row) => Math.abs((Number(amounts[row.key]) || 0) - (row.current || 0)) > 0.004)
      : Object.entries(amounts).some(([name, value]) => Number(value || 0) !== (current.value.get(name) || 0))
    if (!changed) return null
    const rows = unlinking ? [...current.value].filter(([name]) => name !== props.unlink)
      .map(([sales_invoice, amount]) => ({ sales_invoice, amount })) : allocations.value
    return { method: 'sales_money.set_payment_allocations', payload: { payment_entry: props.payment, allocations: rows } }
  }
  return { method: 'sales_money.receive_payment', payload: {
    customer: props.party, posting_date: date.value, amount: total.value, allocations: allocations.value,
    ...(mode.value ? { mode_of_payment: mode.value } : {}), ...(reference.value ? { reference_no: reference.value } : {}),
  } }
})
</script>

<template>
  <WritePanel :view="customerView ? 'customer' : 'sales'" :title="title" :action="action" :summary="summary" :problem="problem"
    :ready="ready" :guard="guard" @close="emit('close')" @saved="emit('saved')">
    <ReadBlock v-if="unlinking" :reads="[payment!, invoice!]" label="收款单和销售单">
      <p v-if="ready && invoice?.doc">{{ invoiceLabel(invoice.doc) }} · 撤下 {{ fmtMoney(unlinkAmount) }}，留作预收。</p>
    </ReadBlock>
    <ReadBlock v-else-if="relinking" :reads="current.size ? [payment!, outstanding!, linked!] : [payment!, outstanding!]" label="收款和可挂销售单">
      <AllocationRows v-if="ready && candidates.length" view="customer" v-model="amounts" :candidates="candidates" room-label="最多能挂" :budget="total" :guard="guard" />
      <p v-else-if="ready">没有可挂的销售单。</p>
      <FieldError :guard="guard" name="allocations" />
    </ReadBlock>
    <template v-else-if="customerView">
      <label>到账日期 <UiDateField v-model="date" v-bind="guard.bind('date')" /><FieldError :guard="guard" name="date" /></label>
      <label>到账金额 <input v-model="amount" v-clamp="{ min: 0 }" type="number" min="0" step="0.01" inputmode="decimal" v-bind="guard.bind('amount')" /><FieldError :guard="guard" name="amount" /></label>
      <label>付款方式
        <select v-model="mode" @change="modeTouched = true"><option value="">未填写</option><option v-for="row in modes?.data" :key="row.name">{{ row.name }}</option></select>
      </label>
      <label>对方流水号（可不填） <input v-model="reference" /></label>
      <ReadBlock :reads="[outstanding!, modes!]" label="可冲销售单和付款方式">
        <AllocationRows v-if="candidates.length" view="customer" v-model="amounts" :candidates="candidates" room-label="还欠" :budget="total" :guard="guard" />
        <p v-else>没有待回款的销售单，本笔收款留作预收。</p>
        <FieldError :guard="guard" name="allocations" />
      </ReadBlock>
    </template>
    <template v-else-if="!payment">
      <label>收款日<UiDateField v-model="date" v-bind="guard.bind('date')" /><FieldError :guard="guard" name="date" /></label>
      <label>收款金额<input v-model="amount" v-clamp="{ min: 0 }" type="number" min="0" step="0.01" v-bind="guard.bind('amount')" /><FieldError :guard="guard" name="amount" /></label>
      <ReadBlock :reads="modes!" label="付款方式">
        <label>付款方式<select v-model="mode" @change="modeTouched = true"><option value="">没写</option><option v-for="row in modes?.data" :key="row.name">{{ row.name }}</option></select></label>
      </ReadBlock>
      <label>对方单号（可不填）<input v-model="reference" /></label>
    </template>
    <ReadBlock v-else :reads="payment" label="现有收款">
      <p v-if="unlink && payment.doc">撤下这张销售单的 {{ money(current.get(unlink) || 0) }}，其他挂接照旧。</p>
    </ReadBlock>
    <ReadBlock v-if="!customerView && !unlink" :reads="invoices || {}" label="销售单候选">
      <AllocationRows view="sales" v-model="amounts" :candidates="candidates" room-label="最多能挂" :budget="total" :guard="guard" />
      <FieldError :guard="guard" name="allocations" />
      <p v-if="invoices?.data && !candidates.length">没有可挂的销售单。</p>
    </ReadBlock>
  </WritePanel>
</template>
