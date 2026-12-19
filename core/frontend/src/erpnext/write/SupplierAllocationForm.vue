<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
import { computed, reactive, ref, watch } from 'vue'
import { useDoc, useList } from 'frappe-ui'
import ReadBlock from '../ReadBlock.vue'
import { erpnextBoot } from '../session'
import { siteToday, useModesOfPayment } from '@/erpnext/documents'
import { purchaseLabel, rankPurchaseCandidates, usePurchaseCandidates, vatNumber, type PurchaseRow, type VatInvoiceRow, type PaymentRow } from '../procurement'
import { formatDecimalMoney as money } from '@/utils/salesDisplay'
import { positiveAllocations, type MoneyAction } from './gate'
import WritePanel from './WritePanel.vue'
import AllocationRows, { allocationErrors } from './AllocationRows.vue'
import UiButton from '@/components/ui/UiButton.vue'
import FieldError from '@/components/ui/FieldError.vue'
import { useFormGuard, vClamp } from '@/utils/formGuard'

// advanceRoom：从“用已有未分配付款抵扣”进来时，这笔付款按付款台账真实还剩多少（日记账冲掉的已扣），能分的不超过它。
const props = defineProps<{ supplier: string; supplierName: string; payment?: string; vat?: string; advanceRoom?: number }>()
const emit = defineEmits<{ saved: []; busy: [value: boolean] }>()
const payment = props.payment ? useDoc<PaymentRow>({ doctype: 'Payment Entry', name: props.payment }) : null
const vat = props.vat ? useDoc<VatInvoiceRow>({ doctype: 'VAT Invoice', name: props.vat }) : null
const creating = !payment && !vat
const document = vat || payment
const party = computed(() => creating ? props.supplier : document?.doc?.party || '')
const company = computed(() => creating ? erpnextBoot.value?.default_company || '' : document?.doc?.company || '')
const date = ref(siteToday())
const amount = ref<number | string>('')
const mode = ref('')
const reference = ref('')
const amounts = reactive<Record<string, number | string>>({})
const current = computed(() => {
  const rows = payment?.doc?.references || vat?.doc?.allocations || []
  const result = new Map<string, number>()
  for (const row of rows) {
    if (row.reference_doctype !== 'Purchase Invoice') continue
    const value = vat ? Math.abs(row.allocated_amount) : Number(row.allocated_amount)
    result.set(row.reference_name, (result.get(row.reference_name) || 0) + value)
  }
  return result
})

// 办事前现场核对：和网页版补付款、改挂、进项票分配一样，从 ERPNext 现场取候选和现有挂接。
const invoices = usePurchaseCandidates(() => party.value, () => company.value, vat ? 'vat' : 'payment', 'supplier')
const linked = useList<PurchaseRow>({
  doctype: 'Purchase Invoice', fields: ['name', 'posting_date', 'outstanding_amount', { items: ['item_name', 'qty', 'uom'] }],
  filters: () => ({ name: ['in', [...current.value.keys()]], company: company.value, supplier: party.value, docstatus: 1 }),
  limit: 500, immediate: false, refetch: false,
})
const modes = creating ? useModesOfPayment() : null
watch(() => (creating || document?.isFinished && !document.error) && party.value && company.value, (loaded) => {
  if (!loaded) return
  for (const [name, value] of current.value) amounts[name] = value
  void invoices.reload()
  if (current.value.size) void linked.reload()
}, { immediate: true })

const loaded = computed(() => Boolean(invoices.data) && (!current.value.size || Boolean(linked.data)) && (!modes || Boolean(modes.data)))
const reads = computed(() => [
  ...(document ? [{ data: document.doc, loading: document.loading, error: document.error, reload: document.reload }] : []),
  ...(party.value ? [invoices] : []),
  ...(current.value.size ? [linked] : []),
  ...(modes ? [modes] : []),
])
const available = computed(() => vat
  ? Math.abs(vat.doc?.grand_total || 0) - Math.abs(vat.doc?.allocated_before_cutover || 0)
  : payment ? (props.advanceRoom != null ? [...current.value.values()].reduce((sum, value) => sum + value, 0) + props.advanceRoom
    : Number(payment.doc?.paid_amount || 0)) : Number(amount.value) || 0)
const candidates = computed(() => {
  const known = new Map([...(linked.data || []), ...(invoices.data || [])].map((row) => [row.name, row]))
  return [...new Set([...current.value.keys(), ...known.keys()])].map((name) => {
    const row = known.get(name)
    const already = current.value.get(name) || 0
    return {
      name, already, label: row ? `${row.posting_date} · ${purchaseLabel(row)}` : '原来挂接的一张采购应付单',
      room: vat ? available.value : Number(row?.outstanding_amount || 0) + already,
    }
  })
})
const allocations = computed(() => positiveAllocations(Object.entries(amounts), 'purchase_invoice'))
const total = computed(() => allocations.value.reduce((sum, line) => sum + line.amount, 0))
const changed = computed(() => candidates.value.some((row) => Math.abs(row.already - (Number(amounts[row.name]) || 0)) > 0.004))
const title = creating ? '补付款' : vat ? '发票挂接' : '付款改挂或撤挂'
// 逐栏的错：点“预览”后在出错的栏旁标红写原因（原来的几条防错照旧）。
const guard = useFormGuard(() => ({
  date: creating && !date.value ? '请填写付款日期。' : '',
  amount: creating && available.value <= 0 ? '请填写付款金额。' : '',
  allocations: total.value > available.value + 0.004 && !(creating && available.value <= 0)
    ? `挂接合计 ${money(total.value)} 元，最多可以挂接 ${money(available.value)} 元。` : '',
  ...allocationErrors(allocationRows.value, amounts, '最多可挂', (value: unknown) => `${money(Number(value))} 元`),
}))
const problem = computed(() => {
  if (!party.value) return document?.doc ? '单据未填写供应商，请先在单据更正里补齐。' : ''
  return !creating && loaded.value && !changed.value ? '没有改动：在下面应付单里填要挂的金额，或点“最多可挂”填满。' : ''
})
const summary = computed(() => {
  if (payment?.doc && props.advanceRoom != null) {
    return `原付款 ${money(Number(payment.doc.paid_amount))} 元，可分配总额 ${money(available.value)} 元，挂接 ${allocations.value.length} 张采购应付单，共 ${money(total.value)} 元，剩余可用 ${money(available.value - total.value)} 元。`
  }
  const head = vat ? `${vat.doc?.posting_date || ''} 收到的发票（${vatNumber(vat.doc?.invoice_no)}）`
    : creating ? `给${props.supplierName}补付款 ${money(available.value)} 元` : `这笔付款 ${money(available.value)} 元`
  return `${head}，挂接 ${allocations.value.length} 张采购应付单，共 ${money(total.value)} 元。`
})
const action = computed<MoneyAction>(() => ({
  method: creating ? 'procurement_money.pay_supplier' : vat ? 'procurement_money.set_vat_allocations' : 'procurement_money.set_payment_allocations',
  payload: {
    allocations: allocations.value,
    ...(creating ? { supplier: props.supplier, posting_date: date.value, amount: available.value,
      ...(mode.value ? { mode_of_payment: mode.value } : {}), ...(reference.value ? { reference_no: reference.value } : {}) }
      : vat ? { vat_invoice: props.vat } : { payment_entry: props.payment }),
  },
}))

const allocationRows = computed(() => rankPurchaseCandidates(candidates.value.map((row) => ({
  key: row.name, text: row.label, room: row.room, current: row.already,
})), new Map([...(linked.data || []), ...(invoices.data || [])].map((row) => [row.name, row])),
{ amount: available.value, date: vat ? vat.doc?.posting_date : payment ? payment.doc?.posting_date : date.value }))
const ready = computed(() => loaded.value && reads.value.every((read) => !read.error && !read.loading))
</script>

<template>
  <WritePanel view="supplier" :title="title" :action="action" :problem="problem" :summary="summary" :ready="ready" :guard="guard" :closable="false"
    @busy="emit('busy', $event)" @saved="emit('saved')">
    <div v-if="creating" class="payment-fields">
      <label>付款日期<UiDateField v-model="date" v-bind="guard.bind('date')" /><FieldError :guard="guard" name="date" /></label>
      <label>付款金额<input v-model="amount" v-clamp="{ min: 0 }" type="number" min="0" step="0.01" inputmode="decimal" v-bind="guard.bind('amount')" /><FieldError :guard="guard" name="amount" /></label>
      <label>付款方式
        <select v-model="mode">
          <option value="">未填写</option>
          <option v-for="row in modes?.data" :key="row.name">{{ row.name }}</option>
        </select>
      </label>
      <label>回单号<input v-model="reference" /></label>
    </div>
    <h4>挂到采购应付单</h4>
    <ReadBlock :reads="reads" label="办理依据和候选单">
      <p v-if="loaded && !candidates.length">{{ creating ? '没有未付采购应付单。这笔款会留作预付。' : '没有可挂接的采购应付单。' }}</p>
      <AllocationRows v-model="amounts" :candidates="allocationRows" view="supplier" :budget="available" :guard="guard" />
      <FieldError :guard="guard" name="allocations" />
      <UiButton v-if="invoices.hasNextPage && invoices.data" @click="invoices.next()">读取更多候选单</UiButton>
    </ReadBlock>
  </WritePanel>
</template>

<style scoped>
.payment-fields { display: grid; grid-template-columns: repeat(auto-fit, minmax(10rem, 1fr)); gap: var(--ds-space-3); }
</style>
