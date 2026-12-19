<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
import { computed, reactive, ref } from 'vue'
import { fmtAmount } from '@/utils/salesDisplay'
import ReadBlock from '../ReadBlock.vue'
import { purchaseFields, rankPurchaseCandidates, sayPurchase, usePurchaseCandidates, useSuppliers, type PaymentRow, type PurchaseRow } from '../procurement'
import { useDesktopList, useModesOfPayment, siteToday } from '@/erpnext/documents'
import { erpnextBoot } from '../session'
import AllocationRows, { allocationErrors } from './AllocationRows.vue'
import WritePanel from './WritePanel.vue'
import FieldError from '@/components/ui/FieldError.vue'
import { useFormGuard, vClamp } from '@/utils/formGuard'
import { positiveAllocations, type MoneyAction } from './gate'

const props = defineProps<{ payment?: PaymentRow; supplier?: string }>()
const emit = defineEmits<{ close: []; saved: [] }>()
const supplier = ref(props.payment?.party || props.supplier || '')
const suppliers = props.payment ? null : useSuppliers('fresh', () => supplier.value)
const date = ref(siteToday())
const amount = ref<number | string>('')
const mode = ref('')
const reference = ref('')
const amounts = reactive<Record<string, number | string>>({})
const current = new Map<string, number>()
for (const row of props.payment?.references || []) {
  if (row.reference_doctype !== 'Purchase Invoice') continue
  current.set(row.reference_name, (current.get(row.reference_name) || 0) + Number(row.allocated_amount))
}
for (const [name, value] of current) amounts[name] = value

// 办事前现场核对：只读正式账上同一供应商此刻还欠的应付单，以及原来挂着的单。
const invoices = usePurchaseCandidates(
  () => supplier.value, () => props.payment?.company || erpnextBoot.value?.default_company || '', 'payment',
)
const linked = current.size ? useDesktopList<PurchaseRow>({
  doctype: 'Purchase Invoice', fields: purchaseFields, filters: { name: ['in', [...current.keys()]] }, limit: current.size,
}) : null
// 办事前现场核对：付款方式取原生主数据。
const modes = props.payment ? null : useModesOfPayment(true)
function changeSupplier() {
  for (const name of Object.keys(amounts)) delete amounts[name]
  void invoices.reload()
}
const candidates = computed(() => {
  const byName = new Map([...(linked?.data || []), ...(invoices.data || [])].map((row) => [row.name, row]))
  const keys = new Set([...current.keys(), ...byName.keys()])
  return rankPurchaseCandidates([...keys].map((key) => {
    const row = byName.get(key)
    return {
      key, text: row ? sayPurchase(row) : '原来挂着的一张采购应付单',
      room: row ? Number(row.outstanding_amount) + (current.get(key) || 0) : undefined, current: current.get(key),
    }
  }), byName, { amount: props.payment ? props.payment.paid_amount : Number(amount.value), date: props.payment?.posting_date || date.value })
})
const allocations = computed(() => positiveAllocations(Object.entries(amounts), 'purchase_invoice'))
const total = computed(() => allocations.value.reduce((sum, row) => sum + row.amount, 0))
 // 逐栏的错：点“预览”后在出错的栏旁标红写原因（原来的几条防错照旧）。
const budget = computed(() => props.payment ? Number(props.payment.paid_amount) : Number(amount.value) || 0)
const guard = useFormGuard(() => ({
  supplier: !supplier.value ? '请选择供应商。' : '',
  date: !props.payment && !date.value ? '请填写付款日期。' : '',
  amount: !props.payment && !(Number(amount.value) > 0) ? '请填写付款金额。' : '',
  allocations: budget.value > 0 && total.value > budget.value + 0.004 ? `分配合计 ${fmtAmount(total.value)}，超过这笔付款 ${fmtAmount(budget.value)}。` : '',
  ...allocationErrors(candidates.value, amounts, '最多可挂', fmtAmount),
}))
const problem = computed(() => {
  if (props.payment && !candidates.value.some((row) => Math.abs((Number(amounts[row.key]) || 0) - (row.current || 0)) > 0.004)) {
    return '请填写要改的分配金额。'
  }
  return ''
})
const action = computed<MoneyAction | null>(() => {
  if (guard.invalid || problem.value || !invoices.data || invoices.loading || invoices.error || (linked && (!linked.data || linked.error))) return null
  return props.payment
    ? { method: 'procurement_money.set_payment_allocations', payload: { payment_entry: props.payment.name, allocations: allocations.value } }
    : { method: 'procurement_money.pay_supplier', payload: { supplier: supplier.value, posting_date: date.value, amount: Number(amount.value),
        ...(mode.value ? { mode_of_payment: mode.value } : {}), ...(reference.value ? { reference_no: reference.value } : {}),
        allocations: allocations.value } }
})
</script>

<template>
  <WritePanel :title="payment ? '改挂付款' : '补记付款'" :action="action" :problem="problem" :guard="guard"
    :summary="action ? `分配到 ${allocations.length} 张采购应付单，共 ${fmtAmount(total)}` : ''"
    @close="emit('close')" @saved="emit('saved')">
    <template v-if="!payment && suppliers && modes">
      <ReadBlock :reads="suppliers" label="供应商">
        <label>供应商 <select v-model="supplier" v-bind="guard.bind('supplier')" @change="changeSupplier"><option value="">请选择</option>
          <option v-for="row in suppliers.data" :key="row.name" :value="row.name">{{ row.supplier_name }}</option>
        </select><FieldError :guard="guard" name="supplier" /></label>
        <label v-if="suppliers.hasDormant" class="purchase-check"><input v-model="suppliers.showDormant" type="checkbox"> 包含近两年无交易的供应商</label>
      </ReadBlock>
      <div class="purchase-fields">
        <label>付款日期 <UiDateField v-model="date" v-bind="guard.bind('date')" /><FieldError :guard="guard" name="date" /></label>
        <label>付款金额 <input v-model.number="amount" v-clamp="{ min: 0 }" type="number" min="0" step="0.01" v-bind="guard.bind('amount')"><FieldError :guard="guard" name="amount" /></label>
        <label>对方流水号 <input v-model="reference"></label>
        <ReadBlock :reads="modes" label="付款方式">
          <label>付款方式 <select v-model="mode">
            <option value="">未填</option>
            <option v-for="row in modes.data" :key="row.name">{{ row.name }}</option>
          </select></label>
        </ReadBlock>
      </div>
    </template>
    <ReadBlock v-if="supplier" :reads="linked ? [invoices, linked] : invoices" label="付款可分配的应付单">
      <p v-if="payment">付款 {{ fmtAmount(payment.paid_amount) }} · 未分配 {{ fmtAmount(payment.unallocated_amount) }}</p>
      <p v-if="!candidates.length">没有可分配的采购应付单。</p>
      <AllocationRows v-else v-model="amounts" :candidates="candidates" room-label="最多可挂" :budget="budget" :guard="guard" />
      <FieldError :guard="guard" name="allocations" />
    </ReadBlock>
  </WritePanel>
</template>
